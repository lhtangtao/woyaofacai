"""Unified holdings management service powering both Desktop and Web.

Provides:
1. Holdings dashboard totals, breakdowns by person/broker/stock, and distribution donut data.
2. Unified holdings detail items supporting person, broker, and stock viewing dimensions.
3. Stock right drawer details:
   - Top metrics (quantity, cost, current price, market value, floating pnl, cumulative pnl)
   - 11-column trade history with cost changes and latest quote
   - Holding analysis (quantity and cost trajectory)
   - PnL analysis (cumulative return curve with buy/sell execution markers)
   - Monthly performance breakdown
"""
import logging
import sqlite3
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import time
from typing import Any

from portfolio.domain.analytics import ReportRow, ZERO, ratio, strict_sum
from portfolio.domain.models import QueryScope
from portfolio.paths import DATABASE_PATH
from portfolio.services.post_trade_positions import attach_post_trade_positions
from portfolio.services.trades_service import TradesService

logger = logging.getLogger(__name__)


def serialize_val(val: Any) -> Any:
    """Format Decimal or numbers safely for JSON or UI display."""
    if val is None:
        return None
    if isinstance(val, Decimal):
        if val.is_nan() or val.is_infinite():
            return None
        return float(val)
    return val



# One column contract for the table and CSV on both clients.
CLOSED_PERSON_COLUMNS = (
    ("person_name", "归属人员", "text"), ("channel", "券商渠道", "text"), ("ticker", "Ticker", "text"),
    ("first_buy_date", "首次买入日期", "text"), ("last_close_date", "最终清仓时间", "text"),
    ("sell_quantity", "历史总交易数量", "quantity"),
    ("avg_buy_price", "买入均价", "money"), ("avg_sell_price", "卖出均价", "money"),
    ("close_price", "最后清仓价", "money"), ("current_price", "当前价", "money"),
    ("post_close_change", "清仓后涨跌幅", "rate"), ("total_buy_amount", "买入总额", "money"),
    ("total_sell_amount", "卖出总额", "money"), ("realized_pnl", "已实现盈亏", "gain"),
    ("realized_pnl_rate", "已实现收益率", "rate"), ("buy_count", "买入次数", "count"),
    ("sell_count", "卖出次数", "count"),
)
CLOSED_ACCOUNT_COLUMNS = (
    ("channel", "券商渠道", "text"), ("ticker", "Ticker", "text"),
    ("sell_quantity", "历史总交易数量", "quantity"),
    ("total_buy_amount", "历史总买入金额", "money"), ("total_sell_amount", "历史总卖出金额", "money"),
    ("realized_pnl", "清仓收益", "gain"), ("operation_count", "操作笔数", "count"),
    ("avg_buy_price", "买入均价", "money"), ("avg_sell_price", "卖出均价", "money"),
    ("close_price", "最后清仓价", "money"), ("current_price", "当前价", "money"),
    ("post_close_change", "清仓后涨跌幅", "rate"), ("first_buy_date", "首次买入时间", "text"),
    ("last_close_date", "最终清仓时间", "text"), ("category", "股票分类", "text"),
)
CHANNEL_LABELS = {
    "LONGBRIDGE": "长桥",
    "LONG BRIDGE": "长桥",
    "FIRSTRADE": "第一证券",
    "SCHWAB": "嘉信",
    "BBAE": "BBAE",
    "FUTU": "富途",
    "TIGER": "老虎",
}


def channel_label(raw: Any) -> str:
    """将券商代码或混合文本统一转换为中文渠道显示名"""
    text = str(raw or "").strip()
    if not text:
        return ""
    return CHANNEL_LABELS.get(text.upper(), text)


def _match_broker(broker_filter: str | None, channel: str | None = None, code: str | None = None) -> bool:
    """中英文券商名称与代码双向容错匹配"""
    if not broker_filter:
        return True
    bf = broker_filter.strip().casefold()
    if not bf:
        return True
    filter_ids = {bf}
    for k, v in CHANNEL_LABELS.items():
        if k.casefold() == bf or v.casefold() == bf:
            filter_ids.add(k.casefold())
            filter_ids.add(v.casefold())
    row_ids: set[str] = set()
    for raw in (channel, code):
        val = (raw or "").strip()
        if val:
            row_ids.add(val.casefold())
            lbl = CHANNEL_LABELS.get(val.upper())
            if lbl:
                row_ids.add(lbl.casefold())
    return any(f in r or (len(r) >= 2 and r in f) for f in filter_ids for r in row_ids)


def closed_columns(mode):
    return CLOSED_ACCOUNT_COLUMNS if mode == "account" else CLOSED_PERSON_COLUMNS


def _compute_split_adjustment(
    inst_id: int | None,
    acc_id: int | None,
    last_close_date: str | None,
    as_of_iso: str | None,
    actions_map: dict[int, list[dict[str, Any]]],
    accounts_map: dict[int, str],
) -> tuple[Decimal, bool, str | None]:
    """计算清仓日之后的累计拆并股折算系数与说明。"""
    split_factor = Decimal(1)
    split_notes_list: list[str] = []
    if last_close_date and as_of_iso and inst_id in actions_map:
        broker_code = accounts_map.get(acc_id, "")
        for act in actions_map[inst_id]:
            if last_close_date < act["effective_date"] <= as_of_iso:
                if act["broker_scope"] in ("ALL", broker_code):
                    split_factor *= act["factor"]
                    split_notes_list.append(act["desc"])
    is_split_adjusted = split_factor != Decimal(1) and split_factor > ZERO
    split_notes = "; ".join(split_notes_list) if is_split_adjusted else None
    return split_factor, is_split_adjusted, split_notes


def closed_account_rows(report, *, broker=None, ticker=None, search=None, account_ids=None, analytics=None, db_path: str | Path | None = None):
    """Project the already scoped legacy report, keeping one row per account/security."""
    broker = (broker or "").strip().casefold()
    ticker = (ticker or "").strip().casefold()
    search = (search or "").strip().casefold()

    # 从交易回放提取按账户+标的最新一次卖出成交价作为「最后清仓价」
    closing_prices: dict[tuple[int, int], tuple[str | None, Decimal]] = {}
    replay = analytics.reports.get("交易回放") if (analytics and hasattr(analytics, "reports")) else None
    if replay is not None:
        for replay_row in reversed(replay.rows):
            meta = replay_row.metadata
            if meta.get("kind") == "MARKET_TRADE" and meta.get("side") == "SELL":
                price = replay_row.values[6]
                if price is not None and price > ZERO:
                    day = meta.get("business_date") or str(replay_row.values[0])[:10]
                    closing_prices[(meta.get("account_id"), meta.get("instrument_id"))] = (day, price)

    actions_map: dict[int, list[dict[str, Any]]] = {}
    accounts_map: dict[int, str] = {}
    if db_path and closing_prices:
        actions_map, accounts_map = HoldingsManagementService.get_corporate_actions_map(db_path=db_path)
    as_of_iso = analytics.scope.as_of.isoformat() if (analytics and getattr(analytics, "scope", None)) else None

    rows = []
    for row in report.rows:
        account_id = row.metadata["account_id"]
        instrument_id = row.metadata["instrument_id"]
        if account_ids is not None and account_id not in account_ids:
            continue
        code, category, symbol, buy_qty, sell_qty, buy, sell, pnl, count, avg_buy, avg_sell, quote, first, last = row.values
        channel = CHANNEL_LABELS.get(code, code)
        if broker and broker not in f"{channel} {code}".casefold():
            continue
        if ticker and ticker != symbol.casefold():
            continue
        if search and search not in f"{channel} {code} {symbol} {category} #{account_id}".casefold():
            continue

        close_entry = closing_prices.get((account_id, instrument_id))
        orig_close_price = close_entry[1] if close_entry else None
        close_day = (close_entry[0] if close_entry else None) or (str(last)[:10] if last else None)
        split_factor, is_split_adjusted, split_notes = _compute_split_adjustment(
            instrument_id, account_id, close_day, as_of_iso, actions_map, accounts_map
        )
        close_price = (orig_close_price / split_factor) if (orig_close_price is not None and is_split_adjusted) else orig_close_price

        # 若发生过除权，avg_sell（原币）按折算系数换算后与现价对比；当前无除权则直接使用当前价与平均清仓价对比
        currency = row.metadata.get("currency") or "USD"
        fx = row.metadata.get("fx_rate")
        if currency == "CNY" and fx is not None:
            if close_price is not None:
                close_price = close_price * fx
            if orig_close_price is not None:
                orig_close_price = orig_close_price * fx
        adj_avg_sell = (avg_sell / split_factor) if (avg_sell is not None and is_split_adjusted) else avg_sell
        if quote is not None and adj_avg_sell is not None and adj_avg_sell > ZERO:
            post_close_change = (quote - adj_avg_sell) / adj_avg_sell
        else:
            post_close_change = None

        rows.append({
            "account_id": account_id, "instrument_id": instrument_id,
            "channel": channel, "ticker": symbol, "category": category,
            "buy_quantity": buy_qty, "sell_quantity": sell_qty, "total_buy_amount": buy,
            "total_sell_amount": sell, "realized_pnl": pnl, "operation_count": count,
            "avg_buy_price": avg_buy, "avg_sell_price": avg_sell,
            "close_price": close_price, "orig_close_price": orig_close_price,
            "is_split_adjusted": is_split_adjusted, "split_notes": split_notes,
            "current_price": quote, "post_close_change": post_close_change,
            "first_buy_date": first or None, "last_close_date": last or None,
            "currency": currency,
            "quote_status": row.metadata.get("current_price_status"),
            "quote_time": row.metadata.get("current_price_time"),
        })
    return sorted(rows, key=lambda row: row["last_close_date"] or "", reverse=True)


