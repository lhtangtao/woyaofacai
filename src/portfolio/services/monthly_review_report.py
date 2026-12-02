"""美股月度投资复盘报告引擎（全月净值归因 + 标的贡献 + 微操纪律 + 监控汇总 + AI 深度总结 + 月初自动调度）。

核心约束：
- 财务计算严格只读本地业务 SQLite 库，所有金额、收益率、回撤与贡献均使用 Decimal 精确计算，缺失保持 None 不填 0；
- 月度收益率与最大回撤基于每日时间加权收益率（TWR）复利净值计算，杜绝出入金与卖出变现失真；
- 券商流水同步仅通过 Money3 独立入口，桌面端与 Web 端共用同一份本地 JSON 存档文件；
- 监控规则触发记录严格只读查询本地 monitoring.sqlite3，当月 0 条触发时完全省略不展示。
"""
from __future__ import annotations

import calendar
import fcntl
import json
import logging
import re
import sqlite3
import threading
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from datetime import time as dt_time
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from portfolio.domain.models import QueryScope
from portfolio.domain.us_market_calendar import (
    get_upcoming_us_macro_events,
    get_us_market_session,
    previous_us_trading_day,
)
from portfolio.paths import DATABASE_PATH, quote_cache_path
from portfolio.services.after_hours_report import (
    BJ_TZ,
    DEFAULT_AFTER_HOURS_MODEL,
    LEVERAGED_ETF_MULTIPLES,
    NON_LEVERAGED_ETF_SYMBOLS,
    NY_TZ,
    _compute_exposure_breakdown,
    _default_monitor_db_candidates,
    _extract_markdown_section_bullets,
    _fmt_dec,
    _normalize_tnx_yield,
    _parse_iso_utc,
    _serialize_dec,
    _to_dec,
    current_ny_now,
    fetch_upcoming_earnings_events,
    resolve_person_scope,
    run_broker_sync,
)
from portfolio.services.ai_service import CodexAIService, normalize_ai_provider
from portfolio.services.analytics_service import AnalyticsService
from portfolio.services.channel_cash import resolve_channel_cash_details
from portfolio.services.earnings_links import DEFAULT_LINKS

logger = logging.getLogger(__name__)

MONTHLY_REVIEW_FILENAME = "monthly_review_reports.json"
MONTHLY_BENCHMARK_SYMBOLS = ("SPY", "QQQ", "SMH", "^VIX", "^TNX")


def default_monthly_store_path() -> Path:
    return quote_cache_path().parent / MONTHLY_REVIEW_FILENAME


def parse_month_str(month_str: str) -> tuple[int, int]:
    """校验并解析 YYYY-MM 格式月份。"""
    raw = str(month_str or "").strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})", raw)
    if not m:
        raise ValueError(f"无效的月份格式：{month_str!r}（需要 YYYY-MM）")
    year, month = int(m.group(1)), int(m.group(2))
    if not (2000 <= year <= 2100 and 1 <= month <= 12):
        raise ValueError(f"超出有效范围的月份：{month_str!r}")
    return year, month


def previous_month_str(month_str: str) -> str:
    year, month = parse_month_str(month_str)
    if month == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{month - 1:02d}"


def last_us_trading_day_of_month(year: int, month: int) -> date:
    last_dom = calendar.monthrange(year, month)[1]
    d = date(year, month, last_dom)
    while not get_us_market_session(d).is_trading_day:
        d -= timedelta(days=1)
    return d


def first_us_trading_day_of_month(year: int, month: int) -> date:
    d = date(year, month, 1)
    while not get_us_market_session(d).is_trading_day:
        d += timedelta(days=1)
    return d


def resolve_default_review_month(now_ny: Optional[datetime] = None) -> str:
    """默认推荐复盘月份：
    - 若当前处于本月最后一个美股交易日盘后（>= 20:10 ET）之后，推荐本月；
    - 否则推荐刚刚收官的上一个月（方便月初直接复盘上月全月）。
    """
    now = now_ny or current_ny_now()
    today = now.date()
    last_td = last_us_trading_day_of_month(today.year, today.month)
    session = get_us_market_session(last_td)
    trig_time = session.recommended_trigger_et or dt_time(20, 10)
    cutoff = datetime.combine(last_td, trig_time, tzinfo=NY_TZ)
    if now >= cutoff:
        return f"{today.year:04d}-{today.month:02d}"
    return previous_month_str(f"{today.year:04d}-{today.month:02d}")


def month_date_bounds(month_str: str, now_ny: Optional[datetime] = None) -> tuple[date, date, date, bool]:
    """返回 (月初日, 月末日, 有效截止日, 是否进行中当月 MTD)。"""
    year, month = parse_month_str(month_str)
    last_dom = calendar.monthrange(year, month)[1]
    month_start = date(year, month, 1)
    month_end = date(year, month, last_dom)
    now = now_ny or current_ny_now()
    today = now.date()
    last_td = last_us_trading_day_of_month(year, month)

    if today < month_start:
        raise ValueError(f"{month_str} 尚未开始，无法生成未来月份的复盘报告。")

    if today > month_end:
        return month_start, month_end, last_td, False

    # 当前月份：判断月末最后一个交易日是否已收盘
    session = get_us_market_session(last_td)
    trig_time = session.recommended_trigger_et or dt_time(20, 10)
    if now >= datetime.combine(last_td, trig_time, tzinfo=NY_TZ):
        return month_start, month_end, last_td, False

    # 月中进行中（MTD）
    eff = today if get_us_market_session(today).is_trading_day else previous_us_trading_day(today)
    if eff < month_start:
        eff = month_start
    return month_start, month_end, eff, True


def make_monthly_report_id(month_str: str, person_key: str) -> str:
    return f"{month_str}::{person_key}"


