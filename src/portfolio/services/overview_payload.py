"""Web 端「资产总览」统一数据聚合服务（1:1 对齐桌面端 DashboardPage 口径）。

严格复用桌面端同一套底层引擎：
- 实时行情叠加：live_holdings / live_metrics / live_summaries
- 18 张 KPI 指标卡：overview_metrics + metric_gap
- 顶部现金与仓位横幅：is_cash_visible_scope / resolve_channel_cash_details
- 收益交易日历与年度季度矩阵：live_daily_rows / daily_rates / compound_rates / monthly_gains / monthly_rates / quarterly_gains / quarterly_rates / annual_rate
- 底部 4 张汇总报表：渠道汇总 / 分类汇总 / 季度矩阵 / 月度趋势
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from portfolio.db.connection import readonly_connection
from portfolio.db.repositories.analytics import instrument_catalog
from portfolio.domain.analytics import strict_sum
from portfolio.domain.live_quotes import UTC
from portfolio.engine.dashboard import (
    annual_rate,
    compound_rates,
    daily_rates,
    live_daily_rows,
    metric_gap,
    monthly_gains,
    monthly_rates,
    quarterly_gains,
    quarterly_rates,
)
from portfolio.engine.live_valuation import live_holdings, live_metrics, live_summaries
from portfolio.services.channel_cash import is_cash_visible_scope, resolve_channel_cash_details
from portfolio.services.overview_metrics import overview_metrics

BJ_TZ = ZoneInfo("Asia/Shanghai")

_CHANNEL_DISPLAY = (
    ("LONGBRIDGE", "长桥"),
    ("SCHWAB", "嘉信"),
    ("BBAE", "BBAE"),
    ("FIRSTRADE", "第一证券"),
)

_CHANNEL_NAME_MAP = {
    "LONGBRIDGE": "长桥",
    "FIRSTRADE": "第一证券",
    "SCHWAB": "嘉信",
    "BBAE": "BBAE",
}

_SUMMARY_REPORT_NAMES = ("渠道汇总", "分类汇总", "季度矩阵", "月度趋势")

_RATIO_COL_KEYWORDS = ("占比", "比例", "率", "涨跌", "涨幅")
_SIGNED_COL_KEYWORDS = ("盈亏", "收益", "微操", "变化", "净投入", "涨跌")
_INT_COL_KEYWORDS = ("数", "笔数")


def _dec_to_float(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, (int, float)):
        return float(val)
    return None


def _dec_to_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return format(val, "f")
    return str(val)


def _format_metric_card(index: int, metric: Any, daily_rows: tuple, as_of: date) -> dict[str, Any]:
    """按桌面端 DashboardPage.set_metrics 完全一致的规则格式化单张 KPI 卡片。"""
    gap = ""
    if metric.value is None:
        gap, _ = metric_gap(metric.name, daily_rows, as_of)
        if metric.formula.startswith("长桥"):
            gap = "等待报价或收盘基准"

    always_neutral = metric.name in ("当前总资产", "当前持仓总成本")
    if metric.value is None:
        formatted = f"— {gap}".strip()
    elif always_neutral:
        formatted = f"{metric.value:.2%}" if metric.ratio else f"{metric.value:,.2f}"
    else:
        formatted = f"{metric.value:+.2%}" if metric.ratio else f"{metric.value:+,.2f}"

    if always_neutral:
        tone = "neutral"
    else:
        is_performance = metric.ratio or any(word in metric.name for word in ("盈亏", "收益", "微操"))
        if is_performance and metric.value is not None:
            tone = "profit" if metric.value > 0 else ("loss" if metric.value < 0 else "muted")
        else:
            tone = "neutral"

    return {
        "index": index,
        "name": metric.name,
        "value": _dec_to_float(metric.value),
        "value_exact": _dec_to_str(metric.value),
        "formatted": formatted,
        "ratio": bool(metric.ratio),
        "day": metric.day or "",
        "formula": metric.formula or "",
        "status": getattr(metric, "status", "COMPLETE"),
        "tone": tone,
        "gap": gap,
    }


def _build_cash_summary(analytics: Any, stock_mv: Decimal | None) -> dict[str, Any]:
    """与桌面端 CashSummaryBanner.update_cash 100% 对齐的现金与仓位汇总。"""
    if analytics is None or not is_cash_visible_scope(getattr(analytics, "scope", None)):
        return {"visible": False, "channels": []}

    details = resolve_channel_cash_details(analytics)
    has_any_cash = bool(details)
    total_cash = sum(
        (item["amount"] for item in details.values() if item.get("amount") is not None),
        Decimal("0"),
    )

    total_equity: Decimal | None = None
    position_ratio_pct: Decimal | None = None
    has_margin = False
    if has_any_cash and stock_mv is not None:
        total_equity = stock_mv + total_cash
        if total_equity > 0:
            position_ratio_pct = (stock_mv / total_equity) * Decimal("100")
            has_margin = position_ratio_pct > Decimal("100")

    channels = []
    for code, name in _CHANNEL_DISPLAY:
        entry = details.get(code)
        if entry and entry.get("amount") is not None:
            amt = entry["amount"]
            channels.append({
                "code": code,
                "name": name,
                "amount": float(amt),
                "amount_exact": format(amt, "f"),
                "source": entry.get("source") or "",
                "anchor_date": entry.get("anchor_date"),
                "anchor_amount": _dec_to_float(entry.get("anchor_amount")),
                "trades_applied": int(entry.get("trades_applied") or 0),
                "updated_at": entry.get("updated_at") or "",
            })
        else:
            channels.append({
                "code": code,
                "name": name,
                "amount": None,
                "amount_exact": None,
                "source": "待校准" if code in ("BBAE", "FIRSTRADE") else "待拉取",
                "anchor_date": None,
                "anchor_amount": None,
                "trades_applied": 0,
                "updated_at": "",
            })

    return {
        "visible": True,
        "has_any_cash": has_any_cash,
        "total_cash": float(total_cash) if has_any_cash else None,
        "stock_market_value": _dec_to_float(stock_mv),
        "total_equity": _dec_to_float(total_equity),
        "position_ratio_pct": float(position_ratio_pct) if position_ratio_pct is not None else None,
        "has_margin": has_margin,
        "channels": channels,
    }


def _build_calendar_and_annual(analytics: Any, display_metrics: tuple) -> dict[str, Any]:
    """完全复用 DashboardPage.update_daily_views / calendar / annual_months 计算日历与季度矩阵。"""
    daily_report = analytics.reports.get("每日持仓收益")
    raw_daily_rows = daily_report.rows if daily_report else ()
    daily_rows, live_day = live_daily_rows(raw_daily_rows, display_metrics)
    day_rates = daily_rates(daily_rows, display_metrics, live_day)
    estimate_days = {r.values[0] for r in daily_rows if r.metadata.get("historical_estimate")}

    days_map: dict[str, list] = defaultdict(list)
    for row in daily_rows:
        days_map[row.values[0]].append(row.values[19])

    months = sorted({r.values[0][:7] for r in daily_rows}, reverse=True)
    years = sorted({m[:4] for m in months}, reverse=True)

    by_month: dict[str, Any] = {}
    cal = calendar.Calendar()
    for ym in months:
        y, m = map(int, ym.split("-"))
        weeks_out = []
        for week in cal.monthdatescalendar(y, m):
            totals = []
            week_days = []
            days_out = []
            for day_obj in week[:5]:
                key = day_obj.isoformat()
                in_month = day_obj.month == m
                has_data = in_month and (key in days_map)
                gain = strict_sum(days_map[key]) if has_data else None
                rate = day_rates.get(key) if has_data else None
                if has_data:
                    totals.append(gain)
                    week_days.append(key)
                days_out.append({
                    "date": key if in_month else "",
                    "label": f"{day_obj.month}/{day_obj.day}" if in_month else "",
                    "in_month": in_month,
                    "has_data": has_data,
                    "gain": _dec_to_float(gain),
                    "rate": _dec_to_float(rate),
                    "is_live": bool(in_month and key == live_day),
                    "is_estimate": bool(in_month and key in estimate_days),
                })
            week_total_gain = strict_sum(totals) if totals else None
            week_total_rate = compound_rates(week_days, day_rates) if week_days else None
            weeks_out.append({
                "days": days_out,
                "week_total": {
                    "gain": _dec_to_float(week_total_gain),
                    "rate": _dec_to_float(week_total_rate),
                },
            })
        by_month[ym] = {"month": ym, "weeks": weeks_out}

    by_year: dict[str, Any] = {}
    for y_str in years:
        yr = int(y_str)
        m_gains, a_total = monthly_gains(daily_rows, yr)
        m_rates = monthly_rates(daily_rows, yr, day_rates, display_metrics, live_day)
        q_gains = quarterly_gains(daily_rows, yr)
        q_rates = quarterly_rates(daily_rows, yr, day_rates)
        a_rate = annual_rate(daily_rows, yr, day_rates, display_metrics, live_day)

        months_out = [
            {
                "month": idx + 1,
                "label": f"{idx + 1}月",
                "gain": _dec_to_float(m_gains[idx]),
                "rate": _dec_to_float(m_rates[idx]),
            }
            for idx in range(12)
        ]
        q_labels = ("一季度", "二季度", "三季度", "四季度")
        quarters_out = [
            {
                "quarter": q + 1,
                "label": q_labels[q],
                "gain": _dec_to_float(q_gains[q]),
                "rate": _dec_to_float(q_rates[q]),
            }
            for q in range(4)
        ]
        by_year[y_str] = {
            "year": yr,
            "months": months_out,
            "quarters": quarters_out,
            "annual_total": {
                "gain": _dec_to_float(a_total),
                "rate": _dec_to_float(a_rate),
            },
        }

    return {
        "currency": analytics.scope.reporting_currency,
        "live_day": live_day,
        "months": months,
        "years": years,
        "by_month": by_month,
        "by_year": by_year,
    }


def _format_report_cell(col_name: str, val: Any) -> dict[str, Any]:
    """序列化底部 4 张汇总报表单元格（含精确格式化与红绿着色语义）。"""
    if val is None:
        return {"raw": None, "text": "—", "tone": "muted", "align": "center"}
    if isinstance(val, str):
        display = _CHANNEL_NAME_MAP.get(val.upper(), val) if col_name in ("渠道", "券商") else val
        return {"raw": val, "text": display, "tone": "neutral", "align": "center"}
    if isinstance(val, int) and not isinstance(val, bool):
        return {"raw": val, "text": str(val), "tone": "neutral", "align": "center"}
    if isinstance(val, (Decimal, float)):
        num = val if isinstance(val, Decimal) else Decimal(str(val))
        is_ratio = any(k in col_name for k in _RATIO_COL_KEYWORDS)
        is_signed = any(k in col_name for k in _SIGNED_COL_KEYWORDS) and col_name not in ("净投入($)", "净投入", "当前市值", "当前市值($)", "回本缺口", "回本缺口($)")
        is_int_col = any(col_name.endswith(k) for k in _INT_COL_KEYWORDS)
        if is_int_col:
            return {"raw": int(num), "text": str(int(num)), "tone": "neutral", "align": "center"}
        if is_ratio:
            if col_name in ("市值占比", "占比"):
                text = f"{num:.2%}"
                tone = "neutral"
            else:
                text = f"{num:+.2%}" if num != 0 else "0.00%"
                tone = "profit" if num > 0 else ("loss" if num < 0 else "muted")
            return {"raw": float(num), "text": text, "tone": tone, "align": "center"}
        if is_signed:
            text = f"{num:+,.2f}" if num != 0 else "0.00"
            tone = "profit" if num > 0 else ("loss" if num < 0 else "muted")
            return {"raw": float(num), "text": text, "tone": tone, "align": "center"}
        # 现金允许显示负号红色（融资欠款）
        if "现金" in col_name:
            text = f"{num:+,.2f}" if num < 0 else f"{num:,.2f}"
            tone = "loss" if num < 0 else "neutral"
            return {"raw": float(num), "text": text, "tone": tone, "align": "center"}
        return {"raw": float(num), "text": f"{num:,.2f}", "tone": "neutral", "align": "center"}
    return {"raw": str(val), "text": str(val), "tone": "neutral", "align": "center"}


def _build_summary_reports(reports: dict[str, Any]) -> list[dict[str, Any]]:
    """序列化桌面端 DashboardPage 底部的 4 张汇总报表（渠道汇总、分类汇总、季度矩阵、月度趋势）。"""
    out = []
    for name in _SUMMARY_REPORT_NAMES:
        rep = reports.get(name)
        if rep is None:
            continue
        cols = list(rep.columns)
        rows = [
            [_format_report_cell(cols[idx] if idx < len(cols) else "", cell) for idx, cell in enumerate(r.values)]
            for r in rep.rows
        ]
        out.append({
            "name": rep.name or name,
            "columns": cols,
            "rows": rows,
            "note": rep.note or "",
        })
    return out


def build_overview_payload(
    svc: Any,
    scope: Any,
    *,
    live_enabled: bool = True,
    today_service: Any = None,
    user_dict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建 /api/v1/portfolio/overview 完整响应（1:1 对齐客户端 + 向下兼容旧字段）。"""
    res = svc.calculate(scope)
    currency = scope.reporting_currency

    effective_metrics = res.metrics
    effective_reports = dict(res.reports)
    live_active = False
    live_status_text = "历史收盘数据"
    live_covered = 0
    live_total_holdings = len(res.reports["当前持仓"].rows) if "当前持仓" in res.reports else 0
    live_session_name = ""
    now_utc = datetime.now(UTC)

    if not live_enabled:
        live_status_text = "实时行情已关闭 · 收盘参考"
    elif currency != "USD":
        live_status_text = "实时估值暂限 USD 原币，已切换历史汇率折算口径"
    elif today_service is not None:
        try:
            with readonly_connection(svc.path) as conn:
                instruments = instrument_catalog(conn)
            q_status, session, quotes = today_service.quote_snapshot(res, instruments, True, now_utc)
            live_status_text = q_status or "本机行情缓存"
            if session is not None:
                live_report, live_total, _, covered = live_holdings(res, instruments, quotes, session, now_utc)
                effective_metrics = live_metrics(res, live_report, session, now_utc)
                summaries = live_summaries(res, live_report, live_total, session=session, now=now_utc)
                effective_reports.update(summaries)
                effective_reports["实时持仓"] = live_report
                live_active = True
                live_covered = int(covered)
                live_total_holdings = len(live_report.rows)
                live_session_name = session.name
        except Exception:
            live_status_text = "实时行情暂不可用 · 沿用收盘参考"

    display_metrics = overview_metrics(res, effective_metrics)
    metric_map = {m.name: m.value for m in display_metrics}
    daily_rows = res.reports["每日持仓收益"].rows if "每日持仓收益" in res.reports else ()
    metric_cards = [_format_metric_card(idx, m, daily_rows, scope.as_of) for idx, m in enumerate(display_metrics)]

    total_asset_val = metric_map.get("当前总资产")
    total_profit_val = metric_map.get("全时期总盈亏")
    total_profit_rate_val = metric_map.get("全时期收益率")
    today_profit_val = metric_map.get("今日盈亏")
    today_profit_rate_val = metric_map.get("当日收益率")

    # 兼容旧字段：标的分类分布与渠道分布（同时补齐 name/value 避免旧调用空白）
    holdings_rep = effective_reports.get("实时持仓") or effective_reports.get("当前持仓")
    category_rows = []
    stock_value = Decimal("0")
    if holdings_rep:
        cat_map: dict[str, Decimal] = {}
        for r in holdings_rep.rows:
            cat = r.values[1] or "未分类"
            mv = r.values[5] or Decimal("0")
            stock_value += mv
            cat_map[cat] = cat_map.get(cat, Decimal("0")) + mv
        for cat, val in cat_map.items():
            category_rows.append({"name": cat, "value": _dec_to_float(val)})

    channel_rows = []
    total_cash = Decimal("0")
    ch_rep = effective_reports.get("渠道汇总")
    if ch_rep:
        for r in ch_rep.rows:
            c_cash = r.values[12] if len(r.values) > 12 else None
            if c_cash is not None:
                total_cash += Decimal(str(c_cash))
            c_asset = r.values[1] or Decimal("0")
            ch_raw = str(r.values[0])
            ch_cn = _CHANNEL_NAME_MAP.get(ch_raw.upper(), ch_raw)
            channel_rows.append({
                "name": ch_cn,
                "value": _dec_to_float(c_asset),
                "channel": ch_raw,
                "total_asset": _dec_to_float(c_asset),
                "cash": _dec_to_float(c_cash),
                "stock_value": _dec_to_float(c_asset - (c_cash or Decimal("0"))),
            })

    cash_balance_val = (
        total_cash
        if total_cash > 0
        else (total_asset_val - stock_value if total_asset_val is not None else Decimal("0"))
    )

    kpis = {
        "total_asset": _dec_to_float(total_asset_val),
        "total_profit": _dec_to_float(total_profit_val),
        "total_profit_rate": f"{float(total_profit_rate_val) * 100:.2f}%" if total_profit_rate_val is not None else "—",
        "today_profit": _dec_to_float(today_profit_val),
        "today_profit_rate": f"{float(today_profit_rate_val) * 100:.2f}%" if today_profit_rate_val is not None else "—",
        "cash_balance": _dec_to_float(cash_balance_val),
        "stock_value": _dec_to_float(stock_value),
        "net_invested": _dec_to_float(metric_map.get("回本缺口")),
        "holdings_count": len(holdings_rep.rows) if holdings_rep else 0,
        "currency": currency,
        "allocations": category_rows,
    }

    cash_summary = _build_cash_summary(res, total_asset_val)
    calendar_data = _build_calendar_and_annual(res, display_metrics)
    summary_reports = _build_summary_reports(effective_reports)

    return {
        "status": "ok",
        "snapshot_id": datetime.now(BJ_TZ).isoformat(timespec="seconds"),
        "as_of": scope.as_of.isoformat(),
        "currency": currency,
        "user": user_dict,
        "live_status": {
            "enabled": bool(live_enabled),
            "active": live_active,
            "status_text": live_status_text,
            "refreshed_at": now_utc.astimezone(BJ_TZ).strftime("%H:%M:%S"),
            "covered": live_covered,
            "total_holdings": live_total_holdings,
            "session_name": live_session_name,
        },
        "metric_cards": metric_cards,
        "cash_summary": cash_summary,
        "calendar_data": calendar_data,
        "summary_reports": summary_reports,
        # 向下兼容旧字段
        "metrics": {m.name: _dec_to_float(m.value) for m in display_metrics},
        "overview": kpis,
        "kpis": kpis,
        "category_distribution": category_rows,
        "channel_distribution": channel_rows,
        "data_asof": getattr(res, "latest_profit_day", None) or date.today().isoformat(),
    }