def _to_dec_closed(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    if isinstance(val, Decimal):
        return None if (val.is_nan() or val.is_infinite()) else val
    try:
        d = Decimal(str(val))
        return None if (d.is_nan() or d.is_infinite()) else d
    except Exception:
        return None


def merge_closed_holdings_by_ticker(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """不分券商渠道，仅按股票代码归类合并已清仓明细（兼容人员与账户两种明细结构）。"""
    if not rows:
        return []

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        tk = str(row.get("ticker") or "").strip().upper()
        if not tk:
            continue
        grouped[tk].append(row)

    merged_rows: list[dict[str, Any]] = []
    for tk, items in grouped.items():
        if len(items) == 1:
            single = dict(items[0])
            single["is_merged_by_stock"] = True
            single["is_cross_channel"] = False
            merged_rows.append(single)
            continue

        buy_qty_sum = ZERO
        has_buy_qty = False
        sell_qty_sum = ZERO
        has_sell_qty = False
        buy_amt_sum = ZERO
        has_buy_amt = False
        sell_amt_sum = ZERO
        has_sell_amt = False
        pnl_sum = ZERO
        has_pnl = False

        buy_cnt = 0
        sell_cnt = 0
        op_cnt = 0

        persons: list[str] = []
        person_ids: set[Any] = set()
        channels: list[str] = []
        categories: list[str] = []
        first_dates: list[str] = []
        last_dates: list[str] = []

        latest_close_day = ""
        latest_close_price: Decimal | None = None
        current_price_dec: Decimal | None = None
        weighted_adj_sell_amt = ZERO
        weighted_adj_sell_qty = ZERO
        has_split_adj = False

        for it in items:
            bq = _to_dec_closed(it.get("buy_quantity"))
            if bq is not None:
                buy_qty_sum += bq
                has_buy_qty = True

            sq = _to_dec_closed(it.get("sell_quantity"))
            if sq is not None:
                sell_qty_sum += sq
                has_sell_qty = True

            ba = _to_dec_closed(it.get("total_buy_amount"))
            if ba is not None:
                buy_amt_sum += ba
                has_buy_amt = True

            sa = _to_dec_closed(it.get("total_sell_amount"))
            if sa is not None:
                sell_amt_sum += sa
                has_sell_amt = True

            pnl = _to_dec_closed(it.get("realized_pnl"))
            if pnl is not None:
                pnl_sum += pnl
                has_pnl = True

            buy_cnt += int(it.get("buy_count") or 0)
            sell_cnt += int(it.get("sell_count") or 0)
            op_cnt += int(it.get("operation_count") or 0)

            p_name = str(it.get("person_name") or "").strip()
            if p_name:
                persons.append(p_name)
            if it.get("person_id") is not None:
                person_ids.add(it.get("person_id"))

            ch = channel_label(str(it.get("channel") or "").split(" · #")[0].strip())
            if ch:
                channels.append(ch)

            cat = str(it.get("category") or "").strip()
            if cat:
                categories.append(cat)

            fd = str(it.get("first_buy_date") or "").strip()
            if fd:
                first_dates.append(fd)
            ld = str(it.get("last_close_date") or "").strip()
            if ld:
                last_dates.append(ld)

            cp_close = _to_dec_closed(it.get("close_price"))
            if cp_close is not None and (not latest_close_day or ld >= latest_close_day):
                latest_close_day = ld
                latest_close_price = cp_close

            if current_price_dec is None:
                curr_p = _to_dec_closed(it.get("current_price"))
                if curr_p is not None:
                    current_price_dec = curr_p

            if it.get("is_split_adjusted"):
                has_split_adj = True
            avg_s = _to_dec_closed(it.get("avg_sell_price"))
            if avg_s is not None and sq is not None and sq > ZERO:
                sf = _to_dec_closed(it.get("split_factor"))
                if sf is not None and sf > ZERO and it.get("is_split_adjusted"):
                    weighted_adj_sell_amt += (avg_s / sf) * sq
                else:
                    weighted_adj_sell_amt += avg_s * sq
                weighted_adj_sell_qty += sq

        unique_persons = list(dict.fromkeys(persons))
        if not unique_persons:
            person_disp = "—"
        elif len(unique_persons) <= 2:
            person_disp = " / ".join(unique_persons)
        else:
            person_disp = f"{unique_persons[0]} 等{len(unique_persons)}人"

        unique_channels = list(dict.fromkeys(channels))
        channel_disp = " / ".join(unique_channels) if unique_channels else "—"

        buy_denom = buy_qty_sum if (has_buy_qty and buy_qty_sum > ZERO) else (sell_qty_sum if (has_sell_qty and sell_qty_sum > ZERO) else ZERO)
        avg_buy_dec = ratio(buy_amt_sum, buy_denom) if (has_buy_amt and buy_denom > ZERO) else None
        avg_sell_dec = ratio(sell_amt_sum, sell_qty_sum) if (has_sell_amt and has_sell_qty and sell_qty_sum > ZERO) else None
        pnl_rate_dec = ratio(pnl_sum, buy_amt_sum) if (has_pnl and has_buy_amt and buy_amt_sum > ZERO) else None

        adj_sell_ref = (
            ratio(weighted_adj_sell_amt, weighted_adj_sell_qty)
            if (has_split_adj and weighted_adj_sell_qty > ZERO)
            else avg_sell_dec
        )
        post_close_dec = (
            ratio(current_price_dec - adj_sell_ref, adj_sell_ref)
            if (current_price_dec is not None and adj_sell_ref is not None and adj_sell_ref > ZERO)
            else None
        )

        # 保留来源值类型风格（Account 模式使用 Decimal，Person 序列化结构兼容 float/Decimal）
        use_decimal_type = any(isinstance(it.get("realized_pnl"), Decimal) for it in items)
        fmt = (lambda v: v) if use_decimal_type else serialize_val

        merged_item = dict(items[0])
        merged_item.update({
            "ticker": tk,
            "person_id": next(iter(person_ids)) if len(person_ids) == 1 else None,
            "person_name": person_disp,
            "account_id": None,
            "channel": channel_disp,
            "category": categories[0] if categories else merged_item.get("category"),
            "first_buy_date": min(first_dates) if first_dates else None,
            "last_close_date": max(last_dates) if last_dates else None,
            "buy_quantity": fmt(buy_qty_sum) if has_buy_qty else None,
            "sell_quantity": fmt(sell_qty_sum) if has_sell_qty else None,
            "total_buy_amount": fmt(buy_amt_sum) if has_buy_amt else None,
            "total_sell_amount": fmt(sell_amt_sum) if has_sell_amt else None,
            "realized_pnl": fmt(pnl_sum) if has_pnl else None,
            "realized_pnl_rate": fmt(pnl_rate_dec),
            "avg_buy_price": fmt(avg_buy_dec),
            "avg_sell_price": fmt(avg_sell_dec),
            "close_price": fmt(latest_close_price),
            "current_price": fmt(current_price_dec),
            "post_close_change": fmt(post_close_dec),
            "buy_count": buy_cnt,
            "sell_count": sell_cnt,
            "operation_count": op_cnt,
            "is_merged_by_stock": True,
            "is_cross_channel": len(unique_channels) > 1,
        })
        merged_rows.append(merged_item)

    merged_rows.sort(key=lambda r: str(r.get("last_close_date") or ""), reverse=True)
    return merged_rows


class HoldingsManagementService:
    @staticmethod
    def get_dashboard_data(analytics, scope: QueryScope | None = None, person_id: int | None = None, broker: str | None = None) -> dict[str, Any]:
        """Compute top 4 cards, person/broker/stock summaries, and distribution data."""
        start_t = time.monotonic()
        if not analytics or not hasattr(analytics, "reports"):
            return {
                "cards": {},
                "person_summary": [],
                "broker_summary": [],
                "stock_summary": [],
                "distribution": {"by_person": [], "by_broker": [], "by_stock": []},
            }

        pa = analytics.reports.get("人员资产")
        th = analytics.reports.get("当前持仓")
        ch = analytics.reports.get("清仓收益")
        sh = analytics.reports.get("股票汇总")
        qh = analytics.reports.get("渠道汇总")

        pa_rows = pa.rows if pa else ()
        if person_id is not None and pa_rows:
            pa_rows = tuple(r for r in pa_rows if r.metadata.get("person_id") == person_id)
        if broker and pa_rows:
            pa_rows = tuple(
                r for r in pa_rows
                if _match_broker(broker, r.values[1], r.metadata.get("broker_code"))
            )

        # 实时行情叠加：优先使用最新实时报价更新持有中标的的市值、浮动盈亏与浮动收益率
        latest_quotes_map = HoldingsManagementService.get_latest_quotes_map()
        if latest_quotes_map and pa_rows:
            enriched_pa_rows = []
            for r in pa_rows:
                tk = r.values[2] or ""
                qty = r.values[3]
                st = r.values[4] or "持有中"
                cost_p = r.values[5]
                raw_mv = r.values[7] or Decimal(0)
                raw_pnl = r.values[8] if r.values[8] is not None else Decimal(0)
                net_inv = r.values[12] if len(r.values) > 12 and isinstance(r.values[12], Decimal) else None
                live_p = latest_quotes_map.get(tk.upper())
                if st in ("持有中", "当前持仓") and live_p is not None and qty and qty > ZERO:
                    curr_p = live_p
                    mv = qty * curr_p
                    pnl = (mv - net_inv) if (net_inv is not None) else (mv - (qty * cost_p) if cost_p is not None else raw_pnl)
                    pnl_rate = ratio(curr_p - cost_p, cost_p) if (cost_p is not None and cost_p > ZERO) else None
                    new_vals = list(r.values)
                    new_vals[6] = curr_p
                    new_vals[7] = mv
                    new_vals[8] = pnl
                    new_vals[9] = pnl_rate
                    enriched_pa_rows.append(ReportRow(tuple(new_vals), r.metadata))
                else:
                    enriched_pa_rows.append(r)
            pa_rows = tuple(enriched_pa_rows)

        th_rows = th.rows if th else ()
        ch_rows = ch.rows if ch else ()
        sh_rows = sh.rows if sh else ()
        qh_rows = qh.rows if qh else ()

        # --- Top 4 Cards ---
        total_market_value = sum(
            (r.values[7] for r in pa_rows if r.values[4] == "持有中" and isinstance(r.values[7], Decimal)),
            Decimal(0),
        )
        total_floating_pnl = sum(
            (r.values[8] for r in pa_rows if r.values[4] == "持有中" and isinstance(r.values[8], Decimal)),
            Decimal(0),
        )
        total_closed_pnl = sum(
            (r.values[8] for r in pa_rows if r.values[4] == "已清仓" and isinstance(r.values[8], Decimal)),
            Decimal(0),
        )
        total_cumulative_pnl = total_floating_pnl + total_closed_pnl

        # Net invested / Total capital
        open_net = sum(
            (r.values[12] for r in pa_rows if r.values[4] == "持有中" and isinstance(r.values[12], Decimal)),
            Decimal(0),
        )
        closed_net = sum(
            (r.values[12] for r in pa_rows if r.values[4] == "已清仓" and isinstance(r.values[12], Decimal)),
            Decimal(0),
        )
        total_invested = open_net + closed_net
        if total_invested <= 0:
            total_invested = total_market_value - total_cumulative_pnl

        floating_pnl_rate = ratio(total_floating_pnl, open_net) if open_net > 0 else None
        cumulative_pnl_rate = ratio(total_cumulative_pnl, total_invested) if total_invested > 0 else None

        # Stock counts
        all_tickers = {r.values[2] for r in pa_rows if r.values[2]}
        open_tickers = {r.values[2] for r in pa_rows if r.values[4] == "持有中" and r.values[2]}
        closed_only_tickers = {r.values[2] for r in pa_rows if r.values[4] == "已清仓" and r.values[2]} - open_tickers

        cards = {
            "total_market_value": serialize_val(total_market_value),
            "floating_pnl": serialize_val(total_floating_pnl),
            "floating_pnl_rate": serialize_val(floating_pnl_rate),
            "total_stock_count": len(all_tickers),
            "open_stock_count": len(open_tickers),
            "closed_stock_count": len(closed_only_tickers),
            "cumulative_pnl": serialize_val(total_cumulative_pnl),
            "cumulative_pnl_rate": serialize_val(cumulative_pnl_rate),
            "total_invested": serialize_val(total_invested),
            "realized_pnl": serialize_val(total_closed_pnl),
        }

        # --- 1. 人员持仓汇总 ---
        person_groups: dict[Any, dict[str, Any]] = {}
        for r in pa_rows:
            p_id = r.metadata.get("person_id")
            p_name = r.values[0] or "未知人员"
            if p_id not in person_groups:
                person_groups[p_id] = {
                    "person_id": p_id,
                    "name": p_name,
                    "market_value": Decimal(0),
                    "total_pnl": Decimal(0),
                    "net_invested": Decimal(0),
                    "has_net": False,
                    "all_stocks": set(),
                    "open_stocks": set(),
                    "closed_stocks": set(),
                }
            item = person_groups[p_id]
            ticker = r.values[2]
            if ticker:
                item["all_stocks"].add(ticker)
                if r.values[4] == "持有中":
                    item["open_stocks"].add(ticker)
                    if isinstance(r.values[7], Decimal):
                        item["market_value"] += r.values[7]
                    if isinstance(r.values[8], Decimal):
                        item["total_pnl"] += r.values[8]
                    if len(r.values) > 12 and isinstance(r.values[12], Decimal):
                        item["net_invested"] += r.values[12]
                        item["has_net"] = True
                elif r.values[4] == "已清仓":
                    item["closed_stocks"].add(ticker)
                    if isinstance(r.values[8], Decimal):
                        item["total_pnl"] += r.values[8]
                    if len(r.values) > 12 and isinstance(r.values[12], Decimal):
                        item["net_invested"] += r.values[12]
                        item["has_net"] = True

        person_summary = []
        for p_id, item in sorted(person_groups.items(), key=lambda x: str(x[1]["name"])):
            closed_count = len(item["closed_stocks"] - item["open_stocks"])
            mv = item["market_value"]
            principal = item["net_invested"] if item["has_net"] else (mv - item["total_pnl"])
            base = principal if principal > 0 else (mv - item["total_pnl"])
            p_rate = ratio(item["total_pnl"], base) if base > 0 else None
            person_summary.append({
                "person_id": p_id,
                "name": item["name"],
                "market_value": serialize_val(mv),
                "principal": serialize_val(principal),
                "total_pnl": serialize_val(item["total_pnl"]),
                "pnl_rate": serialize_val(p_rate),
                "total_stocks": len(item["all_stocks"]),
                "open_stocks": len(item["open_stocks"]),
                "closed_stocks": closed_count,
            })

        # --- 2. 券商持仓汇总 ---
        broker_summary = []
        if qh_rows and person_id is None and not broker:
            for r in qh_rows:
                channel = channel_label(r.values[0])
                mv = r.values[1] or Decimal(0)
                pnl = r.values[8] or Decimal(0)
                net = r.values[2] if r.values[2] is not None else (mv - pnl)
                b_rate = ratio(pnl, net if net > 0 else (mv - pnl))
                cash = r.values[12]
                broker_summary.append({
                    "channel": channel,
                    "market_value": serialize_val(mv),
                    "principal": serialize_val(net),
                    "total_pnl": serialize_val(pnl),
                    "pnl_rate": serialize_val(b_rate),
                    "cash": serialize_val(cash),
                })
        else:
            # Fallback by grouping pa_rows by channel
            b_groups: dict[str, dict[str, Any]] = defaultdict(lambda: {"mv": Decimal(0), "pnl": Decimal(0), "net": Decimal(0), "has_net": False})
            for r in pa_rows:
                ch_name = channel_label(r.values[1] or "未知渠道")
                if isinstance(r.values[7], Decimal) and r.values[4] == "持有中":
                    b_groups[ch_name]["mv"] += r.values[7]
                if isinstance(r.values[8], Decimal):
                    b_groups[ch_name]["pnl"] += r.values[8]
                if len(r.values) > 12 and isinstance(r.values[12], Decimal):
                    b_groups[ch_name]["net"] += r.values[12]
                    b_groups[ch_name]["has_net"] = True
            for ch_name, b_data in sorted(b_groups.items()):
                principal = b_data["net"] if b_data["has_net"] else (b_data["mv"] - b_data["pnl"])
                b_rate = ratio(b_data["pnl"], principal) if principal > 0 else None
                broker_summary.append({
                    "channel": ch_name,
                    "market_value": serialize_val(b_data["mv"]),
                    "principal": serialize_val(principal),
                    "total_pnl": serialize_val(b_data["pnl"]),
                    "pnl_rate": serialize_val(b_rate),
                    "cash": None,
                })

        # --- 3. 股票持仓汇总 ---
        stock_groups: dict[str, dict[str, Any]] = {}
        for r in pa_rows:
            tk = r.values[2]
            if not tk:
                continue
            if tk not in stock_groups:
                stock_groups[tk] = {
                    "ticker": tk,
                    "market_value": Decimal(0),
                    "floating_pnl": Decimal(0),
                    "total_pnl": Decimal(0),
                    "net_invested": Decimal(0),
                    "has_net": False,
                    "quantity": Decimal(0),
                    "status": "已清仓",
                }
            sg = stock_groups[tk]
            if r.values[4] == "持有中":
                sg["status"] = "持有中"
                if isinstance(r.values[3], Decimal):
                    sg["quantity"] += r.values[3]
                if isinstance(r.values[7], Decimal):
                    sg["market_value"] += r.values[7]
                if isinstance(r.values[8], Decimal):
                    sg["floating_pnl"] += r.values[8]
                    sg["total_pnl"] += r.values[8]
                if len(r.values) > 12 and isinstance(r.values[12], Decimal):
                    sg["net_invested"] += r.values[12]
                    sg["has_net"] = True
            elif r.values[4] == "已清仓":
                if isinstance(r.values[8], Decimal):
                    sg["total_pnl"] += r.values[8]
                if len(r.values) > 12 and isinstance(r.values[12], Decimal):
                    sg["net_invested"] += r.values[12]
                    sg["has_net"] = True

        stock_summary = []
        for tk, sg in sorted(stock_groups.items(), key=lambda x: (x[1]["status"] != "持有中", -x[1]["market_value"])):
            principal = sg["net_invested"] if sg["has_net"] else (sg["market_value"] - sg["total_pnl"])
            base = principal if principal > 0 else (sg["market_value"] - sg["total_pnl"])
            s_rate = ratio(sg["total_pnl"], base) if base > 0 else None
            stock_summary.append({
                "ticker": tk,
                "market_value": serialize_val(sg["market_value"]),
                "principal": serialize_val(principal),
                "floating_pnl": serialize_val(sg["floating_pnl"]),
                "total_pnl": serialize_val(sg["total_pnl"]),
                "pnl_rate": serialize_val(s_rate),
                "quantity": serialize_val(sg["quantity"]),
                "status": sg["status"],
            })

        # --- 4. 资产分布图数据 (Donut) ---
        dist_person = []
        if total_market_value > 0:
            for item in sorted(person_summary, key=lambda x: -float(x["market_value"] or 0)):
                mv = float(item["market_value"] or 0)
                if mv > 0:
                    dist_person.append({
                        "name": item["name"],
                        "value": mv,
                        "percent": round(mv / float(total_market_value) * 100, 2),
                    })

        dist_broker = []
        if total_market_value > 0:
            for item in sorted(broker_summary, key=lambda x: -float(x["market_value"] or 0)):
                mv = float(item["market_value"] or 0)
                if mv > 0:
                    dist_broker.append({
                        "name": item["channel"],
                        "value": mv,
                        "percent": round(mv / float(total_market_value) * 100, 2),
                    })

        dist_stock = []
        if total_market_value > 0:
            for item in sorted(stock_summary, key=lambda x: -float(x["market_value"] or 0)):
                mv = float(item["market_value"] or 0)
                if mv > 0:
                    dist_stock.append({
                        "name": item["ticker"],
                        "value": mv,
                        "percent": round(mv / float(total_market_value) * 100, 2),
                    })

        elapsed_ms = (time.monotonic() - start_t) * 1000
        logger.info(
            f"[持仓管理主页] 仪表板数据就绪，耗时 {elapsed_ms:.1f}ms (人员汇总: {len(person_summary)} 条, 券商汇总: {len(broker_summary)} 条, 股票汇总: {len(stock_summary)} 条)"
        )

        return {
            "cards": cards,
            "person_summary": person_summary,
            "broker_summary": broker_summary,
            "stock_summary": stock_summary,
            "distribution": {
                "by_person": dist_person,
                "by_broker": dist_broker,
                "by_stock": dist_stock,
            },
        }

    @staticmethod
    def get_trade_counts_map(db_path: str | Path | None = None) -> dict[tuple[int, int, int], tuple[int, int]] | None:
        """Batch query historical valid buy and sell trade counts with read-only connection and busy timeout.
        
        Returns:
            Dict mapping (person_id, account_id, instrument_id) -> (buy_count, sell_count)
            or None if the query fails.
        """
        stats_map = HoldingsManagementService.get_trade_stats_map(db_path=db_path)
        if stats_map is None:
            return None
        return {k: (v["buy_count"], v["sell_count"]) for k, v in stats_map.items()}

    @staticmethod
    def get_latest_quotes_map(quote_path: str | Path | None = None) -> dict[str, Decimal]:
        """Query latest available market quotes from live_quotes sqlite cache.

        Prioritizes the most recent quote by quoted_at timestamp across sessions
        (Overnight / Pre / Intraday / Post), breaking ties by the natural trading session sequence.
        """
        try:
            from portfolio.paths import quote_cache_path
            target_path = Path(quote_path) if quote_path else quote_cache_path()
            if not target_path.exists():
                return {}
            conn = sqlite3.connect(f"{target_path.as_uri()}?mode=ro", uri=True, timeout=5.0)
            conn.execute("PRAGMA busy_timeout = 5000")
            cursor = conn.cursor()
            cursor.execute("SELECT symbol, session, price, quoted_at FROM latest_quotes ORDER BY quoted_at ASC")
            rows = cursor.fetchall()
            conn.close()

            # Session progression order when quoted_at timestamps are identical
            session_order = {"PRE": 1, "INTRADAY": 2, "POST": 3, "OVERNIGHT": 4}
            latest_map: dict[str, tuple[datetime, int, Decimal]] = {}
            for sym, session, val, stamp in rows:
                clean_sym = sym.split(".")[0].upper()
                try:
                    p = Decimal(str(val))
                    if p <= 0:
                        continue
                except Exception:
                    continue
                try:
                    dt = datetime.fromisoformat(str(stamp))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                except Exception:
                    continue
                prio = session_order.get(str(session).upper(), 0)

                if clean_sym not in latest_map:
                    latest_map[clean_sym] = (dt, prio, p)
                else:
                    old_dt, old_prio, _ = latest_map[clean_sym]
                    if dt > old_dt or (dt == old_dt and prio >= old_prio):
                        latest_map[clean_sym] = (dt, prio, p)

            result: dict[str, Decimal] = {}
            for k, (_, _, price) in latest_map.items():
                result[k] = price
                result[f"{k}.US"] = price
            return result
        except Exception as e:
            logger.debug(f"[实时行情查询] 读取本地行情缓存跳过: {e}")
            return {}

    @staticmethod
    def get_corporate_actions_map(
        db_path: str | Path | None = None,
    ) -> tuple[dict[int, list[dict[str, Any]]], dict[int, str]]:
        """Batch query active corporate actions (SPLIT, REVERSE_SPLIT) and broker accounts.

        Returns:
            (actions_map, accounts_map):
            - actions_map: mapping instrument_id -> list of action dicts sorted by effective_date asc
            - accounts_map: mapping account_id -> broker_code
        """
        start_t = time.monotonic()
        target_path = Path(db_path).expanduser().resolve() if db_path else DATABASE_PATH
        if not target_path.exists():
            return {}, {}
        try:
            conn = sqlite3.connect(f"{target_path.as_uri()}?mode=ro", uri=True, timeout=10.0)
            conn.execute("PRAGMA busy_timeout = 10000")
            cursor = conn.cursor()

            cursor.execute("SELECT id, broker_code FROM broker_accounts")
            accounts_map = {int(r[0]): str(r[1]).upper() for r in cursor.fetchall()}

            cursor.execute(
                """
                SELECT instrument_id, effective_date, action_type, broker_scope, ratio_numerator, ratio_denominator
                FROM corporate_actions
                WHERE record_state = 'ACTIVE' AND action_type IN ('SPLIT', 'REVERSE_SPLIT')
                ORDER BY effective_date ASC
                """
            )
            actions_map: dict[int, list[dict[str, Any]]] = {}
            for r in cursor.fetchall():
                inst_id = int(r[0])
                eff_date = str(r[1])[:10]
                act_type = str(r[2]).upper()
                broker_scope = str(r[3]).upper()
                num = int(r[4])
                den = int(r[5]) if r[5] else 1
                if den == 0:
                    continue
                factor = Decimal(num) / Decimal(den)
                if factor > 1:
                    ratio_desc = f"{num // den if num % den == 0 else f'{factor:.2f}'}:1 拆股"
                elif factor < 1:
                    inv = Decimal(1) / factor
                    ratio_desc = f"1:{round(inv) if abs(inv - round(inv)) < 0.001 else f'{inv:.2f}'} 并股"
                else:
                    ratio_desc = "1:1"
                actions_map.setdefault(inst_id, []).append({
                    "effective_date": eff_date,
                    "action_type": act_type,
                    "broker_scope": broker_scope,
                    "ratio_numerator": num,
                    "ratio_denominator": den,
                    "factor": factor,
                    "desc": f"{eff_date} {ratio_desc}",
                })
            conn.close()
            elapsed_ms = (time.monotonic() - start_t) * 1000
            logger.info(f"[除权统计查询] 成功加载 {len(actions_map)} 种标的除权拆并股事件，耗时 {elapsed_ms:.1f}ms")
            return actions_map, accounts_map
        except Exception as e:
            elapsed_ms = (time.monotonic() - start_t) * 1000
            logger.exception(f"[除权统计查询] 查询异常 (耗时 {elapsed_ms:.1f}ms): {e}")
            return {}, {}

    @staticmethod
    def get_trade_stats_map(db_path: str | Path | None = None) -> dict[tuple[int, int, int], dict[str, Any]] | None:
        """Batch query historical valid buy/sell trade counts and dates in one read-only SQL query.

        Returns:
            Dict mapping (person_id, account_id, instrument_id) -> {
                "buy_count": int,
                "sell_count": int,
                "first_buy_date": str | None,
                "last_sell_date": str | None,
            }
            or None if the query fails.
        """
        start_t = time.monotonic()
        target_path = Path(db_path).expanduser().resolve() if db_path else DATABASE_PATH
        if not target_path.exists():
            logger.warning(f"[交易统计查询] 数据库路径不存在: {target_path}")
            return None
        try:
            # Connect in explicit read-only URI mode with 10s busy timeout
            conn = sqlite3.connect(f"{target_path.as_uri()}?mode=ro", uri=True, timeout=10.0)
            conn.execute("PRAGMA busy_timeout = 10000")
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT 
                    po.person_id,
                    po.account_id,
                    po.instrument_id,
                    SUM(CASE WHEN po.operation_kind = 'MARKET_TRADE' AND po.side = 'BUY' THEN 1 ELSE 0 END) AS buy_count,
                    SUM(CASE WHEN po.operation_kind = 'MARKET_TRADE' AND po.side = 'SELL' THEN 1 ELSE 0 END) AS sell_count,
                    MIN(CASE WHEN po.operation_kind = 'MARKET_TRADE' AND po.side = 'BUY' THEN po.business_date ELSE NULL END) AS first_buy_date,
                    MAX(CASE WHEN po.operation_kind = 'MARKET_TRADE' AND po.side = 'SELL' THEN po.business_date ELSE NULL END) AS last_sell_date
                FROM person_operations po
                GROUP BY po.person_id, po.account_id, po.instrument_id
                """
            )
            rows = cursor.fetchall()
            conn.close()
            elapsed_ms = (time.monotonic() - start_t) * 1000
            logger.info(f"[交易统计查询] 批量统计历史买卖次数及日期成功，耗时 {elapsed_ms:.1f}ms，覆盖 {len(rows)} 组标的账户")
            return {
                (int(r[0]), int(r[1]), int(r[2])): {
                    "buy_count": int(r[3] or 0),
                    "sell_count": int(r[4] or 0),
                    "first_buy_date": str(r[5])[:10] if r[5] else None,
                    "last_sell_date": str(r[6])[:10] if r[6] else None,
                }
                for r in rows
            }
        except Exception as e:
            elapsed_ms = (time.monotonic() - start_t) * 1000
            logger.exception(f"[交易统计查询] 查询异常 (耗时 {elapsed_ms:.1f}ms, 目标路径: {target_path}): {e}")
            return None

    @staticmethod
    def get_holdings_detail_rows(
        analytics,
        dimension: str = "person",
        person_id: int | tuple[int, ...] | None = None,
        broker: str | None = None,
        ticker: str | None = None,
        status: str | None = "持有中",
        search: str | None = None,
        db_path: str | Path | None = None,
        account_ids: tuple[int, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Return unified holdings detail rows matching filters (13 cols for 持有中, 17 cols for 已清仓)."""
        start_t = time.monotonic()
        if not analytics or not hasattr(analytics, "reports"):
            return []

        pa = analytics.reports.get("人员资产")
        if not pa:
            return []

        positions_map = getattr(analytics, "positions", {}) or {}
        replay = analytics.reports.get("交易回放") if status == "已清仓" else None
        trade_stats_map = HoldingsManagementService.get_trade_stats_map(db_path=db_path) if replay is None else {}
        closing_trades = {}
        if replay is not None:
            from portfolio.engine.holdings import MIN_OPEN_QUANTITY
            previous_quantities = {}
            for row in reversed(replay.rows):
                meta = row.metadata
                key = (meta.get("person_id"), meta.get("account_id"), meta.get("instrument_id"))
                day = meta.get("business_date") or str(row.values[0])[:10]
                market = meta.get("kind") == "MARKET_TRADE"
                side = meta.get("side")
                quantity, price = row.values[9], row.values[6]
                prior = previous_quantities.get(key)
                previous_quantities[key] = quantity
                if quantity is not None and quantity >= MIN_OPEN_QUANTITY:
                    closing_trades.pop(key, None)
                elif quantity is not None and ZERO <= quantity < MIN_OPEN_QUANTITY and (prior is None or prior >= MIN_OPEN_QUANTITY or (quantity == ZERO and prior > ZERO)):
                    is_sell = market and side == "SELL" and price is not None and price > ZERO
                    closing_trades[key] = (day, price if is_sell else None)
                if not market:
                    continue
                stats = trade_stats_map.setdefault(key, dict(buy_count=0, sell_count=0, first_buy_date=None, last_sell_date=None))
                if side == "BUY":
                    stats["buy_count"] += 1
                    stats["first_buy_date"] = stats["first_buy_date"] or day
                elif side == "SELL":
                    stats["sell_count"] += 1
                    stats["last_sell_date"] = day
        actions_map, accounts_map = HoldingsManagementService.get_corporate_actions_map(db_path=db_path)
        latest_quotes_map = HoldingsManagementService.get_latest_quotes_map()

        search_text = (search or "").strip().upper()
        ticker_filter = (ticker or "").strip().upper()
        broker_filter = (broker or "").strip().upper()
        person_ids = (person_id,) if isinstance(person_id, int) else tuple(person_id) if isinstance(person_id, (tuple, list)) else None

        stock_report = analytics.reports.get('股票汇总')
        categories = {(r.metadata.get('account_id'), r.metadata.get('instrument_id')): r.values[1]
                      for r in (stock_report.rows if stock_report else ()) if len(r.values)>1}
        filtered_items = []
        for r in pa.rows:
            p_name = r.values[0] or ""
            p_id = r.metadata.get("person_id")
            acc_id = r.metadata.get("account_id")
            inst_id = r.metadata.get("instrument_id")
            raw_ch = r.values[1] or ""
            channel = channel_label(raw_ch)
            tk = r.values[2] or ""
            qty = r.values[3]
            st = r.values[4] or "持有中"
            cost_p = r.values[5]
            original = r.metadata.get("original_values", r.values) if st == "已清仓" else r.values
            raw_curr_p = original[6]
            raw_mv = r.values[7] or Decimal(0)
            raw_pnl = original[8] if st == "已清仓" or original[8] is not None else Decimal(0)
            net_inv = r.values[12] if len(r.values) > 12 and isinstance(r.values[12], Decimal) else None

            # Filter checks
            if person_ids is not None and p_id not in person_ids:
                continue
            if account_ids is not None and acc_id not in account_ids:
                continue
            if broker_filter and not _match_broker(broker_filter, channel, r.metadata.get("broker_code") or raw_ch):
                continue
            if ticker_filter and ticker_filter != tk.upper():
                continue
            if status in ("持有中", "当前持仓") and st != "持有中":
                continue
            if status == "已清仓" and st != "已清仓":
                continue
            if search_text:
                combined = f"{p_name} {channel} {raw_ch} {tk}".upper()
                if search_text not in combined:
                    continue

            pos = positions_map.get((p_id, acc_id, inst_id))

            # 实时行情叠加：优先采用最新盘中报价；已清仓股票无最新行情时保持None或数据库收盘价
            live_p = latest_quotes_map.get(tk.upper())
            if live_p is not None:
                curr_p = live_p
            elif st == "已清仓":
                curr_p = raw_curr_p if r.metadata.get("valuation_date") is not None else None
            else:
                curr_p = raw_curr_p

            if st in ("持有中", "当前持仓") and live_p is not None and qty and qty > ZERO:
                mv = qty * curr_p
                if net_inv is not None:
                    pnl = mv - net_inv
                elif cost_p is not None:
                    pnl = mv - (qty * cost_p)
                else:
                    pnl = raw_pnl
            else:
                mv = raw_mv
                pnl = raw_pnl

            # Calculate cost total amount (成本总额 = 数量 * 成本价)
            cost_amount = (qty * cost_p) if (qty is not None and cost_p is not None) else None

            # Calculate pnl rate = (当前最新价 - 成本价) / 成本价
            if cost_p is not None and cost_p > Decimal(0) and curr_p is not None:
                calc_pnl_rate = (curr_p - cost_p) / cost_p
            else:
                calc_pnl_rate = None

            # Buy and Sell counts & dates from batch query
            if trade_stats_map is None:
                buy_count = None
                sell_count = None
                stats_first_buy = None
                stats_last_sell = None
            else:
                st_entry = trade_stats_map.get((p_id, acc_id, inst_id))
                if st_entry:
                    buy_count = st_entry["buy_count"]
                    sell_count = st_entry["sell_count"]
                    stats_first_buy = st_entry["first_buy_date"]
                    stats_last_sell = st_entry["last_sell_date"]
                else:
                    buy_count = 0
                    sell_count = 0
                    stats_first_buy = None
                    stats_last_sell = None

            # Closed position fields reuse the accounting replay.
            first_buy_date = stats_first_buy
            if replay is None and first_buy_date is None and pos and pos.first:
                first_buy_date = str(pos.first)[:10]
            last_close_date = (str(pos.last)[:10] if (pos and pos.last) else None) or stats_last_sell
            closed_quantity = pos.sell_quantity if pos is not None else r.metadata.get("sell_quantity")
            buy_quantity = pos.buy_quantity if pos is not None else r.metadata.get("buy_quantity")
            total_buy_amount = pos.buy if (pos is not None and pos.buy is not None) else None
            total_sell_amount = pos.sell if (pos is not None and pos.sell is not None) else None

            if pos is not None and pos.buy is not None and pos.buy_quantity and pos.buy_quantity > ZERO:
                avg_buy_price = ratio(pos.buy, pos.buy_quantity)
            else:
                avg_buy_price = r.metadata.get("buy_cost")

            if pos is not None and pos.sell is not None and pos.sell_quantity and pos.sell_quantity > ZERO:
                avg_sell_price = ratio(pos.sell, pos.sell_quantity)
            else:
                avg_sell_price = r.metadata.get("sell_price")

            # 清仓价：最近一次使持仓数量归零的有效卖出成交价格
            close_trade = closing_trades.get((p_id, acc_id, inst_id))
            if close_trade is not None:
                last_close_date, orig_close_price = close_trade
            elif replay is None and pos is not None and pos.last_price is not None and (sell_count is None or sell_count > 0 or (pos.sell_quantity and pos.sell_quantity > ZERO)):
                orig_close_price = pos.last_price
            else:
                orig_close_price = None

            # 清仓后拆股/并股折算逻辑：
            # 若清仓后发生了除权拆股/并股事件，需将历史成交价/均价折算至当前口径，以与当前市价进行可比的涨跌幅对比
            split_factor, is_split_adjusted, split_notes = (
                _compute_split_adjustment(
                    inst_id, acc_id, last_close_date, analytics.scope.as_of.isoformat(), actions_map, accounts_map
                )
                if (st == "已清仓" and (orig_close_price is not None or avg_sell_price is not None))
                else (Decimal(1), False, None)
            )
            if is_split_adjusted and orig_close_price is not None:
                adj_close_price = orig_close_price / split_factor
            else:
                adj_close_price = orig_close_price

            close_price = adj_close_price

            # 清仓后涨跌幅 = (当前价 - 平均清仓价) ÷ 平均清仓价（如有清仓后拆股，按除权折算平均清仓价后再比较）
            adj_avg_sell = (avg_sell_price / split_factor) if (avg_sell_price is not None and is_split_adjusted) else avg_sell_price
            if curr_p is not None and adj_avg_sell is not None and adj_avg_sell > ZERO:
                post_close_change = (curr_p - adj_avg_sell) / adj_avg_sell
            else:
                post_close_change = None

            realized_pnl = pnl if st == "已清仓" else None
            if realized_pnl is not None and total_buy_amount is not None and total_buy_amount > ZERO:
                realized_pnl_rate = ratio(realized_pnl, total_buy_amount)
            else:
                realized_pnl_rate = None

            if st == "已清仓" and r.metadata.get("currency") == "CNY":
                # Apply the row's already resolved report FX rate, after comparing USD prices/amounts.
                fx = r.metadata.get("fx_rate")
                def translated(value):
                    return value * fx if fx is not None and value is not None else None
                curr_p = translated(curr_p)
                close_price = translated(close_price)
                orig_close_price = translated(orig_close_price)
                avg_buy_price = translated(avg_buy_price)
                avg_sell_price = translated(avg_sell_price)
                total_buy_amount = translated(total_buy_amount)
                total_sell_amount = translated(total_sell_amount)
                realized_pnl = translated(realized_pnl)

            filtered_items.append({
                "currency": r.metadata.get("currency") or "USD",
                "category": categories.get((acc_id, inst_id)),
                "person_name": p_name,
                "person_id": p_id,
                "account_id": acc_id,
                "instrument_id": inst_id,
                "channel": channel,
                "ticker": tk,
                "quantity": qty,
                "status": st,
                "cost_price": cost_p,
                "cost_amount": cost_amount,
                "current_price": curr_p,
                "market_value": mv,
                "pnl_rate": calc_pnl_rate,
                "total_pnl": pnl,
                "buy_count": buy_count,
                "sell_count": sell_count,
                # Closed position fields
                "first_buy_date": first_buy_date,
                "last_close_date": last_close_date,
                "closed_quantity": closed_quantity,
                "buy_quantity": buy_quantity,
                "avg_buy_price": avg_buy_price,
                "avg_sell_price": avg_sell_price,
                "close_price": close_price,
                "orig_close_price": orig_close_price,
                "is_split_adjusted": is_split_adjusted,
                "split_factor": split_factor,
                "split_notes": split_notes,
                "post_close_change": post_close_change,
                "total_buy_amount": total_buy_amount,
                "total_sell_amount": total_sell_amount,
                "realized_pnl": realized_pnl,
                "realized_pnl_rate": realized_pnl_rate,
            })

        # Calculate weight relative to the filtered scope's total market value
        total_filtered_mv = sum((it["market_value"] for it in filtered_items if it["market_value"] and it["market_value"] > Decimal(0)), Decimal(0))

        rows = []
        for it in filtered_items:
            mv_val = it["market_value"] or Decimal(0)
            weight = (mv_val / total_filtered_mv) if total_filtered_mv > Decimal(0) else Decimal(0)
            rows.append({
                "category": it.get("category"),
                "currency": it["currency"],
                "person_name": it["person_name"],
                "person_id": it["person_id"],
                "channel": it["channel"],
                "ticker": it["ticker"],
                "quantity": serialize_val(it["quantity"]),
                "cost_price": serialize_val(it["cost_price"]),
                "cost_amount": serialize_val(it["cost_amount"]),
                "current_price": serialize_val(it["current_price"]),
                "market_value": serialize_val(it["market_value"]),
                "pnl_rate": serialize_val(it["pnl_rate"]),
                "total_pnl": serialize_val(it["total_pnl"]),
                "pnl": serialize_val(it["total_pnl"]),  # Compatibility
                "buy_count": it["buy_count"],
                "sell_count": it["sell_count"],
                "weight": serialize_val(weight),
                "status": it["status"],
                "account_id": it["account_id"],
                "instrument_id": it["instrument_id"],
                # Closed position 17-column fields
                "first_buy_date": it["first_buy_date"],
                "last_close_date": it["last_close_date"],
                "closed_quantity": serialize_val(it["closed_quantity"]),
                "buy_quantity": serialize_val(it["buy_quantity"]),
                "sell_quantity": serialize_val(it["closed_quantity"]),
                "avg_buy_price": serialize_val(it["avg_buy_price"]),
                "avg_sell_price": serialize_val(it["avg_sell_price"]),
                "close_price": serialize_val(it["close_price"]),
                "orig_close_price": serialize_val(it["orig_close_price"]),
                "is_split_adjusted": bool(it["is_split_adjusted"]),
                "split_factor": serialize_val(it["split_factor"]),
                "split_notes": it["split_notes"],
                "post_close_change": serialize_val(it["post_close_change"]),
                "total_buy_amount": serialize_val(it["total_buy_amount"]),
                "total_sell_amount": serialize_val(it["total_sell_amount"]),
                "realized_pnl": serialize_val(it["realized_pnl"]),
                "realized_pnl_rate": serialize_val(it["realized_pnl_rate"]),
            })

        # Sort according to status and selected dimension
        if status == "已清仓":
            rows.sort(key=lambda row: row["last_close_date"] or "", reverse=True)
        elif dimension == "person":
            rows.sort(key=lambda x: (x["person_name"], x["status"] != "持有中", -float(x["market_value"] or 0)))
        elif dimension == "broker":
            rows.sort(key=lambda x: (x["channel"], x["status"] != "持有中", -float(x["market_value"] or 0)))
        elif dimension == "stock":
            rows.sort(key=lambda x: (x["ticker"], x["status"] != "持有中", -float(x["market_value"] or 0)))

        elapsed_ms = (time.monotonic() - start_t) * 1000
        logger.info(
            f"[持仓明细] 计算完成，耗时 {elapsed_ms:.1f}ms，返回 {len(rows)} 条标的记录 (维度: {dimension}, 人员: {person_id}, 券商: {broker}, 状态: {status})"
        )

        return rows

    @staticmethod
    def get_stock_drawer_data(
        source_path: str,
        analytics,
        ticker: str,
        person_id: int | tuple[int, ...] | None = None,
        broker: str | None = None,
        as_of: date | None = None,
        *, account_id: int | None = None, instrument_id: int | None = None,
    ) -> dict[str, Any]:
        """Fetch all data required by the 4-tab stock drawer."""
        start_t = time.monotonic()
        ticker = ticker.strip().upper()
        as_of = as_of or (analytics.scope.as_of if analytics and hasattr(analytics, "scope") else date.today())

        scope = analytics.scope if analytics else QueryScope(as_of=as_of, include_disabled=True)
        person_id_tuple = (
            (person_id,) if isinstance(person_id, int)
            else tuple(person_id) if isinstance(person_id, (tuple, list))
            else None
        )

        # 1. Top Summary Metrics
        pa = analytics.reports.get("人员资产") if analytics else None
        pa_rows = [
            r for r in (pa.rows if pa else ())
            if r.values[2] and r.values[2].upper() == ticker
            and (person_id_tuple is None or r.metadata.get("person_id") in person_id_tuple)
            and (account_id is None or r.metadata.get("account_id") == account_id)
            and (instrument_id is None or r.metadata.get("instrument_id") == instrument_id)
            and _match_broker(broker, r.values[1], r.metadata.get("broker_code"))
        ]

        active_rows = [r for r in pa_rows if r.values[4] == "持有中"]
        current_quantity = sum((r.values[3] for r in active_rows if isinstance(r.values[3], Decimal)), Decimal(0))
        market_value = sum((r.values[7] for r in active_rows if isinstance(r.values[7], Decimal)), Decimal(0))
        floating_pnl = sum((r.values[8] for r in active_rows if isinstance(r.values[8], Decimal)), Decimal(0))
        total_pnl = sum((r.values[8] for r in pa_rows if isinstance(r.values[8], Decimal)), Decimal(0))

        # Current Price & Cost Price
        live_quotes_map = HoldingsManagementService.get_latest_quotes_map()
        live_p = live_quotes_map.get(ticker)
        current_price = live_p
        if current_price is None:
            quote_rows = pa_rows if account_id is not None or instrument_id is not None else active_rows
            for r in quote_rows:
                if (r.values[4] == "持有中" or r.metadata.get("valuation_date")) and isinstance(r.values[6], Decimal) and r.values[6] > 0:
                    current_price = r.values[6]
                    break

        cost_price = None
        open_net = Decimal(0)
        if current_quantity > 0:
            open_net = sum((r.values[12] for r in active_rows if isinstance(r.values[12], Decimal)), Decimal(0))
            cost_price = open_net / current_quantity if open_net > 0 else (market_value - floating_pnl) / current_quantity

        if live_p is not None and current_quantity > 0:
            market_value = current_quantity * live_p
            if open_net > 0:
                floating_pnl = market_value - open_net
            elif cost_price is not None:
                floating_pnl = market_value - (current_quantity * cost_price)

        net_invested = sum((r.values[12] for r in pa_rows if isinstance(r.values[12], Decimal)), Decimal(0))
        base_invested = net_invested if net_invested > 0 else (market_value - total_pnl)
        floating_pnl_rate = ratio(floating_pnl, open_net) if (current_quantity > 0 and open_net > 0) else None
        total_pnl_rate = ratio(total_pnl, base_invested) if base_invested > 0 else None

        # 分券商渠道状态拆解（用于跨渠道合并抽屉展示）
        channel_groups: dict[str, dict[str, Any]] = {}
        for r in pa_rows:
            ch_name = channel_label(str(r.values[1] or "").split(" · #")[0].strip()) or "未知渠道"
            st = r.values[4] or "持有中"
            cg = channel_groups.setdefault(
                ch_name,
                {
                    "channel": ch_name,
                    "has_open": False,
                    "has_closed": False,
                    "quantity": Decimal(0),
                    "floating_pnl": Decimal(0),
                    "realized_pnl": Decimal(0),
                },
            )
            r_qty = r.values[3] if isinstance(r.values[3], Decimal) else Decimal(0)
            r_mv = r.values[7] if isinstance(r.values[7], Decimal) else Decimal(0)
            r_pnl = r.values[8] if isinstance(r.values[8], Decimal) else Decimal(0)
            r_net = r.values[12] if len(r.values) > 12 and isinstance(r.values[12], Decimal) else None
            r_cost_p = r.values[5] if isinstance(r.values[5], Decimal) else None
            if st == "持有中":
                cg["has_open"] = True
                cg["quantity"] += r_qty
                if live_p is not None and r_qty > ZERO:
                    adj_mv = r_qty * live_p
                    if r_net is not None:
                        r_pnl = adj_mv - r_net
                    elif r_cost_p is not None:
                        r_pnl = adj_mv - (r_qty * r_cost_p)
                cg["floating_pnl"] += r_pnl
            else:
                cg["has_closed"] = True
                cg["realized_pnl"] += r_pnl

        channel_breakdown = []
        for cg in sorted(
            channel_groups.values(),
            key=lambda x: (0 if x["has_open"] else 1, x["channel"]),
        ):
            if cg["has_open"] and cg["has_closed"]:
                st_lbl = "持有中/含清仓"
            elif cg["has_open"]:
                st_lbl = "持有中"
            else:
                st_lbl = "已清仓"
            sub_pnl = cg["floating_pnl"] + cg["realized_pnl"]
            channel_breakdown.append({
                "channel": cg["channel"],
                "status": st_lbl,
                "quantity": serialize_val(cg["quantity"]),
                "floating_pnl": serialize_val(cg["floating_pnl"]),
                "realized_pnl": serialize_val(cg["realized_pnl"]),
                "subtotal_pnl": serialize_val(sub_pnl),
            })

        # 实时行情若已更新 floating_pnl，同步修正 total_pnl 保持浮盈 + 已实现 = 累计总盈亏一致
        closed_pnl_sum = sum((r.values[8] for r in pa_rows if r.values[4] != "持有中" and isinstance(r.values[8], Decimal)), Decimal(0))
        if live_p is not None and current_quantity > 0:
            total_pnl = floating_pnl + closed_pnl_sum
            total_pnl_rate = ratio(total_pnl, base_invested) if base_invested > 0 else None

        summary = {
            "ticker": ticker,
            "company_name": f"{ticker} Corporation",
            "tags": ["美股", "标的"],
            "current_quantity": serialize_val(current_quantity),
            "cost_price": serialize_val(cost_price),
            "current_price": serialize_val(current_price),
            "market_value": serialize_val(market_value),
            "floating_pnl": serialize_val(floating_pnl),
            "floating_pnl_rate": serialize_val(floating_pnl_rate),
            "realized_pnl": serialize_val(closed_pnl_sum),
            "cumulative_pnl": serialize_val(total_pnl),
            "cumulative_pnl_rate": serialize_val(total_pnl_rate),
        }

        # 2. Tab 1: 交易记录 (11 Columns)
        ts = TradesService(source_path)
        scoped_drawer = account_id is not None or instrument_id is not None or scope.account_ids is not None or scope.instrument_ids is not None
        person_ids = scope.person_ids
        if person_id_tuple is not None:
            if person_ids is None:
                person_ids = person_id_tuple
            else:
                inter = tuple(pid for pid in person_id_tuple if pid in person_ids)
                person_ids = inter if inter else (-99999,)
        if scoped_drawer:
            def narrow(ids, selected):
                if selected is None:
                    return ids
                return (selected,) if ids is None or selected in ids else (-99999,)

            trade_scope = replace(
                scope, as_of=as_of, start_date=None, search=ticker,
                account_ids=narrow(scope.account_ids, account_id),
                instrument_ids=narrow(scope.instrument_ids, instrument_id),
                person_ids=person_ids,
            )
        else:
            # Keep existing broad drill-down while respecting an authorized person's scope.
            trade_scope = QueryScope(
                as_of=as_of, person_ids=person_ids,
                include_disabled=True, search=ticker,
            )
        trade_page = ts.get_trades(trade_scope, size=1000 if scoped_drawer else 200)
        matched_trades = list(trade_page.rows)
        if scoped_drawer:
            for page in range(1, (trade_page.total + 999) // 1000):
                matched_trades.extend(ts.get_trades(trade_scope, size=1000, page=page).rows)
        matched_trades = [
            row for row in matched_trades if (row.values[3] or "").upper() == ticker
            and _match_broker(broker, row.metadata.get("display_name"), row.values[1])
        ]

        trade_records = []
        for r in matched_trades:
            # 1. 交易时间
            trade_time = str(r.values[0])
            # 2. 归属人员
            p_name = r.metadata.get("person_name") or "个人"
            # 3. 券商渠道
            channel = channel_label(r.values[1] or "")
            # 4. 交易方向
            side = r.values[4] or "买入"
            # 5. 成交数量
            qty = r.values[5]
            # 6. 当前价格
            c_price = r.metadata.get("current_price") or current_price
            # 7. 成交价格
            exec_price = r.values[6]
            # 8. 成交金额 (quantity * price, fee excluded)
            amount = (qty * exec_price) if (qty is not None and exec_price is not None) else r.values[7]
            # 9. 手续费
            fee_e8 = r.metadata.get("fees_e8")
            if fee_e8 is not None:
                fee = Decimal(fee_e8) / Decimal(100_000_000)
            else:
                fee = r.values[8] if len(r.values) > 8 and isinstance(r.values[8], Decimal) else Decimal(0)
            # 10. 成交后持仓
            post_q = r.metadata.get("post_quantity")
            # 11. 成本变化
            cost_diff = r.metadata.get("cost_diff")
            if post_q is not None and post_q == 0:
                cost_change_text = "清仓"
            elif cost_diff is not None:
                if cost_diff < 0:
                    cost_change_text = f"降低 ${abs(cost_diff):.2f}/股"
                elif cost_diff > 0:
                    cost_change_text = f"提高 ${cost_diff:.2f}/股"
                else:
                    cost_change_text = "持平"
            else:
                cost_change_text = "建仓" if (post_q and post_q > 0) else "—"

            trade_records.append({
                "trade_time": trade_time,
                "person_name": p_name,
                "channel": channel,
                "side": side,
                "quantity": serialize_val(qty),
                "current_price": serialize_val(c_price),
                "price": serialize_val(exec_price),
                "amount": serialize_val(amount),
                "fee": serialize_val(fee),
                "post_quantity": serialize_val(post_q),
                "cost_change": cost_change_text,
                "raw_cost_diff": serialize_val(cost_diff),
            })

        # Default sort descending by trade time
        trade_records.sort(key=lambda x: str(x["trade_time"]), reverse=True)

        # 3. 聚合「每日持仓收益」用于持仓分析 (Tab 2) 与收益分析 (Tab 3) 及未结当月表现补充
        actions_map, accounts_map = HoldingsManagementService.get_corporate_actions_map(db_path=source_path)
        as_of_iso = as_of.isoformat()
        daily_rep = analytics.reports.get("每日持仓收益") if analytics else None
        daily_by_date: dict[str, dict[str, Any]] = {}
        if daily_rep:
            for r in daily_rep.rows:
                if len(r.values) <= 22 or not r.values[3] or r.values[3].upper() != ticker:
                    continue
                if person_id is not None and r.metadata.get("person_id") is not None and r.metadata.get("person_id") != person_id:
                    continue
                if account_id is not None and r.metadata.get("account_id") is not None and r.metadata.get("account_id") != account_id:
                    continue
                if instrument_id is not None and r.metadata.get("instrument_id") is not None and r.metadata.get("instrument_id") != instrument_id:
                    continue
                if broker and not _match_broker(broker, r.values[1], r.metadata.get("broker_code") or r.values[1]):
                    continue
                dt = str(r.values[0])[:10]
                r_inst_id = r.metadata.get("instrument_id") or instrument_id
                r_acc_id = r.metadata.get("account_id") or account_id
                split_factor, is_split_adjusted, _ = _compute_split_adjustment(
                    r_inst_id, r_acc_id, dt, as_of_iso, actions_map, accounts_map
                )
                raw_qty = r.values[8] if isinstance(r.values[8], Decimal) else Decimal(0)
                adj_qty = (raw_qty * split_factor) if is_split_adjusted else raw_qty
                raw_cost = r.values[9] if isinstance(r.values[9], Decimal) else None
                adj_cost = (raw_cost / split_factor) if (is_split_adjusted and raw_cost is not None) else raw_cost

                rec = daily_by_date.setdefault(dt, {
                    "qty": Decimal(0),
                    "mv": Decimal(0),
                    "mv_valid": True,
                    "net": Decimal(0),
                    "rem_cost": Decimal(0),
                    "has_rem_cost": True,
                    "pnl": Decimal(0),
                    "pnl_valid": True,
                    "init_mv": Decimal(0),
                    "buy": Decimal(0),
                    "cost_list": [],
                })
                rec["qty"] += adj_qty
                mv_cell = r.values[11] if isinstance(r.values[11], Decimal) else None
                if mv_cell is not None:
                    rec["mv"] += mv_cell
                elif raw_qty > 0:
                    rec["mv_valid"] = False
                rec["net"] += (r.values[22] if isinstance(r.values[22], Decimal) else Decimal(0))
                if raw_qty > 0:
                    if raw_cost is not None:
                        rec["rem_cost"] += raw_qty * raw_cost
                    else:
                        rec["has_rem_cost"] = False
                pnl_cell = r.values[19] if isinstance(r.values[19], Decimal) else None
                if pnl_cell is not None:
                    rec["pnl"] += pnl_cell
                else:
                    rec["pnl_valid"] = False
                rec["init_mv"] += (r.values[15] if isinstance(r.values[15], Decimal) else Decimal(0))
                rec["buy"] += (r.values[16] if isinstance(r.values[16], Decimal) else Decimal(0))
                if adj_cost is not None:
                    rec["cost_list"].append(adj_cost)

        sorted_daily_dates = sorted(daily_by_date.keys())

        # Tab 2: 持仓分析 (Quantity and Cost changes over time)
        # 注意：每日持仓收益报表为券商账户维度（不含 person_id），当指定具体 person_id 时必须基于交易回放按人员隔离还原，避免同账户他人操作串入轨迹
        holding_analysis = {"dates": [], "quantities": [], "costs": []}
        person_replay_built = False
        if person_id is not None and analytics:
            replay_rep = analytics.reports.get("交易回放")
            if replay_rep and getattr(replay_rep, "rows", None):
                matched_replay = []
                for rr in replay_rep.rows:
                    rmeta = getattr(rr, "metadata", {}) or {}
                    rtk = str(rr.values[3] or "").upper() if len(rr.values) > 3 else ""
                    if rtk != ticker:
                        continue
                    if rmeta.get("person_id") != person_id:
                        continue
                    if account_id is not None and rmeta.get("account_id") is not None and rmeta.get("account_id") != account_id:
                        continue
                    if instrument_id is not None and rmeta.get("instrument_id") is not None and rmeta.get("instrument_id") != instrument_id:
                        continue
                    if broker and not _match_broker(broker, rmeta.get("display_name") or rr.values[1], rr.values[1]):
                        continue
                    matched_replay.append(rr)
                if matched_replay:
                    # 交易回放通常按时间倒序排列，反转为正序以取每日最后一笔状态
                    by_day: dict[str, tuple[Decimal, Decimal | None]] = {}
                    for rr in reversed(matched_replay):
                        rmeta = getattr(rr, "metadata", {}) or {}
                        dt = str(rmeta.get("business_date") or rr.values[0])[:10]
                        raw_q = rr.values[9] if len(rr.values) > 9 and isinstance(rr.values[9], Decimal) else Decimal(0)
                        raw_avg_cost = rr.values[11] if len(rr.values) > 11 and isinstance(rr.values[11], Decimal) else None
                        if raw_q <= 0:
                            raw_avg_cost = None
                        r_inst = rmeta.get("instrument_id") or instrument_id
                        r_acc = rmeta.get("account_id") or account_id
                        sf, is_adj, _ = _compute_split_adjustment(
                            r_inst, r_acc, dt, as_of_iso, actions_map, accounts_map
                        )
                        adj_q = (raw_q * sf) if is_adj else raw_q
                        adj_c = (raw_avg_cost / sf) if (is_adj and raw_avg_cost is not None) else raw_avg_cost
                        if adj_c is not None and adj_c < 0:
                            adj_c = Decimal(0)
                        by_day[dt] = (adj_q, adj_c)
                    for dt in sorted(by_day.keys()):
                        q_val, c_val = by_day[dt]
                        holding_analysis["dates"].append(dt)
                        holding_analysis["quantities"].append(serialize_val(q_val) if q_val is not None else 0)
                        holding_analysis["costs"].append(serialize_val(c_val) if c_val is not None else None)
                    person_replay_built = True

        if not person_replay_built:
            if sorted_daily_dates and person_id is None:
                for dt in sorted_daily_dates:
                    rec = daily_by_date[dt]
                    qty_val = rec["qty"]
                    c_per_share = None
                    if qty_val > 0:
                        c_per_share = max(Decimal(0), rec["net"] / qty_val)
                    holding_analysis["dates"].append(dt)
                    holding_analysis["quantities"].append(serialize_val(qty_val) if qty_val is not None else 0)
                    holding_analysis["costs"].append(serialize_val(c_per_share) if c_per_share is not None else None)
            else:
                # 无按人员区分的回放/持仓记录时，按该人员自己的交易日期聚合当日最终状态
                by_trade_day: dict[str, dict[str, Any]] = {}
                for t in sorted(trade_records, key=lambda x: str(x["trade_time"])):
                    dt = str(t["trade_time"])[:10]
                    by_trade_day[dt] = t
                for dt in sorted(by_trade_day.keys()):
                    t = by_trade_day[dt]
                    q = t.get("post_quantity")
                    holding_analysis["dates"].append(dt)
                    holding_analysis["quantities"].append(q if q is not None else 0)
                    holding_analysis["costs"].append(None)

        # 4. Tab 3: 收益分析 (PnL Analysis - 真实每日盈亏、累计盈亏、剩余持仓浮动盈亏与三类收益率)
        chart_dates = []
        daily_pnls = []
        cumulative_pnls = []
        floating_pnls = []
        daily_rates = []
        cumulative_rates = []
        floating_rates = []
        cum_pnl_acc = Decimal(0)
        max_base_acc = Decimal(0)
        for dt in sorted_daily_dates:
            rec = daily_by_date[dt]
            day_pnl = rec["pnl"] if rec["pnl_valid"] else None
            if day_pnl is not None:
                cum_pnl_acc += day_pnl

            # 当日收益率分母：期初市值 + 当日买入金额（遵循系统标准当日资金基数）
            daily_denom = rec["init_mv"] + rec["buy"]
            day_rate = ratio(day_pnl, daily_denom) if (day_pnl is not None and daily_denom > 0) else None

            # 累计收益率分母：历史峰值投入资金基数（避免清仓或净投入转负时分母归零失真）
            day_base = rec["net"] if rec["net"] > 0 else daily_denom
            if day_base > max_base_acc:
                max_base_acc = day_base
            cum_rate = ratio(cum_pnl_acc, max_base_acc) if (day_pnl is not None and max_base_acc > 0) else None

            # 历史持仓浮动盈亏与浮动收益率：严格以当日实际剩余持仓成本为基础；清仓未持仓时置为 None 使黄线自然断开
            if rec["qty"] <= 0:
                flt_pnl = None
                flt_rate = None
            elif rec["mv_valid"] and rec["has_rem_cost"] and rec["rem_cost"] > 0:
                flt_pnl = rec["mv"] - rec["rem_cost"]
                flt_rate = ratio(flt_pnl, rec["rem_cost"])
            else:
                flt_pnl = None
                flt_rate = None

            chart_dates.append(dt)
            daily_pnls.append(serialize_val(day_pnl))
            cumulative_pnls.append(serialize_val(cum_pnl_acc) if day_pnl is not None else None)
            floating_pnls.append(serialize_val(flt_pnl))
            daily_rates.append(serialize_val(day_rate))
            cumulative_rates.append(serialize_val(cum_rate))
            floating_rates.append(serialize_val(flt_rate))

        last_hist_date = chart_dates[-1] if chart_dates else None
        if live_p is not None and current_quantity > 0 and last_hist_date:
            valuation_note = f"历史曲线截至收盘价 ({last_hist_date})；顶部卡片含最新有效报价"
        elif last_hist_date:
            valuation_note = f"估值口径一致（截至 {last_hist_date} 收盘）"
        else:
            valuation_note = "暂无每日持仓收益历史快照"

        pnl_analysis = {
            "floating_pnl": serialize_val(floating_pnl),
            "floating_rate": serialize_val(floating_pnl_rate),
            "realized_pnl": serialize_val(total_pnl - floating_pnl),
            "cumulative_pnl": serialize_val(total_pnl),
            "cumulative_rate": serialize_val(total_pnl_rate),
            "valuation_note": valuation_note,
            "chart_dates": chart_dates,
            "daily_pnls": daily_pnls,
            "cumulative_pnls": cumulative_pnls,
            "floating_pnls": floating_pnls,
            "daily_rates": daily_rates,
            "cumulative_rates": cumulative_rates,
            "floating_rates": floating_rates,
            "markers": [],
        }
        # Collect buy / sell execution markers
        for t in trade_records:
            pnl_analysis["markers"].append({
                "date": str(t["trade_time"])[:10],
                "side": t["side"],
                "price": t["price"],
                "quantity": t["quantity"],
            })

        # 5. Tab 4: 月度表现 (Monthly Performance)
        monthly_rep = analytics.reports.get("每月持仓收益") if analytics else None
        monthly_map: dict[str, dict[str, Decimal]] = {}
        if monthly_rep:
            for r in monthly_rep.rows:
                if r.values[3] and r.values[3].upper() == ticker:
                    if person_id is not None and r.metadata.get("person_id") is not None and r.metadata.get("person_id") != person_id:
                        continue
                    if account_id is not None and r.metadata.get("account_id") is not None and r.metadata.get("account_id") != account_id:
                        continue
                    if instrument_id is not None and r.metadata.get("instrument_id") is not None and r.metadata.get("instrument_id") != instrument_id:
                        continue
                    if broker and not _match_broker(broker, r.values[1], r.metadata.get("broker_code") or r.values[1]):
                        continue
                    m = str(r.values[0])
                    m_pnl = r.values[20] if isinstance(r.values[20], Decimal) else Decimal(0)
                    m_mv = r.values[11] if isinstance(r.values[11], Decimal) else Decimal(0)
                    init_mv_m = r.values[15] if isinstance(r.values[15], Decimal) else Decimal(0)
                    buy_m = r.values[16] if isinstance(r.values[16], Decimal) else Decimal(0)
                    base_m = init_mv_m + buy_m
                    if base_m <= 0:
                        base_m = m_mv - m_pnl
                    rec = monthly_map.setdefault(m, {"mv": Decimal(0), "pnl": Decimal(0), "base": Decimal(0)})
                    rec["mv"] += m_mv
                    rec["pnl"] += m_pnl
                    rec["base"] += max(Decimal(0), base_m)

        # 若当前月（如最新交易月）在「每月持仓收益」尚未月结，从「每日持仓收益」实时补充
        if sorted_daily_dates:
            daily_months: dict[str, list[str]] = {}
            for dt in sorted_daily_dates:
                daily_months.setdefault(dt[:7], []).append(dt)
            for m, dts in daily_months.items():
                if m not in monthly_map:
                    last_dt = dts[-1]
                    first_dt = dts[0]
                    m_mv = daily_by_date[last_dt]["mv"]
                    m_pnl = sum((daily_by_date[d]["pnl"] for d in dts), Decimal(0))
                    m_base = daily_by_date[first_dt]["init_mv"] + sum((daily_by_date[d]["buy"] for d in dts), Decimal(0))
                    if m_base <= 0:
                        m_base = m_mv - m_pnl
                    monthly_map[m] = {"mv": m_mv, "pnl": m_pnl, "base": max(Decimal(0), m_base)}

        monthly_records = []
        for m, rec in sorted(monthly_map.items(), reverse=True):
            m_rate = ratio(rec["pnl"], rec["base"]) if rec["base"] > 0 else None
            monthly_records.append({
                "month": m,
                "market_value": serialize_val(rec["mv"]),
                "monthly_pnl": serialize_val(rec["pnl"]),
                "return_rate": serialize_val(m_rate),
            })

        elapsed_ms = (time.monotonic() - start_t) * 1000
        logger.info(
            f"[股票抽屉] 标的 {ticker} 抽屉数据就绪，耗时 {elapsed_ms:.1f}ms (历史交易: {len(trade_records)} 笔, 月度记录: {len(monthly_records)} 条)"
        )

        return {
            "summary": summary,
            "channel_breakdown": channel_breakdown,
            "trades": trade_records,
            "holding_analysis": holding_analysis,
            "pnl_analysis": pnl_analysis,
            "monthly_performance": monthly_records,
        }