class MonthlyReviewReportStore:
    """月度复盘报告持久化存储（桌面端与 Web 端共用同一份本地 JSON 文件）。"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else default_monthly_store_path()
        self._lock = threading.Lock()

    def _read_all_unlocked(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("reports"), list):
                return data["reports"]
            if isinstance(data, list):
                return data
        except Exception as exc:
            logger.warning("读取月度复盘存档失败: %s", exc)
        return []

    def _write_all_unlocked(self, reports: List[Dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        payload = {"version": 1, "reports": reports}
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(self.path)

    def list_reports(self, person_key: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            items = self._read_all_unlocked()
        if person_key:
            items = [r for r in items if r.get("person_key") == person_key]
        items.sort(key=lambda r: (str(r.get("month") or ""), str(r.get("generated_at") or "")), reverse=True)
        out: List[Dict[str, Any]] = []
        for r in items:
            summary = (r.get("snapshot") or {}).get("summary") or {}
            structured = r.get("structured") or {}
            out.append({
                "id": r.get("id"),
                "month": r.get("month"),
                "as_of_date": r.get("as_of_date"),
                "is_month_to_date": bool(r.get("is_month_to_date")),
                "person_key": r.get("person_key"),
                "person_name": r.get("person_name"),
                "generated_at": r.get("generated_at"),
                "trigger": r.get("trigger", "manual"),
                "provider": r.get("provider", "gemini"),
                "model": r.get("model", ""),
                "month_pnl": summary.get("month_pnl"),
                "month_return_pct": summary.get("month_return_pct"),
                "max_drawdown_pct": summary.get("max_drawdown_pct"),
                "win_rate": summary.get("win_rate"),
                "trade_count": summary.get("trade_count", 0),
                "end_leverage_pct": summary.get("end_leverage_pct"),
                "sync_ok": (r.get("sync_status") or {}).get("ok", True),
                "regime": structured.get("regime"),
                "tldr": structured.get("tldr"),
            })
        return out

    def get_report(self, report_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            items = self._read_all_unlocked()
        for r in items:
            if r.get("id") == report_id:
                return r
        return None

    def get_previous_report(self, person_key: str, month_str: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            items = self._read_all_unlocked()
        candidates = [
            r for r in items
            if r.get("person_key") == person_key and str(r.get("month") or "") < month_str
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda r: (str(r.get("month") or ""), str(r.get("generated_at") or "")), reverse=True)
        return candidates[0]

    def save_report(self, report: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            items = self._read_all_unlocked()
            rid = report.get("id")
            items = [r for r in items if r.get("id") != rid]
            items.append(report)
            items.sort(key=lambda r: (str(r.get("month") or ""), str(r.get("generated_at") or "")), reverse=True)
            self._write_all_unlocked(items)
        return report

    def delete_report(self, report_id: str) -> bool:
        with self._lock:
            items = self._read_all_unlocked()
            new_items = [r for r in items if r.get("id") != report_id]
            if len(new_items) == len(items):
                return False
            self._write_all_unlocked(new_items)
            return True

    def delete_reports(self, report_ids: List[str]) -> int:
        targets = {str(rid or "").strip() for rid in (report_ids or []) if str(rid or "").strip()}
        if not targets:
            return 0
        with self._lock:
            items = self._read_all_unlocked()
            new_items = [r for r in items if str(r.get("id") or "") not in targets]
            removed = len(items) - len(new_items)
            if removed > 0:
                self._write_all_unlocked(new_items)
            return removed

    def set_checked_ids(self, report_id: str, checked_ids: List[str]) -> Optional[Dict[str, Any]]:
        with self._lock:
            items = self._read_all_unlocked()
            target = None
            for r in items:
                if r.get("id") == report_id:
                    r["checked_ids"] = list(dict.fromkeys(str(x) for x in checked_ids))
                    target = r
                    break
            if target is not None:
                self._write_all_unlocked(items)
            return target

    def append_followup(self, report_id: str, question: str, answer: str, model: str = "") -> Optional[Dict[str, Any]]:
        with self._lock:
            items = self._read_all_unlocked()
            target = None
            for r in items:
                if r.get("id") == report_id:
                    hist = list(r.get("followups_history") or [])
                    hist.append({
                        "question": question,
                        "answer": answer,
                        "model": model,
                        "asked_at": datetime.now(BJ_TZ).isoformat(timespec="seconds"),
                    })
                    r["followups_history"] = hist[-20:]
                    target = r
                    break
            if target is not None:
                self._write_all_unlocked(items)
            return target


def fetch_monthly_triggered_alerts(
    month_str: str,
    monitor_db_paths: Optional[List[Path]] = None,
) -> List[Dict[str, Any]]:
    """严格只读查询本地 monitoring.sqlite3 中该自然月（按美东日期）触发的监控规则记录。"""
    parse_month_str(month_str)
    candidates = list(monitor_db_paths) if monitor_db_paths is not None else _default_monitor_db_candidates()
    seen_ids: set[str] = set()
    items: List[tuple[datetime, Dict[str, Any]]] = []

    for db_p in candidates:
        p = Path(db_p)
        if not p.exists() or not p.is_file():
            continue
        conn = None
        try:
            uri = f"file:{urllib.parse.quote(str(p.resolve()))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alert_events' LIMIT 1"
            ).fetchone():
                continue
            rows = conn.execute(
                """
                SELECT event_id, rule_id, rule_name, analysis_symbol, monitored_symbol,
                       observed_price, threshold_value, trigger_reason, quote_session,
                       observed_at, detected_at, notification_status, created_at
                FROM alert_events
                ORDER BY COALESCE(observed_at, detected_at, created_at) ASC
                """
            ).fetchall()
        except Exception as exc:
            logger.debug("只读查询月度监控告警失败 %s: %s", p, exc)
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        for row in rows:
            ev_id = str(row["event_id"] or "").strip()
            if ev_id and ev_id in seen_ids:
                continue
            dt_utc = (
                _parse_iso_utc(row["observed_at"])
                or _parse_iso_utc(row["detected_at"])
                or _parse_iso_utc(row["created_at"])
            )
            if dt_utc is None:
                continue
            dt_ny = dt_utc.astimezone(NY_TZ)
            ny_month = dt_ny.strftime("%Y-%m")
            if ny_month != month_str:
                continue
            if ev_id:
                seen_ids.add(ev_id)
            raw_sym = str(row["monitored_symbol"] or row["analysis_symbol"] or "").strip()
            clean_sym = raw_sym.upper()
            if clean_sym.endswith(".US"):
                clean_sym = clean_sym[:-3]
            dt_bj = dt_utc.astimezone(BJ_TZ)
            items.append((
                dt_utc,
                {
                    "event_id": ev_id,
                    "rule_id": str(row["rule_id"] or "").strip(),
                    "rule_name": str(row["rule_name"] or "").strip(),
                    "symbol": clean_sym or raw_sym,
                    "raw_symbol": raw_sym,
                    "trade_date": dt_ny.date().isoformat(),
                    "observed_price": _serialize_dec(_to_dec(row["observed_price"])),
                    "threshold_value": _serialize_dec(_to_dec(row["threshold_value"])),
                    "trigger_reason": str(row["trigger_reason"] or "").strip(),
                    "quote_session": str(row["quote_session"] or "").strip(),
                    "observed_at": dt_utc.isoformat(),
                    "triggered_at_et": dt_ny.strftime("%Y-%m-%d %H:%M ET"),
                    "triggered_at_bj": dt_bj.strftime("%Y-%m-%d %H:%M"),
                },
            ))

    items.sort(key=lambda pair: pair[0])
    return [it for _, it in items]


def _fetch_yahoo_monthly_benchmark(symbol: str, month_start: date, as_of_date: date) -> Optional[Dict[str, Any]]:
    """从 Yahoo Finance Chart API 获取指定标的在 [上月末, 月末/as_of] 的精确月度涨跌幅（Decimal）。"""
    # 拉取从上月前 10 天到目标截止日后 2 天的日 K
    p1 = int(datetime.combine(month_start - timedelta(days=12), dt_time(0, 0), tzinfo=timezone.utc).timestamp())
    p2 = int(datetime.combine(as_of_date + timedelta(days=3), dt_time(0, 0), tzinfo=timezone.utc).timestamp())
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        f"?period1={p1}&period2={p2}&interval=1d"
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    result_list = (data.get("chart") or {}).get("result") or []
    if not result_list:
        return None
    item = result_list[0] or {}
    stamps = item.get("timestamp") or []
    quotes = ((item.get("indicators") or {}).get("quote") or [{}])[0] or {}
    closes = quotes.get("close") or []

    by_day: Dict[date, Decimal] = {}
    for ts, cl in zip(stamps, closes):
        if ts is None or cl is None:
            continue
        dec = _to_dec(cl)
        if dec is None or dec <= 0:
            continue
        d_ny = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(NY_TZ).date()
        by_day[d_ny] = dec

    if not by_day:
        return None

    prior_days = sorted(d for d in by_day if d < month_start)
    in_month_days = sorted(d for d in by_day if month_start <= d <= as_of_date)
    if not in_month_days:
        return None

    end_day = in_month_days[-1]
    end_close = by_day[end_day]
    start_close = by_day[prior_days[-1]] if prior_days else by_day[in_month_days[0]]

    if symbol == "^TNX":
        end_close = _normalize_tnx_yield(end_close) or end_close
        start_close = _normalize_tnx_yield(start_close) or start_close

    chg_pct = ((end_close - start_close) / start_close) if start_close > 0 else None
    return {
        "symbol": symbol,
        "start_close": _serialize_dec(start_close),
        "end_close": _serialize_dec(end_close),
        "end_date": end_day.isoformat(),
        "month_change_pct": _serialize_dec(chg_pct),
        "source": "yahoo",
    }


def fetch_monthly_benchmarks(
    month_start: date,
    as_of_date: date,
    db_path: Optional[Path] = None,
) -> Dict[str, Dict[str, Any]]:
    """获取月度大盘基准（SPY/QQQ/SMH/^VIX/^TNX），优先本地 SQLite 历史收盘价，缺失并发补拉 Yahoo。"""
    out: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []

    if db_path and Path(db_path).is_file():
        conn = None
        try:
            uri = f"file:{urllib.parse.quote(str(Path(db_path).resolve()))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5)
            for sym in MONTHLY_BENCHMARK_SYMBOLS:
                rows = conn.execute(
                    """
                    SELECT mp.price_date, mp.price_e8
                    FROM market_prices mp
                    JOIN instruments i ON i.id = mp.instrument_id
                    WHERE UPPER(i.symbol) = UPPER(?)
                      AND mp.price_type = 'DAILY_CLOSE'
                      AND mp.price_date BETWEEN ? AND ?
                    ORDER BY mp.price_date ASC
                    """,
                    (sym, (month_start - timedelta(days=12)).isoformat(), as_of_date.isoformat()),
                ).fetchall()
                by_day: Dict[date, Decimal] = {}
                for ds, p_e8 in rows:
                    if p_e8 is None:
                        continue
                    val = Decimal(p_e8) / Decimal("100000000")
                    if val > 0:
                        by_day[date.fromisoformat(str(ds)[:10])] = val
                prior = sorted(d for d in by_day if d < month_start)
                in_m = sorted(d for d in by_day if month_start <= d <= as_of_date)
                if prior and in_m and in_m[-1] >= (as_of_date - timedelta(days=4)):
                    s_c, e_c = by_day[prior[-1]], by_day[in_m[-1]]
                    out[sym] = {
                        "symbol": sym,
                        "start_close": _serialize_dec(s_c),
                        "end_close": _serialize_dec(e_c),
                        "end_date": in_m[-1].isoformat(),
                        "month_change_pct": _serialize_dec((e_c - s_c) / s_c) if s_c > 0 else None,
                        "source": "local_db",
                    }
                else:
                    missing.append(sym)
        except Exception:
            missing = [s for s in MONTHLY_BENCHMARK_SYMBOLS if s not in out]
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    else:
        missing = list(MONTHLY_BENCHMARK_SYMBOLS)

    if missing:
        with ThreadPoolExecutor(max_workers=min(5, len(missing))) as pool:
            futs = {pool.submit(_fetch_yahoo_monthly_benchmark, sym, month_start, as_of_date): sym for sym in missing}
            for fut in as_completed(futs):
                sym = futs[fut]
                try:
                    item = fut.result()
                    if item:
                        out[sym] = item
                except Exception:
                    pass
    return out


def _pick(vals, idx_map: Dict[str, int], names: tuple[str, ...], fallback_idx: Optional[int] = None):
    for name in names:
        if name in idx_map and idx_map[name] < len(vals):
            return vals[idx_map[name]]
    if fallback_idx is not None and 0 <= fallback_idx < len(vals):
        return vals[fallback_idx]
    return None


def build_monthly_review_snapshot(
    db_path: Path,
    month_str: str,
    person_key: str,
    person_id: Optional[int],
    person_name: str,
    *,
    benchmarks_fetcher: Optional[Callable[[date, date, Optional[Path]], Dict[str, Dict[str, Any]]]] = None,
    earnings_fetcher: Callable[[List[Dict[str, Any]], date, int], List[Dict[str, Any]]] = fetch_upcoming_earnings_events,
    alerts_fetcher: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
    prev_checklist_context: Optional[Dict[str, Any]] = None,
    now_ny: Optional[datetime] = None,
) -> Dict[str, Any]:
    """构建目标自然月的完整复盘事实快照（严格只读 SQLite + Decimal 精确计算）。"""
    month_start, month_end, as_of_date, is_mtd = month_date_bounds(month_str, now_ny=now_ny)
    svc = AnalyticsService(db_path)
    scope = QueryScope(
        as_of=as_of_date,
        person_ids=(person_id,) if person_id is not None else None,
    )
    res = svc.calculate(scope)
    warnings: List[str] = []

    # 1. 月度日收益节奏（基于「每日持仓收益」精确复利净值）
    daily_agg: Dict[str, Dict[str, Decimal]] = {}
    daily_sym_pnl: Dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    daily_sym_prev_mv: Dict[str, List[Decimal]] = defaultdict(list)
    daily_rep = res.reports.get("每日持仓收益")
    if daily_rep and daily_rep.rows:
        d_cols = list(daily_rep.columns)
        d_idx = {name: i for i, name in enumerate(d_cols)}
        for row in daily_rep.rows:
            vals = row.values
            ds = str(_pick(vals, d_idx, ("日期",), 0) or "").strip()[:10]
            if not ds.startswith(month_str + "-"):
                continue
            sym = str(_pick(vals, d_idx, ("Ticker", "代码"), 3) or "").strip().upper()
            end_mv = _to_dec(_pick(vals, d_idx, ("日末市值($)", "市值($)"), 11)) or Decimal("0")
            prev_mv = _to_dec(_pick(vals, d_idx, ("期初市值($)",), 15)) or Decimal("0")
            dpnl = _to_dec(_pick(vals, d_idx, ("当日收益($)",), 19))
            if dpnl is not None:
                bucket = daily_agg.setdefault(ds, {"pnl": Decimal("0"), "prev_mv": Decimal("0"), "end_mv": Decimal("0")})
                bucket["pnl"] += dpnl
                bucket["prev_mv"] += prev_mv
                bucket["end_mv"] += end_mv
                if sym:
                    daily_sym_pnl[sym] += dpnl
                    if prev_mv > 0:
                        daily_sym_prev_mv[sym].append(prev_mv)

    sorted_days = sorted(daily_agg.keys())
    nav = Decimal("1")
    peak_nav = Decimal("1")
    peak_day = sorted_days[0] if sorted_days else None
    max_dd = Decimal("0")
    dd_peak_day: Optional[str] = None
    dd_trough_day: Optional[str] = None

    cum_pnl = Decimal("0")
    win_days = 0
    loss_days = 0
    flat_days = 0
    cur_win_streak = 0
    cur_loss_streak = 0
    max_win_streak = 0
    max_loss_streak = 0

    daily_curve: List[Dict[str, Any]] = []
    weekly_map: Dict[str, Dict[str, Any]] = {}

    for ds in sorted_days:
        info = daily_agg[ds]
        dpnl = info["pnl"]
        pmv = info["prev_mv"]
        dret = (dpnl / pmv) if pmv > 0 else None
        cum_pnl += dpnl

        if dpnl > 0:
            win_days += 1
            cur_win_streak += 1
            cur_loss_streak = 0
            max_win_streak = max(max_win_streak, cur_win_streak)
        elif dpnl < 0:
            loss_days += 1
            cur_loss_streak += 1
            cur_win_streak = 0
            max_loss_streak = max(max_loss_streak, cur_loss_streak)
        else:
            flat_days += 1
            cur_win_streak = 0
            cur_loss_streak = 0

        if dret is not None:
            nav *= (Decimal("1") + dret)
            if nav >= peak_nav:
                peak_nav = nav
                peak_day = ds
            dd = (nav - peak_nav) / peak_nav if peak_nav > 0 else Decimal("0")
            if dd < max_dd:
                max_dd = dd
                dd_peak_day = peak_day
                dd_trough_day = ds

        daily_curve.append({
            "date": ds,
            "day_pnl": _serialize_dec(dpnl),
            "day_ret_pct": _serialize_dec(dret),
            "cum_pnl": _serialize_dec(cum_pnl),
            "cum_ret_pct": _serialize_dec(nav - Decimal("1")),
            "end_mv": _serialize_dec(info["end_mv"]),
        })

        d_obj = date.fromisoformat(ds)
        iso_y, iso_w, _ = d_obj.isocalendar()
        wk_key = f"{iso_y}-W{iso_w:02d}"
        wk = weekly_map.setdefault(wk_key, {
            "week": wk_key,
            "start_date": ds,
            "end_date": ds,
            "pnl": Decimal("0"),
            "nav": Decimal("1"),
            "has_ret": False,
            "days": 0,
        })
        wk["end_date"] = ds
        wk["pnl"] += dpnl
        wk["days"] += 1
        if dret is not None:
            wk["nav"] *= (Decimal("1") + dret)
            wk["has_ret"] = True

    month_pnl = cum_pnl if sorted_days else None
    month_return_pct = (nav - Decimal("1")) if sorted_days else None
    win_rate = (Decimal(win_days) / Decimal(len(sorted_days))) if sorted_days else None
    max_drawdown_pct = max_dd if sorted_days else None

    weekly_breakdown: List[Dict[str, Any]] = []
    for wk_key in sorted(weekly_map.keys()):
        wk = weekly_map[wk_key]
        weekly_breakdown.append({
            "week": wk["week"],
            "start_date": wk["start_date"],
            "end_date": wk["end_date"],
            "days": wk["days"],
            "pnl": _serialize_dec(wk["pnl"]),
            "ret_pct": _serialize_dec(wk["nav"] - Decimal("1")) if wk["has_ret"] else None,
        })

    # 最佳/最差单日 Top 3
    ranked_days = sorted(daily_curve, key=lambda x: float(x["day_pnl"] or 0), reverse=True)
    best_days = [d for d in ranked_days if (d["day_pnl"] or 0) > 0][:3]
    worst_days = sorted([d for d in ranked_days if (d["day_pnl"] or 0) < 0], key=lambda x: float(x["day_pnl"] or 0))[:3]

    # 2. 月度净投入变化（基于「月度净投入明细」）
    month_buy_total = Decimal("0")
    month_sell_total = Decimal("0")
    month_net_inflow: Optional[Decimal] = None
    inflow_rep = res.reports.get("月度净投入明细")
    if inflow_rep and inflow_rep.rows:
        i_cols = list(inflow_rep.columns)
        i_idx = {name: i for i, name in enumerate(i_cols)}
        found_inflow = False
        inflow_sum = Decimal("0")
        for row in inflow_rep.rows:
            vals = row.values
            m_val = str(_pick(vals, i_idx, ("月份", "年月"), 0) or "").strip()[:7]
            if m_val != month_str:
                continue
            found_inflow = True
            b_amt = _to_dec(_pick(vals, i_idx, ("本月买入金额($)", "当月买入金额($)", "买入金额($)"), 6)) or Decimal("0")
            s_amt = _to_dec(_pick(vals, i_idx, ("本月卖出金额($)", "当月卖出金额($)", "卖出金额($)"), 7)) or Decimal("0")
            n_amt = _to_dec(_pick(vals, i_idx, ("本月净投入($)", "当月净投入($)", "净投入($)"), 8))
            month_buy_total += b_amt
            month_sell_total += s_amt
            inflow_sum += n_amt if n_amt is not None else (b_amt - s_amt)
        if found_inflow:
            month_net_inflow = inflow_sum

    # 3. 月末持仓与杠杆/现金/穿透敞口（基于「当前持仓」as_of 月末）
    end_holdings_by_sym: Dict[str, Dict[str, Any]] = {}
    holdings_list: List[Dict[str, Any]] = []
    cur_rep = res.reports.get("当前持仓")
    total_mv = Decimal("0")
    total_cost = Decimal("0")
    total_unrealized = Decimal("0")
    leveraged_mv = Decimal("0")
    gross_notional_exposure = Decimal("0")

    if cur_rep and cur_rep.rows:
        c_cols = list(cur_rep.columns)
        c_idx = {name: i for i, name in enumerate(c_cols)}
        agg_pos: Dict[str, Dict[str, Any]] = {}
        for row in cur_rep.rows:
            vals = row.values
            sym = str(_pick(vals, c_idx, ("Ticker", "代码"), 2) or "").strip().upper()
            if not sym:
                continue
            qty = _to_dec(_pick(vals, c_idx, ("持仓数量", "数量"), 3)) or Decimal("0")
            if qty <= 0:
                continue
            cat = str(_pick(vals, c_idx, ("分类", "资产分类"), 1) or "").strip()
            mv = _to_dec(_pick(vals, c_idx, ("持仓市值($)", "市值($)"), 6)) or Decimal("0")
            net_inv = _to_dec(_pick(vals, c_idx, ("累计净投入($)", "净投入($)"), 4)) or Decimal("0")
            unreal = _to_dec(_pick(vals, c_idx, ("持仓盈亏金额($)", "浮盈($)"), 7))
            if unreal is None:
                unreal = mv - net_inv
            g = agg_pos.setdefault(sym, {
                "symbol": sym,
                "category": cat,
                "quantity": Decimal("0"),
                "market_value": Decimal("0"),
                "net_invested": Decimal("0"),
                "unrealized_pnl": Decimal("0"),
            })
            g["quantity"] += qty
            g["market_value"] += mv
            g["net_invested"] += net_inv
            g["unrealized_pnl"] += unreal

        for sym, g in agg_pos.items():
            mv = g["market_value"]
            total_mv += mv
            total_cost += g["net_invested"]
            total_unrealized += g["unrealized_pnl"]
            underlying = DEFAULT_LINKS.get(sym)
            cat_str = g["category"]
            is_lev = (
                sym not in NON_LEVERAGED_ETF_SYMBOLS
                and (
                    sym in LEVERAGED_ETF_MULTIPLES
                    or "杠杆" in cat_str
                    or "倍" in cat_str
                    or (underlying is not None and underlying != sym)
                )
            )
            lev_mult = LEVERAGED_ETF_MULTIPLES.get(sym, Decimal("2") if is_lev else Decimal("1"))
            if is_lev:
                leveraged_mv += mv
            gross_notional_exposure += mv * abs(lev_mult)

            item = {
                "symbol": sym,
                "category": cat_str,
                "underlying": underlying,
                "is_leveraged": is_lev,
                "leverage_multiple": _serialize_dec(lev_mult),
                "quantity": _serialize_dec(g["quantity"]),
                "market_value": _serialize_dec(mv),
                "net_invested": _serialize_dec(g["net_invested"]),
                "unrealized_pnl": _serialize_dec(g["unrealized_pnl"]),
            }
            holdings_list.append(item)
            end_holdings_by_sym[sym] = item

    for h in holdings_list:
        mv_d = _to_dec(h["market_value"]) or Decimal("0")
        h["weight_pct"] = _serialize_dec((mv_d / total_mv) if total_mv > 0 else Decimal("0"))
    holdings_list.sort(key=lambda x: float(x.get("market_value") or 0), reverse=True)

    # 现金余额（仅当目标月份为当前月或刚结束上月时反映当前可用现金参考）
    cash_total: Optional[Decimal] = None
    cash_breakdown: List[Dict[str, Any]] = []
    try:
        cash_map = resolve_channel_cash_details(res) or {}
        c_sum = Decimal("0")
        has_c = False
        for ch_name, detail in cash_map.items():
            amt = _to_dec((detail or {}).get("amount"))
            if amt is not None:
                has_c = True
                c_sum += amt
                cash_breakdown.append({
                    "channel": str((detail or {}).get("channel") or ch_name),
                    "amount": _serialize_dec(amt),
                    "source": str((detail or {}).get("source") or ""),
                })
        if has_c:
            cash_total = c_sum
    except Exception:
        pass

    total_assets = (total_mv + cash_total) if cash_total is not None else total_mv
    cash_pct = (cash_total / total_assets) if (cash_total is not None and total_assets > 0) else None
    end_leverage_pct = (leveraged_mv / total_mv) if total_mv > 0 else Decimal("0")
    effective_leverage = (gross_notional_exposure / total_mv) if total_mv > 0 else Decimal("0")
    exposure_breakdown = _compute_exposure_breakdown(holdings_list, total_mv, total_assets)

    # 4. 月度交易与同日做 T 统计（基于「交易回放」中该自然月记录）
    trades_in_month: List[Dict[str, Any]] = []
    sym_trade_stats: Dict[str, Dict[str, Any]] = {}
    day_sym_sides: Dict[tuple[str, str], Dict[str, Decimal]] = defaultdict(
        lambda: {"buy_qty": Decimal("0"), "buy_amt": Decimal("0"), "sell_qty": Decimal("0"), "sell_amt": Decimal("0")}
    )
    buy_count = 0
    sell_count = 0
    trade_buy_amt = Decimal("0")
    trade_sell_amt = Decimal("0")

    replay_rep = res.reports.get("交易回放")
    if replay_rep and replay_rep.rows:
        t_cols = list(replay_rep.columns)
        t_idx = {name: i for i, name in enumerate(t_cols)}
        for row in replay_rep.rows:
            vals = row.values
            t_raw = str(_pick(vals, t_idx, ("交易时间", "交易日期", "日期", "业务日期"), 0) or "").strip()
            t_day = t_raw[:10]
            if not t_day.startswith(month_str + "-"):
                continue
            sym = str(_pick(vals, t_idx, ("Ticker", "代码"), 3) or "").strip().upper()
            side_raw = str(_pick(vals, t_idx, ("方向", "交易方向"), 4) or "").strip().upper()
            is_buy = side_raw in ("BUY", "买入") or "买" in side_raw
            is_sell = side_raw in ("SELL", "卖出") or "卖" in side_raw
            if not (is_buy or is_sell):
                continue
            side = "BUY" if is_buy else "SELL"
            qty = abs(_to_dec(_pick(vals, t_idx, ("成交数量", "数量"), 5)) or Decimal("0"))
            amt = abs(_to_dec(_pick(vals, t_idx, ("成交金额($)", "成交金额", "金额"), 7)) or Decimal("0"))
            price = _to_dec(_pick(vals, t_idx, ("成交均价($)", "成交均价", "成交价", "价格"), 6))
            if (price is None or price <= 0) and qty > 0 and amt > 0:
                price = amt / qty
            ch = str(_pick(vals, t_idx, ("渠道", "券商渠道"), 1) or "").strip()
            cat = str(_pick(vals, t_idx, ("分类", "股票分类"), 2) or "").strip()
            micro_tag = str(_pick(vals, t_idx, ("微操标记",), 8) or "").strip()

            if side == "BUY":
                buy_count += 1
                trade_buy_amt += amt
                day_sym_sides[(t_day, sym)]["buy_qty"] += qty
                day_sym_sides[(t_day, sym)]["buy_amt"] += amt
            else:
                sell_count += 1
                trade_sell_amt += amt
                day_sym_sides[(t_day, sym)]["sell_qty"] += qty
                day_sym_sides[(t_day, sym)]["sell_amt"] += amt

            st = sym_trade_stats.setdefault(sym, {
                "symbol": sym,
                "category": cat,
                "trade_count": 0,
                "buy_count": 0,
                "sell_count": 0,
                "buy_amount": Decimal("0"),
                "sell_amount": Decimal("0"),
            })
            st["trade_count"] += 1
            if side == "BUY":
                st["buy_count"] += 1
                st["buy_amount"] += amt
            else:
                st["sell_count"] += 1
                st["sell_amount"] += amt

            trades_in_month.append({
                "date": t_day,
                "time": t_raw,
                "channel": ch,
                "symbol": sym,
                "side": side,
                "quantity": _serialize_dec(qty),
                "price": _serialize_dec(price),
                "amount": _serialize_dec(amt),
                "micro_tag": micro_tag,
            })

    # 全月日内做 T 汇总（同日同标的既有买入又有卖出）
    day_trades_list: List[Dict[str, Any]] = []
    day_trade_total_pnl = Decimal("0")
    day_trade_wins = 0
    for (t_day, sym), dinfo in sorted(day_sym_sides.items()):
        bq, sq = dinfo["buy_qty"], dinfo["sell_qty"]
        if bq > 0 and sq > 0:
            paired = min(bq, sq)
            b_avg = dinfo["buy_amt"] / bq
            s_avg = dinfo["sell_amt"] / sq
            pnl = (s_avg - b_avg) * paired
            day_trade_total_pnl += pnl
            if pnl > 0:
                day_trade_wins += 1
            day_trades_list.append({
                "date": t_day,
                "symbol": sym,
                "paired_qty": _serialize_dec(paired),
                "buy_avg": _serialize_dec(b_avg),
                "sell_avg": _serialize_dec(s_avg),
                "pair_pnl": _serialize_dec(pnl),
            })

    # 5. 月度微操统计（优先取实战短线微操 short_term_scalping 5日窗口 + 兼容「每月微操收益」）
    scalping_by_sym: Dict[str, Dict[str, Any]] = {}
    scalp_total_pnl = Decimal("0")
    scalp_pair_count = 0
    scalp_win_count = 0
    scalp_pos_t_count = 0
    scalp_pos_t_pnl = Decimal("0")
    scalp_rev_t_count = 0
    scalp_rev_t_pnl = Decimal("0")
    scalp_source = "monthly_compat"

    try:
        st_modes = getattr(res, "scalping_modes", None) or {}
        st_res = st_modes.get("SHORT_5") or {}
        st_pairs = [p for p in (st_res.get("pairs") or []) if str(p.get("month") or "") == month_str]
        if st_pairs:
            scalp_source = "short_5"
            for p in st_pairs:
                sym = str(p.get("ticker") or "").strip().upper()
                pnl = _to_dec(p.get("pnl")) or Decimal("0")
                qty = _to_dec(p.get("qty")) or Decimal("0")
                mode = str(p.get("mode") or "")
                scalp_pair_count += 1
                scalp_total_pnl += pnl
                if pnl > 0:
                    scalp_win_count += 1
                if mode == "POS_T":
                    scalp_pos_t_count += 1
                    scalp_pos_t_pnl += pnl
                elif mode == "REV_T":
                    scalp_rev_t_count += 1
                    scalp_rev_t_pnl += pnl
                sb = scalping_by_sym.setdefault(sym, {
                    "symbol": sym,
                    "pair_count": 0,
                    "win_count": 0,
                    "qty": Decimal("0"),
                    "pnl": Decimal("0"),
                })
                sb["pair_count"] += 1
                if pnl > 0:
                    sb["win_count"] += 1
                sb["qty"] += qty
                sb["pnl"] += pnl
    except Exception as exc:
        logger.debug("计算月度实战短线微操失败，回退每月微操收益表: %s", exc)

    if scalp_pair_count == 0:
        micro_rep = res.reports.get("每月微操收益")
        if micro_rep and micro_rep.rows:
            m_cols = list(micro_rep.columns)
            m_idx = {name: i for i, name in enumerate(m_cols)}
            for row in micro_rep.rows:
                vals = row.values
                mo = str(_pick(vals, m_idx, ("月份",), 0) or "").strip()[:7]
                if mo != month_str:
                    continue
                sym = str(_pick(vals, m_idx, ("Ticker", "代码"), 3) or "").strip().upper()
                cnt = int(_to_dec(_pick(vals, m_idx, ("微操次数",), 4)) or 0)
                qty = _to_dec(_pick(vals, m_idx, ("微操数量",), 5)) or Decimal("0")
                pnl = _to_dec(_pick(vals, m_idx, ("微操收益($)",), 11)) or Decimal("0")
                scalp_pair_count += cnt
                scalp_total_pnl += pnl
                if pnl > 0:
                    scalp_win_count += cnt
                sb = scalping_by_sym.setdefault(sym, {
                    "symbol": sym,
                    "pair_count": 0,
                    "win_count": 0,
                    "qty": Decimal("0"),
                    "pnl": Decimal("0"),
                })
                sb["pair_count"] += cnt
                if pnl > 0:
                    sb["win_count"] += cnt
                sb["qty"] += qty
                sb["pnl"] += pnl

    scalping_items = [
        {
            "symbol": sym,
            "pair_count": sb["pair_count"],
            "win_count": sb["win_count"],
            "win_rate": _serialize_dec(Decimal(sb["win_count"]) / Decimal(sb["pair_count"])) if sb["pair_count"] > 0 else None,
            "qty": _serialize_dec(sb["qty"]),
            "pnl": _serialize_dec(sb["pnl"]),
        }
        for sym, sb in sorted(scalping_by_sym.items(), key=lambda kv: abs(float(kv[1]["pnl"])), reverse=True)
    ]

    # 6. 本月清仓落袋列表（基于「清仓收益」中最终清仓时间属于 YYYY-MM 的记录）
    cleared_positions: List[Dict[str, Any]] = []
    cleared_total_pnl = Decimal("0")
    clear_rep = res.reports.get("清仓收益")
    if clear_rep and clear_rep.rows:
        cl_cols = list(clear_rep.columns)
        cl_idx = {name: i for i, name in enumerate(cl_cols)}
        for row in clear_rep.rows:
            vals = row.values
            last_time = str(_pick(vals, cl_idx, ("最终清仓时间", "清仓时间"), 13) or "").strip()
            if not last_time.startswith(month_str + "-"):
                continue
            sym = str(_pick(vals, cl_idx, ("Ticker", "代码"), 2) or "").strip().upper()
            ch = str(_pick(vals, cl_idx, ("渠道",), 0) or "").strip()
            cat = str(_pick(vals, cl_idx, ("分类",), 1) or "").strip()
            cl_pnl = _to_dec(_pick(vals, cl_idx, ("清仓收益($)",), 7))
            buy_avg = _to_dec(_pick(vals, cl_idx, ("买入均价($)",), 9))
            sell_avg = _to_dec(_pick(vals, cl_idx, ("卖出均价($)",), 10))
            ops_cnt = int(_to_dec(_pick(vals, cl_idx, ("操作笔数",), 8)) or 0)
            if cl_pnl is not None:
                cleared_total_pnl += cl_pnl
            cleared_positions.append({
                "symbol": sym,
                "channel": ch,
                "category": cat,
                "cleared_pnl": _serialize_dec(cl_pnl),
                "buy_avg": _serialize_dec(buy_avg),
                "sell_avg": _serialize_dec(sell_avg),
                "ops_count": ops_cnt,
                "cleared_at": last_time,
            })
    cleared_positions.sort(key=lambda x: abs(float(x.get("cleared_pnl") or 0)), reverse=True)

    # 7. 标的月度盈亏贡献榜（融合「每月持仓收益」+「每日持仓收益」+ 月末持仓 + 交易统计）
    monthly_sym_pnl: Dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    monthly_sym_ret: Dict[str, Optional[Decimal]] = {}
    monthly_sym_cat: Dict[str, str] = {}
    monthly_rep = res.reports.get("每月持仓收益")
    if monthly_rep and monthly_rep.rows:
        mp_cols = list(monthly_rep.columns)
        mp_idx = {name: i for i, name in enumerate(mp_cols)}
        for row in monthly_rep.rows:
            vals = row.values
            mo = str(_pick(vals, mp_idx, ("月份", "年月"), 0) or "").strip()[:7]
            if mo != month_str:
                continue
            sym = str(_pick(vals, mp_idx, ("Ticker", "代码"), 3) or "").strip().upper()
            if not sym:
                continue
            cat = str(_pick(vals, mp_idx, ("分类",), 2) or "").strip()
            mpnl = _to_dec(_pick(vals, mp_idx, ("本月收益($)", "当月收益($)", "月收益($)"), 20))
            mret = _to_dec(_pick(vals, mp_idx, ("本月收益率", "当月收益率", "月收益率"), None))
            m_prev_mv = _to_dec(_pick(vals, mp_idx, ("期初市值($)",), 15))
            if cat and sym not in monthly_sym_cat:
                monthly_sym_cat[sym] = cat
            if mpnl is not None:
                monthly_sym_pnl[sym] += mpnl
            if mret is not None and sym not in monthly_sym_ret:
                monthly_sym_ret[sym] = mret
            elif m_prev_mv is not None and m_prev_mv > 0 and mpnl is not None and sym not in monthly_sym_ret:
                daily_sym_prev_mv[sym].append(m_prev_mv)

    all_syms = set(monthly_sym_pnl.keys()) | set(daily_sym_pnl.keys()) | set(end_holdings_by_sym.keys()) | set(sym_trade_stats.keys())
    symbol_contributions: List[Dict[str, Any]] = []
    for sym in all_syms:
        pnl = monthly_sym_pnl.get(sym) if sym in monthly_sym_pnl else daily_sym_pnl.get(sym, Decimal("0"))
        eh = end_holdings_by_sym.get(sym)
        ts = sym_trade_stats.get(sym) or {}
        cat = (eh or {}).get("category") or monthly_sym_cat.get(sym) or ts.get("category") or ""
        underlying = DEFAULT_LINKS.get(sym)
        is_lev = (
            sym not in NON_LEVERAGED_ETF_SYMBOLS
            and (
                sym in LEVERAGED_ETF_MULTIPLES
                or "杠杆" in cat
                or "倍" in cat
                or (underlying is not None and underlying != sym)
            )
        )
        m_ret = monthly_sym_ret.get(sym)
        if m_ret is None and daily_sym_prev_mv.get(sym):
            avg_base = sum(daily_sym_prev_mv[sym], Decimal("0")) / Decimal(len(daily_sym_prev_mv[sym]))
            if avg_base > 0:
                m_ret = pnl / avg_base
        symbol_contributions.append({
            "symbol": sym,
            "category": cat,
            "underlying": underlying,
            "is_leveraged": is_lev,
            "month_pnl": _serialize_dec(pnl),
            "month_return_pct": _serialize_dec(m_ret),
            "end_market_value": (eh or {}).get("market_value") or 0.0,
            "end_weight_pct": (eh or {}).get("weight_pct") or 0.0,
            "end_quantity": (eh or {}).get("quantity") or 0.0,
            "is_cleared": eh is None,
            "trade_count": int(ts.get("trade_count") or 0),
            "buy_count": int(ts.get("buy_count") or 0),
            "sell_count": int(ts.get("sell_count") or 0),
            "buy_amount": _serialize_dec(ts.get("buy_amount") or Decimal("0")),
            "sell_amount": _serialize_dec(ts.get("sell_amount") or Decimal("0")),
        })

    symbol_contributions.sort(key=lambda x: abs(float(x.get("month_pnl") or 0)), reverse=True)

    # 8. 月度大盘基准 & Alpha
    effective_bm_fetcher = benchmarks_fetcher if benchmarks_fetcher is not None else fetch_monthly_benchmarks
    try:
        benchmarks = effective_bm_fetcher(month_start, as_of_date, db_path) or {}
    except Exception:
        benchmarks = {}

    qqq_ret = _to_dec((benchmarks.get("QQQ") or {}).get("month_change_pct"))
    spy_ret = _to_dec((benchmarks.get("SPY") or {}).get("month_change_pct"))
    alpha_vs_qqq = (month_return_pct - qqq_ret) if (month_return_pct is not None and qqq_ret is not None) else None
    alpha_vs_spy = (month_return_pct - spy_ret) if (month_return_pct is not None and spy_ret is not None) else None

    # 9. 本月监控规则触发汇总（0 条则为空列表，绝不展示）
    effective_alerts_fetcher = alerts_fetcher if alerts_fetcher is not None else fetch_monthly_triggered_alerts
    try:
        triggered_alerts = effective_alerts_fetcher(month_str) or []
    except Exception:
        triggered_alerts = []

    # 10. 下月重点前瞻事件（月末持仓未来 21 天财报 + 宏观大事件）
    try:
        upcoming_earnings = earnings_fetcher(holdings_list, as_of_date, 21) if earnings_fetcher and holdings_list else []
    except Exception:
        upcoming_earnings = []
    upcoming_macro = get_upcoming_us_macro_events(as_of_date, days_ahead=21)
    upcoming_events = {
        "earnings": upcoming_earnings or [],
        "macro": upcoming_macro or [],
    }

    if is_mtd:
        warnings.append(f"{month_str} 尚在进行中，当前数据截至 {as_of_date.isoformat()}（月中进度复盘）。")
    if not sorted_days:
        warnings.append(f"{month_str} 未检索到每日持仓收益记录。")

    return {
        "month": month_str,
        "month_start": month_start.isoformat(),
        "month_end": month_end.isoformat(),
        "as_of_date": as_of_date.isoformat(),
        "is_month_to_date": is_mtd,
        "person_key": person_key,
        "person_id": person_id,
        "person_name": person_name,
        "summary": {
            "trading_days": len(sorted_days),
            "win_days": win_days,
            "loss_days": loss_days,
            "flat_days": flat_days,
            "win_rate": _serialize_dec(win_rate),
            "max_win_streak": max_win_streak,
            "max_loss_streak": max_loss_streak,
            "month_pnl": _serialize_dec(month_pnl),
            "month_return_pct": _serialize_dec(month_return_pct),
            "max_drawdown_pct": _serialize_dec(max_drawdown_pct),
            "dd_peak_day": dd_peak_day,
            "dd_trough_day": dd_trough_day,
            "alpha_vs_qqq": _serialize_dec(alpha_vs_qqq),
            "alpha_vs_spy": _serialize_dec(alpha_vs_spy),
            "holding_count": len(holdings_list),
            "end_market_value": _serialize_dec(total_mv),
            "total_assets": _serialize_dec(total_assets),
            "end_cost": _serialize_dec(total_cost),
            "total_unrealized_pnl": _serialize_dec(total_unrealized),
            "cash_balance": _serialize_dec(cash_total),
            "cash_pct": _serialize_dec(cash_pct),
            "cash_breakdown": cash_breakdown,
            "end_leverage_pct": _serialize_dec(end_leverage_pct),
            "effective_leverage": _serialize_dec(effective_leverage),
            "month_buy_amount": _serialize_dec(month_buy_total if month_net_inflow is not None else trade_buy_amt),
            "month_sell_amount": _serialize_dec(month_sell_total if month_net_inflow is not None else trade_sell_amt),
            "month_net_inflow": _serialize_dec(month_net_inflow),
            "trade_count": buy_count + sell_count,
            "buy_count": buy_count,
            "sell_count": sell_count,
            "cleared_count": len(cleared_positions),
            "cleared_total_pnl": _serialize_dec(cleared_total_pnl),
            "day_trade_count": len(day_trades_list),
            "day_trade_wins": day_trade_wins,
            "day_trade_total_pnl": _serialize_dec(day_trade_total_pnl),
            "scalping_source": scalp_source,
            "scalping_pair_count": scalp_pair_count,
            "scalping_win_count": scalp_win_count,
            "scalping_win_rate": _serialize_dec(Decimal(scalp_win_count) / Decimal(scalp_pair_count)) if scalp_pair_count > 0 else None,
            "scalping_total_pnl": _serialize_dec(scalp_total_pnl),
            "scalping_pos_t_count": scalp_pos_t_count,
            "scalping_pos_t_pnl": _serialize_dec(scalp_pos_t_pnl),
            "scalping_rev_t_count": scalp_rev_t_count,
            "scalping_rev_t_pnl": _serialize_dec(scalp_rev_t_pnl),
        },
        "market_benchmarks": benchmarks,
        "exposure_breakdown": exposure_breakdown,
        "daily_curve": daily_curve,
        "weekly_breakdown": weekly_breakdown,
        "best_days": best_days,
        "worst_days": worst_days,
        "symbol_contributions": symbol_contributions,
        "holdings": holdings_list,
        "scalping_items": scalping_items,
        "cleared_positions": cleared_positions,
        "day_trades": day_trades_list,
        "trades_count_by_symbol": sorted(
            [
                {
                    "symbol": s["symbol"],
                    "trade_count": s["trade_count"],
                    "buy_count": s["buy_count"],
                    "sell_count": s["sell_count"],
                    "buy_amount": _serialize_dec(s["buy_amount"]),
                    "sell_amount": _serialize_dec(s["sell_amount"]),
                }
                for s in sym_trade_stats.values()
            ],
            key=lambda x: x["trade_count"],
            reverse=True,
        )[:12],
        "triggered_alerts": triggered_alerts,
        "upcoming_events": upcoming_events,
        "prev_checklist_context": prev_checklist_context,
        "warnings": warnings,
    }


def _build_monthly_review_prompt(snapshot: Dict[str, Any], sync_status: Dict[str, Any]) -> str:
    """构造月度复盘 AI 提示词（双轨输出：JSON 仪表盘 + 5 章节深度复盘长文）。"""
    s = snapshot.get("summary") or {}
    month_str = snapshot.get("month") or ""
    mtd_tag = f"（进行中截至 {snapshot.get('as_of_date')}）" if snapshot.get("is_month_to_date") else "（全月已收官）"

    # 大盘基准
    bm = snapshot.get("market_benchmarks") or {}
    bm_lines = []
    for sym, label in (("SPY", "标普500 SPY"), ("QQQ", "纳指100 QQQ"), ("SMH", "半导体 SMH"), ("^VIX", "恐慌指数 VIX"), ("^TNX", "10年期美债 US10Y")):
        b = bm.get(sym)
        if not b:
            continue
        if sym == "^TNX":
            bm_lines.append(f"- {label}：月末 {_fmt_dec(_to_dec(b.get('end_close')))}%（月初 {_fmt_dec(_to_dec(b.get('start_close')))}%）")
        elif sym == "^VIX":
            bm_lines.append(f"- {label}：月末 {_fmt_dec(_to_dec(b.get('end_close')))}（全月 {_fmt_dec(_to_dec(b.get('month_change_pct')), signed=True, pct=True)}）")
        else:
            bm_lines.append(f"- {label}：全月 {_fmt_dec(_to_dec(b.get('month_change_pct')), signed=True, pct=True)}（月末 ${_fmt_dec(_to_dec(b.get('end_close')))}）")
    bm_text = "\n".join(bm_lines) if bm_lines else "- 暂无月度大盘基准"

    # 周度节奏
    wk_lines = [
        f"- {w['week']} ({w['start_date']}~{w['end_date']}, {w['days']}日)：盈亏 ${_fmt_dec(_to_dec(w.get('pnl')), signed=True)} | 收益 {_fmt_dec(_to_dec(w.get('ret_pct')), signed=True, pct=True)}"
        for w in (snapshot.get("weekly_breakdown") or [])
    ]
    best_txt = "、".join(f"{d['date']} (${_fmt_dec(_to_dec(d.get('day_pnl')), signed=True)} / {_fmt_dec(_to_dec(d.get('day_ret_pct')), signed=True, pct=True)})" for d in (snapshot.get("best_days") or []))
    worst_txt = "、".join(f"{d['date']} (${_fmt_dec(_to_dec(d.get('day_pnl')), signed=True)} / {_fmt_dec(_to_dec(d.get('day_ret_pct')), signed=True, pct=True)})" for d in (snapshot.get("worst_days") or []))

    # 标的月度贡献 Top 15
    contrib_lines = []
    for c in (snapshot.get("symbol_contributions") or [])[:18]:
        st_tag = "已清仓" if c.get("is_cleared") else f"月末权重 {_fmt_dec(_to_dec(c.get('end_weight_pct')), pct=True)} / 市值 ${_fmt_dec(_to_dec(c.get('end_market_value')))}"
        lev_tag = f" [杠杆→{c.get('underlying')}]" if c.get("is_leveraged") and c.get("underlying") else (" [杠杆]" if c.get("is_leveraged") else "")
        contrib_lines.append(
            f"- {c['symbol']}{lev_tag}：本月盈亏 ${_fmt_dec(_to_dec(c.get('month_pnl')), signed=True)}"
            f" | 月收益率 {_fmt_dec(_to_dec(c.get('month_return_pct')), signed=True, pct=True)}"
            f" | {st_tag} | 本月成交 {c.get('trade_count', 0)} 笔 (买{c.get('buy_count', 0)}/卖{c.get('sell_count', 0)})"
        )
    contrib_text = "\n".join(contrib_lines) if contrib_lines else "- 本月无标的盈亏数据"

    # 微操与清仓统计
    scalp_lines = [
        f"- {it['symbol']}：配对 {it['pair_count']} 次（胜率 {_fmt_dec(_to_dec(it.get('win_rate')), pct=True)}） | 净盈亏 ${_fmt_dec(_to_dec(it.get('pnl')), signed=True)}"
        for it in (snapshot.get("scalping_items") or [])[:10]
    ]
    clear_lines = [
        f"- {c['symbol']} ({c['channel']}, {c['cleared_at'][:10]})：清仓净盈亏 ${_fmt_dec(_to_dec(c.get('cleared_pnl')), signed=True)}（均买 ${_fmt_dec(_to_dec(c.get('buy_avg')))} → 均卖 ${_fmt_dec(_to_dec(c.get('sell_avg')))}，共 {c['ops_count']} 笔）"
        for c in (snapshot.get("cleared_positions") or [])[:10]
    ]
    dt_lines = [
        f"- {d['date']} {d['symbol']}：配对 {_fmt_dec(_to_dec(d.get('paired_qty')))} 股（买均 ${_fmt_dec(_to_dec(d.get('buy_avg')))} / 卖均 ${_fmt_dec(_to_dec(d.get('sell_avg')))}）→ 做T净盈亏 ${_fmt_dec(_to_dec(d.get('pair_pnl')), signed=True)}"
        for d in (snapshot.get("day_trades") or [])[:12]
    ]

    # 穿透敞口
    exp = snapshot.get("exposure_breakdown") or {}
    u_items = exp.get("by_underlying") or []
    s_items = exp.get("by_sector") or []
    exp_parts = []
    if u_items:
        exp_parts.append("底层正股/指数 Top 5：" + "、".join(f"{x['label']} {_fmt_dec(_to_dec(x.get('pct_of_mv')), pct=True)}" for x in u_items[:5]))
    if s_items:
        exp_parts.append("主题板块 Top 4：" + "、".join(f"{x['label']} {_fmt_dec(_to_dec(x.get('pct_of_mv')), pct=True)}" for x in s_items[:4]))
    exp_text = "\n".join(f"- {p}" for p in exp_parts) if exp_parts else "- 暂无穿透敞口数据"

    # 本月监控规则触发（仅非空时注入）
    triggered_alerts = snapshot.get("triggered_alerts") or []
    alerts_block = ""
    alerts_rule = ""
    if triggered_alerts:
        al_lines = [
            f"- [{al.get('trade_date')} · {al.get('quote_session') or '行情'}] {al.get('symbol')} · {al.get('trigger_reason') or al.get('rule_name')}"
            for al in triggered_alerts[:20]
        ]
        alerts_block = f"\n【本月监控规则触发记录（共 {len(triggered_alerts)} 条）】\n" + "\n".join(al_lines) + "\n"
        alerts_rule = (
            f"- 本月共触发 {len(triggered_alerts)} 条用户自定义监控规则，必须在 `risks` 或 `discipline_points` 中总结提醒，"
            f"并在正文第四章用 `### 本月监控规则触发回顾` 小节复盘触发后的执行情况；严禁遗漏。\n"
        )

    # 上月策略清单执行闭环
    prev_ctx = snapshot.get("prev_checklist_context") or {}
    prev_cl = prev_ctx.get("checklist") or []
    prev_checked = set(prev_ctx.get("checked_ids") or [])
    prev_block = ""
    if prev_cl:
        p_lines = [
            f"- [{'已勾选' if c.get('id') in prev_checked else '未勾选'}] [{c.get('ticker')} · {c.get('level')}] {c.get('text')}"
            for c in prev_cl[:8]
        ]
        prev_block = f"\n【上月 ({prev_ctx.get('prev_month')}) 核心策略清单及执行情况】\n" + "\n".join(p_lines) + "\n"

    # 下月前瞻事件
    up_ev = snapshot.get("upcoming_events") or {}
    up_lines = [f"- [财报 T+{e.get('days_away')}天 · {e.get('date')}] {e.get('title')}" for e in (up_ev.get("earnings") or [])[:6]]
    up_lines += [f"- [宏观 T+{e.get('days_away')}天 · {e.get('date')}] {e.get('title')}" for e in (up_ev.get("macro") or [])[:6]]
    upcoming_block = ("\n【未来 21 天关键前瞻事件（财报 + 宏观）】\n" + "\n".join(up_lines) + "\n") if up_lines else ""

    cash_txt = (
        f"可用现金 ${_fmt_dec(_to_dec(s.get('cash_balance')))}（占总资产 {_fmt_dec(_to_dec(s.get('cash_pct')), pct=True)}）"
        if s.get("cash_balance") is not None
        else "可用现金未提供"
    )
    dd_span = f"（{s.get('dd_peak_day')} → {s.get('dd_trough_day')}）" if s.get("dd_peak_day") and s.get("dd_trough_day") else ""
    alpha_txt = f" | 相对 QQQ Alpha {_fmt_dec(_to_dec(s.get('alpha_vs_qqq')), signed=True, pct=True)} / 相对 SPY {_fmt_dec(_to_dec(s.get('alpha_vs_spy')), signed=True, pct=True)}"

    return (
        f"你是一位资深美股组合经理与投资复盘教练。请严格基于以下真实账本统计数据，为【{snapshot.get('person_name')}】撰写 {month_str}{mtd_tag} 的《美股月度复盘报告》。\n\n"
        f"【月度核心业绩与风险】\n"
        f"- 本月真实盈亏：${_fmt_dec(_to_dec(s.get('month_pnl')), signed=True)} | 时间加权收益率(TWR)：{_fmt_dec(_to_dec(s.get('month_return_pct')), signed=True, pct=True)}{alpha_txt}\n"
        f"- 交易日数：{s.get('trading_days', 0)} 天 | 胜率：{_fmt_dec(_to_dec(s.get('win_rate')), pct=True)}（盈 {s.get('win_days', 0)} 天 / 亏 {s.get('loss_days', 0)} 天 / 平 {s.get('flat_days', 0)} 天） | 最长连盈 {s.get('max_win_streak', 0)} 日 / 最长连跌 {s.get('max_loss_streak', 0)} 日\n"
        f"- 月内最大回撤：{_fmt_dec(_to_dec(s.get('max_drawdown_pct')), pct=True)}{dd_span}\n"
        f"- 最佳单日：{best_txt or '无'} | 最差单日：{worst_txt or '无'}\n"
        f"- 月末总资产：${_fmt_dec(_to_dec(s.get('total_assets')))}（持仓市值 ${_fmt_dec(_to_dec(s.get('end_market_value')))}，{cash_txt}，累计浮盈 ${_fmt_dec(_to_dec(s.get('total_unrealized_pnl')), signed=True)}）\n"
        f"- 月末杠杆占比：{_fmt_dec(_to_dec(s.get('end_leverage_pct')), pct=True)} | 等效杠杆倍数：{_fmt_dec(_to_dec(s.get('effective_leverage')))}x\n"
        f"- 本月资金流：总买入 ${_fmt_dec(_to_dec(s.get('month_buy_amount')))} | 总卖出 ${_fmt_dec(_to_dec(s.get('month_sell_amount')))} | 净投入变化 ${_fmt_dec(_to_dec(s.get('month_net_inflow')), signed=True)}\n\n"
        f"【月度大盘基准】\n{bm_text}\n\n"
        f"【周度净值节奏】\n" + ("\n".join(wk_lines) if wk_lines else "- 暂无周度数据") + "\n\n"
        f"【月末底层资产与板块穿透敞口】\n{exp_text}\n"
        f"{alerts_block}"
        f"{upcoming_block}"
        f"{prev_block}\n"
        f"【标的月度盈亏贡献榜（按绝对盈亏排序）】\n{contrib_text}\n\n"
        f"【本月交易与微操纪律统计】\n"
        f"- 成交总笔数：{s.get('trade_count', 0)} 笔（买 {s.get('buy_count', 0)} / 卖 {s.get('sell_count', 0)}）\n"
        f"- 短线微操（{s.get('scalping_source')}）：配对 {s.get('scalping_pair_count', 0)} 次，胜率 {_fmt_dec(_to_dec(s.get('scalping_win_rate')), pct=True)}，净盈亏 ${_fmt_dec(_to_dec(s.get('scalping_total_pnl')), signed=True)}（正T {s.get('scalping_pos_t_count', 0)} 笔 ${_fmt_dec(_to_dec(s.get('scalping_pos_t_pnl')), signed=True)} / 反T {s.get('scalping_rev_t_count', 0)} 笔 ${_fmt_dec(_to_dec(s.get('scalping_rev_t_pnl')), signed=True)}）\n"
        + ("\n".join(scalp_lines) + "\n" if scalp_lines else "")
        + f"- 日内做T（同日同标的买卖）：共 {s.get('day_trade_count', 0)} 次，盈利 {s.get('day_trade_wins', 0)} 次，配对净盈亏 ${_fmt_dec(_to_dec(s.get('day_trade_total_pnl')), signed=True)}\n"
        + ("\n".join(dt_lines) + "\n" if dt_lines else "")
        + f"- 本月清仓落袋：共 {s.get('cleared_count', 0)} 只，累计清仓净盈亏 ${_fmt_dec(_to_dec(s.get('cleared_total_pnl')), signed=True)}\n"
        + ("\n".join(clear_lines) + "\n" if clear_lines else "")
        + "\n【输出格式要求（务必严格遵守）】\n"
        "第一步：先输出一个合法的 ```json 代码块（供客户端渲染月度仪表盘），格式如下：\n"
        "```json\n"
        "{\n"
        '  "regime": {"label": "四到八字月度定性标签（如 高波动回撤 · 控杠杆优先）", "tone": "success|warning|error"},\n'
        '  "tldr": "70~110字三段式月度核心定性：①本月收益与跑赢/跑输大盘定位(主驱动标的) + ②本月最大教训/结构性矛盾(杠杆损耗/频繁做T/单板块集中) + ③下月唯一铁律与仓位目标",\n'
        '  "mover_reasons": {"标的Ticker": "月度去水归因（严禁复述金额与涨跌幅；核心标的30~55字点评盈利可持续性或亏损原因，杠杆ETF须指出杠杆放大/磨损效应，已清仓标的点评落袋或止损是否果断）"},\n'
        '  "risks": [{"level": "高危|中危|提示", "title": "风险标题", "detail": "结合数据给出量化说明"}],\n'
        '  "checklist": [{"id": "m1", "ticker": "标的或组合纪律", "level": "目标阈值/仓位红线", "text": "触发条件 → 具体动作（含比例、股数或现金红线）"}],\n'
        '  "prev_checklist_review": {"prev_month": "YYYY-MM", "summary": "2~3句复盘上月策略清单的执行纪律（无上月清单时输出 null）", "items": [{"ticker": "标的", "status": "已执行|未执行|部分执行", "note": "一句话说明"}]},\n'
        '  "discipline_summary": "一句话犀利点评本月操作与微操纪律（直接引用微操胜率、日内做T总盈亏或清仓执行力）",\n'
        '  "discipline_points": [{"category": "微操纪律|日内做T|清仓执行|仓位节奏", "verdict": "四字短评", "tone": "success|warning|error|neutral", "detail": "1~2句具体得失分析与下月改进铁律"}],\n'
        '  "followups": ["问题1：下月杠杆与现金再平衡测算", "问题2：本月最大亏损标的去留与回本路径评估", "问题3：如何优化本月短线微操与止损纪律"]\n'
        "}\n"
        "```\n\n"
        "补充要求：\n"
        "- 严禁编造任何未在上方提供的价格、收益、成交或事件。\n"
        "- `risks` 严格输出 3~4 条最高优先级风险；`checklist` 输出 3~5 条按优先级排序的下月核心执行清单（强制 `触发条件 → 具体动作` 格式）。\n"
        "- `discipline_points` 输出 3~4 条，分别剖析微操、日内做T、清仓与仓位节奏的真实得失。\n"
        f"{alerts_rule}"
        "- 若上方无上月清单，`prev_checklist_review` 输出 `null`。\n\n"
        "第二步：在 JSON 代码块之后，输出完整 5 章节深度月度复盘 Markdown 长文（善用精简表格，不重复机械抄写 JSON 卡片），章节标题严格使用：\n"
        "   - ## 一、本月业绩总览与大盘对比\n"
        "   - ## 二、标的盈亏归因与清仓复盘\n"
        "   - ## 三、月度交易行为与微操纪律诊断\n"
        "   - ## 四、仓位结构、杠杆回撤与风险复盘\n"
        "   - ## 五、下月核心策略与执行清单\n"
    )


def _normalize_monthly_structured(parsed: Optional[Dict[str, Any]], markdown: str, snapshot: Dict[str, Any]) -> Dict[str, Any]:
    src = parsed if isinstance(parsed, dict) else {}
    s = snapshot.get("summary") or {}
    month_pnl = _to_dec(s.get("month_pnl"))
    lev_pct = _to_dec(s.get("end_leverage_pct")) or Decimal("0")

    raw_regime = src.get("regime") if isinstance(src.get("regime"), dict) else {}
    tone = str(raw_regime.get("tone") or "").strip().lower()
    if tone not in ("success", "warning", "error"):
        if lev_pct >= Decimal("0.5") or (month_pnl is not None and month_pnl < Decimal("-1500")):
            tone = "error"
        elif month_pnl is not None and month_pnl > 0:
            tone = "success"
        else:
            tone = "warning"
    label = str(raw_regime.get("label") or "").strip() or (
        "高杠杆承压 · 控回撤" if tone == "error" else ("稳步收红 · 守纪律" if tone == "success" else "震荡整理 · 控节奏")
    )

    tldr = str(src.get("tldr") or "").strip()
    if not tldr:
        tldr = (
            f"本月真实盈亏 ${_fmt_dec(month_pnl, signed=True)}（TWR {_fmt_dec(_to_dec(s.get('month_return_pct')), signed=True, pct=True)}），"
            f"最大回撤 {_fmt_dec(_to_dec(s.get('max_drawdown_pct')), pct=True)}，月末杠杆占比 {_fmt_dec(lev_pct, pct=True)}。"
        )

    mover_reasons: Dict[str, str] = {}
    if isinstance(src.get("mover_reasons"), dict):
        for k, v in src["mover_reasons"].items():
            ks, vs = str(k or "").strip().upper(), str(v or "").strip()
            if ks and vs:
                mover_reasons[ks] = vs

    risks: List[Dict[str, str]] = []
    if isinstance(src.get("risks"), list):
        for item in src["risks"]:
            if isinstance(item, dict) and (item.get("title") or item.get("detail")):
                lvl = str(item.get("level") or "提示").strip()
                if lvl not in ("高危", "中危", "提示"):
                    lvl = "中危"
                risks.append({
                    "level": lvl,
                    "title": str(item.get("title") or "风险提示").strip(),
                    "detail": str(item.get("detail") or "").strip(),
                })
    if not risks:
        for b in _extract_markdown_section_bullets(markdown, "四、")[:4]:
            risks.append({"level": "中危", "title": b[:22], "detail": b})

    checklist: List[Dict[str, str]] = []
    if isinstance(src.get("checklist"), list):
        for idx, item in enumerate(src["checklist"], 1):
            if isinstance(item, dict) and (item.get("text") or item.get("ticker")):
                checklist.append({
                    "id": str(item.get("id") or f"m{idx}").strip(),
                    "ticker": str(item.get("ticker") or "组合").strip(),
                    "level": str(item.get("level") or "下月纪律").strip(),
                    "text": str(item.get("text") or "").strip(),
                })
    if not checklist:
        for idx, b in enumerate(_extract_markdown_section_bullets(markdown, "五、")[:5], 1):
            checklist.append({"id": f"m{idx}", "ticker": "下月策略", "level": "执行清单", "text": b})

    prev_review = None
    raw_prev = src.get("prev_checklist_review")
    if isinstance(raw_prev, dict) and (raw_prev.get("summary") or raw_prev.get("items")):
        prev_items = []
        for it in (raw_prev.get("items") or []):
            if isinstance(it, dict) and (it.get("ticker") or it.get("note")):
                prev_items.append({
                    "ticker": str(it.get("ticker") or "").strip(),
                    "status": str(it.get("status") or "已复盘").strip(),
                    "note": str(it.get("note") or "").strip(),
                })
        prev_review = {
            "prev_month": str(raw_prev.get("prev_month") or (snapshot.get("prev_checklist_context") or {}).get("prev_month") or "").strip(),
            "summary": str(raw_prev.get("summary") or "").strip(),
            "items": prev_items,
        }

    discipline_summary = str(src.get("discipline_summary") or "").strip()
    discipline_points: List[Dict[str, str]] = []
    if isinstance(src.get("discipline_points"), list):
        for item in src["discipline_points"]:
            if isinstance(item, dict) and (item.get("detail") or item.get("verdict")):
                t = str(item.get("tone") or "neutral").strip().lower()
                if t not in ("success", "warning", "error", "neutral"):
                    t = "neutral"
                discipline_points.append({
                    "category": str(item.get("category") or "交易纪律").strip(),
                    "verdict": str(item.get("verdict") or "待优化").strip(),
                    "tone": t,
                    "detail": str(item.get("detail") or "").strip(),
                })

    followups: List[str] = []
    if isinstance(src.get("followups"), list):
        for q in src["followups"]:
            qs = str(q or "").strip()
            if qs:
                followups.append(qs)
    if not followups:
        followups = [
            "结合本月最大回撤与月末杠杆比例，下月应该如何分批降杠杆和补充现金安全垫？",
            "本月亏损最大的两只标的应该继续持有等待反弹，还是趁反弹果断止损换仓？",
            "复盘本月短线微操和日内做 T 的胜率与损益，下月应该保留哪些做法、戒掉哪些冲动操作？",
        ]

    return {
        "regime": {"label": label, "tone": tone},
        "tldr": tldr,
        "mover_reasons": mover_reasons,
        "risks": risks,
        "checklist": checklist,
        "prev_checklist_review": prev_review,
        "discipline_summary": discipline_summary,
        "discipline_points": discipline_points,
        "followups": followups[:4],
    }


def _extract_json_block(raw_text: str) -> tuple[Optional[Dict[str, Any]], str]:
    text = (raw_text or "").strip()
    match = re.match(r"^\s*```(?:json)?\s*\n(.*?)\n```\s*\n?(.*)$", text, flags=re.DOTALL | re.IGNORECASE)
    if match:
        json_str, rest_md = match.group(1).strip(), match.group(2).strip()
        try:
            candidate = json.loads(json_str)
            if isinstance(candidate, dict):
                return candidate, rest_md or text
        except json.JSONDecodeError:
            pass
    return None, text


def parse_monthly_structured_report(raw_reply: str, snapshot: Dict[str, Any]) -> tuple[Dict[str, Any], str]:
    parsed, markdown = _extract_json_block(raw_reply or "")
    structured = _normalize_monthly_structured(parsed, markdown, snapshot)
    return structured, markdown or (raw_reply or "").strip()


def ensure_monthly_structured(report: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(report, dict):
        return report
    snapshot = report.get("snapshot") or {}
    markdown = str(report.get("markdown") or "")
    existing = report.get("structured") if isinstance(report.get("structured"), dict) else None
    normalized = _normalize_monthly_structured(existing, markdown, snapshot)
    return {
        **report,
        "structured": normalized,
        "checked_ids": list(report.get("checked_ids") or []),
        "followups_history": list(report.get("followups_history") or []),
    }


def ask_monthly_review_followup(
    report: Dict[str, Any],
    question: str,
    *,
    provider: str = "gemini",
    model: Optional[str] = None,
    store: Optional[MonthlyReviewReportStore] = None,
    ai_asker: Optional[Callable[[str, str, Optional[str]], str]] = None,
) -> Dict[str, Any]:
    """围绕指定月度复盘报告继续追问 AI，并持久化对话记录。"""
    q = str(question or "").strip()
    if not q:
        raise ValueError("追问内容不能为空")

    rep = ensure_monthly_structured(report)
    prov = normalize_ai_provider(provider)
    snap = rep.get("snapshot") or {}
    s = snap.get("summary") or {}
    structured = rep.get("structured") or {}
    history = list(rep.get("followups_history") or [])[-4:]

    hist_lines = [f"用户：{h.get('question')}\nAI：{str(h.get('answer') or '')[:600]}" for h in history]
    hist_text = "\n\n".join(hist_lines) if hist_lines else "（无历史追问）"

    alerts_ctx = ""
    triggered_alerts = snap.get("triggered_alerts") or []
    if triggered_alerts:
        alerts_ctx = f"- 本月监控触发（共 {len(triggered_alerts)} 条）：" + "；".join(
            f"{a.get('trade_date')} {a.get('symbol')} {a.get('trigger_reason') or a.get('rule_name')}"
            for a in triggered_alerts[:8]
        ) + "\n"

    prompt = (
        f"你是一位熟悉用户资产的资深美股投顾。以下是用户 {rep.get('month')}（范围：{rep.get('person_name')}）的月度复盘总结与关键事实：\n\n"
        f"- 月度定性：{structured.get('tldr')}\n"
        f"- 本月盈亏：${_fmt_dec(_to_dec(s.get('month_pnl')), signed=True)}（TWR {_fmt_dec(_to_dec(s.get('month_return_pct')), signed=True, pct=True)}，最大回撤 {_fmt_dec(_to_dec(s.get('max_drawdown_pct')), pct=True)}）\n"
        f"- 月末总资产：${_fmt_dec(_to_dec(s.get('total_assets')))} | 杠杆占比：{_fmt_dec(_to_dec(s.get('end_leverage_pct')), pct=True)}（等效 {_fmt_dec(_to_dec(s.get('effective_leverage')))}x）\n"
        f"- 本月交易：{s.get('trade_count', 0)} 笔 | 微操净盈亏：${_fmt_dec(_to_dec(s.get('scalping_total_pnl')), signed=True)} | 日内做T：${_fmt_dec(_to_dec(s.get('day_trade_total_pnl')), signed=True)}\n"
        f"{alerts_ctx}"
        f"- 完整月报要点：\n{str(rep.get('markdown') or '')[:4500]}\n\n"
        f"【历史追问上下文】\n{hist_text}\n\n"
        f"【用户本次追问】\n{q}\n\n"
        f"请直接结合上述月度业绩、杠杆敞口、标的贡献与交易纪律给出具体可落地的建议（Markdown 排版，避免空泛套话）。"
    )

    chosen_model = (model or "").strip() or (DEFAULT_AFTER_HOURS_MODEL if prov == "gemini" else None)
    if ai_asker is not None:
        answer = ai_asker(prompt, prov, chosen_model)
    else:
        answer = CodexAIService.ask(prompt, context="", model=chosen_model, provider=prov)

    target_store = store or MonthlyReviewReportStore()
    used_model = chosen_model or (DEFAULT_AFTER_HOURS_MODEL if prov == "gemini" else "")
    updated = target_store.append_followup(str(rep["id"]), q, answer, model=used_model)
    return {
        "answer": answer,
        "model": used_model,
        "followups_history": (updated or {}).get("followups_history") or [],
    }


def generate_monthly_review_report(
    month_str: Optional[str] = None,
    person_key: Optional[str] = "个人",
    person_id: Optional[int] = None,
    run_sync: bool = True,
    provider: str = "gemini",
    model: Optional[str] = None,
    trigger: str = "manual",
    db_path: Path = DATABASE_PATH,
    store: Optional[MonthlyReviewReportStore] = None,
    sync_runner: Callable[[], Dict[str, Any]] = run_broker_sync,
    benchmarks_fetcher: Optional[Callable[[date, date, Optional[Path]], Dict[str, Dict[str, Any]]]] = None,
    earnings_fetcher: Callable[[List[Dict[str, Any]], date, int], List[Dict[str, Any]]] = fetch_upcoming_earnings_events,
    alerts_fetcher: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
    ai_asker: Optional[Callable[[str, str, Optional[str]], str]] = None,
    now_ny: Optional[datetime] = None,
    send_email: bool = True,
    email_dispatcher: Optional[Callable[[Dict[str, Any], str, str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """执行完整月度复盘报告生成流程：同步最新流水 -> 构建全月事实快照 -> AI 双轨总结 -> 落盘保存。"""
    target_month = (month_str or "").strip() or resolve_default_review_month(now_ny=now_ny)
    parse_month_str(target_month)
    target_store = store or MonthlyReviewReportStore()
    prov = normalize_ai_provider(provider)

    if run_sync:
        sync_status = sync_runner()
    else:
        sync_status = {
            "ran": False,
            "ok": True,
            "message": "按请求跳过券商同步，直接使用当前本地数据库",
            "finished_at": datetime.now(BJ_TZ).isoformat(timespec="seconds"),
        }

    p_key, p_id, p_name = resolve_person_scope(db_path, person_key=person_key, person_id=person_id)
    prev_checklist_context: Optional[Dict[str, Any]] = None
    prev_rep = target_store.get_previous_report(p_key, target_month)
    if prev_rep:
        prev_cl = (prev_rep.get("structured") or {}).get("checklist") or []
        if prev_cl:
            prev_checklist_context = {
                "prev_month": str(prev_rep.get("month") or ""),
                "checklist": prev_cl,
                "checked_ids": list(prev_rep.get("checked_ids") or []),
            }

    snapshot = build_monthly_review_snapshot(
        db_path=db_path,
        month_str=target_month,
        person_key=p_key,
        person_id=p_id,
        person_name=p_name,
        benchmarks_fetcher=benchmarks_fetcher,
        earnings_fetcher=earnings_fetcher,
        alerts_fetcher=alerts_fetcher,
        prev_checklist_context=prev_checklist_context,
        now_ny=now_ny,
    )
    if sync_status.get("ran") and not sync_status.get("ok"):
        snapshot.setdefault("warnings", []).append(sync_status.get("message") or "券商同步失败")

    prompt = _build_monthly_review_prompt(snapshot, sync_status)
    chosen_model = (model or "").strip() or (DEFAULT_AFTER_HOURS_MODEL if prov == "gemini" else None)
    if ai_asker is not None:
        raw_reply = ai_asker(prompt, prov, chosen_model)
    else:
        raw_reply = CodexAIService.ask(prompt, context="", model=chosen_model, provider=prov)

    structured, markdown = parse_monthly_structured_report(raw_reply, snapshot)

    report_id = make_monthly_report_id(target_month, p_key)
    existing = target_store.get_report(report_id) or {}
    report = {
        "id": report_id,
        "month": target_month,
        "as_of_date": snapshot.get("as_of_date"),
        "is_month_to_date": bool(snapshot.get("is_month_to_date")),
        "person_key": p_key,
        "person_id": p_id,
        "person_name": p_name,
        "generated_at": datetime.now(BJ_TZ).isoformat(timespec="seconds"),
        "trigger": trigger,
        "provider": prov,
        "model": chosen_model or (DEFAULT_AFTER_HOURS_MODEL if prov == "gemini" else ""),
        "sync_status": sync_status,
        "snapshot": snapshot,
        "structured": structured,
        "markdown": markdown,
        "checked_ids": list(existing.get("checked_ids") or []),
        "followups_history": list(existing.get("followups_history") or []),
        "email_status": existing.get("email_status") if isinstance(existing.get("email_status"), dict) else None,
    }
    target_store.save_report(report)
    if send_email:
        try:
            if email_dispatcher is not None:
                email_status = email_dispatcher(report, "monthly", trigger)
            else:
                from portfolio.services.report_email import dispatch_report_email_if_configured

                email_status = dispatch_report_email_if_configured(report, report_kind="monthly", trigger=trigger)
            if isinstance(email_status, dict):
                report["email_status"] = email_status
                target_store.save_report(report)
        except Exception as exc:
            logger.warning("[月度复盘] 自动邮件推送钩子异常: %s", exc)
    return report


def should_auto_generate_monthly_report(
    existing_report: Optional[Dict[str, Any]],
    target_month: str,
    now_ny: Optional[datetime] = None,
) -> bool:
    """判断目标月份是否已完整收盘且尚未生成终版月报（用于每月自动调度）。"""
    year, month = parse_month_str(target_month)
    now = now_ny or current_ny_now()
    last_td = last_us_trading_day_of_month(year, month)
    session = get_us_market_session(last_td)
    trig_time = session.recommended_trigger_et or dt_time(20, 10)
    cutoff_ny = datetime.combine(last_td, trig_time, tzinfo=NY_TZ)
    if now < cutoff_ny:
        return False
    if not existing_report:
        return True
    if existing_report.get("is_month_to_date"):
        return True
    gen_raw = str(existing_report.get("generated_at") or "").strip()
    if not gen_raw:
        return False
    try:
        gen_dt = datetime.fromisoformat(gen_raw.replace("Z", "+00:00"))
        if gen_dt.tzinfo is None:
            gen_dt = gen_dt.replace(tzinfo=BJ_TZ)
        return gen_dt.astimezone(NY_TZ) < cutoff_ny
    except Exception:
        return False


def check_and_run_auto_monthly_review(
    db_path: Path = DATABASE_PATH,
    store: Optional[MonthlyReviewReportStore] = None,
    now_ny: Optional[datetime] = None,
) -> bool:
    """检查上月（或刚收官当月）是否需要自动生成月报；带文件锁防桌面端/Web 端重复生成。"""
    if not db_path.is_file():
        return False
    target_store = store or MonthlyReviewReportStore()
    now = now_ny or current_ny_now()
    target_month = resolve_default_review_month(now_ny=now)
    p_key, _, _ = resolve_person_scope(db_path, person_key="个人")
    rid = make_monthly_report_id(target_month, p_key)
    if not should_auto_generate_monthly_report(target_store.get_report(rid), target_month, now_ny=now):
        return False

    lock_path = target_store.path.with_name("monthly_review_scheduler.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            if not should_auto_generate_monthly_report(target_store.get_report(rid), target_month, now_ny=now):
                return False
            logger.info("[月度复盘调度] 检测到 %s 美股月度已收官，开始自动生成月度复盘报告", target_month)
            generate_monthly_review_report(
                month_str=target_month,
                person_key="个人",
                run_sync=True,
                provider="gemini",
                trigger="auto",
                db_path=db_path,
                store=target_store,
                now_ny=now,
            )
            logger.info("[月度复盘调度] %s 月度复盘报告自动生成完成", target_month)
            return True
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
