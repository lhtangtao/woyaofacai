"""国内资产（支付宝 / 天天基金 / 同花顺）资产走势图只读计算服务。"""
from __future__ import annotations

from bisect import bisect_right
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Any

from portfolio.domain.analytics import ZERO
from portfolio.domestic.holdings_history import (
    HistoricalValues,
    _build_cum_net_cash_series,
    daily_values,
)
from portfolio.domestic.holdings_query import holdings
from portfolio.domestic.storage import CALC_FILE, RAW_FILE, connect
from portfolio.paths import DOMESTIC_ASSETS_DIR
from portfolio.services.charts_service import Chart, Series

DEFAULT_TREND_START = date(2022, 1, 1)


def _sqlite_tables(conn) -> set[str]:
    """获取 SQLite 连接中的全部表名。"""
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _is_stock_row(row: dict[str, Any]) -> bool:
    """判断持仓行是否归属国内股票/ETF（同花顺 A 股或股票类分类）。"""
    ft = str(row.get("fund_type") or "").strip()
    return (
        ft.startswith("股票-")
        or ft == "股票"
        or row.get("account_id") == "THS_STOCK"
        or row.get("platform") == "同花顺"
    )


def _matches_trend_filter(
    row: dict[str, Any],
    *,
    platform: str | None = None,
    asset_type: str | None = None,
    keyword: str = "",
    include_money_funds: bool = False,
    money_funds: set[str] | None = None,
) -> bool:
    """按渠道、分类、关键词与货币基金开关筛选国内持仓行。"""
    mf_set = money_funds or set()
    if not include_money_funds and row.get("fund_code") in mf_set:
        return False

    if platform and platform != "全部渠道":
        if (row.get("platform") or "—") != platform:
            return False

    if asset_type and asset_type != "全部类型":
        ft = str(row.get("fund_type") or "待分类")
        if asset_type == "股票":
            if not _is_stock_row(row):
                return False
        elif asset_type == "基金":
            if _is_stock_row(row):
                return False
        elif ft != asset_type:
            return False

    kw = (keyword or "").strip().casefold()
    if kw:
        code = str(row.get("fund_code") or "").casefold()
        name = str(row.get("fund_name") or "").casefold()
        if kw not in code and kw not in name:
            return False

    return True


@dataclass
class DomesticTrendDataset:
    """国内资产走势图只读缓存数据集（避免筛选切换时重复查询 SQLite）。"""

    rows: list[dict[str, Any]]
    daily_values: HistoricalValues
    net_cash_series: dict[tuple[str, str], tuple[list[str], list[Decimal]]]
    money_funds: set[str]
    days: list[date]
    as_of: str
    platforms: list[str]
    fund_types: list[str]
    min_month: str
    max_month: str


@dataclass
class DomesticTrendResult:
    """国内资产走势图输出数据包（含 Chart 对象、KPI 汇总与筛选元数据）。"""

    chart: Chart
    latest_mv: Decimal | None
    latest_net_buy: Decimal | None
    latest_diff: Decimal | None
    latest_diff_rate: Decimal | None
    mv_spark: list[Decimal]
    net_spark: list[Decimal]
    diff_spark: list[Decimal]
    matched_count: int
    available_months: list[str]
    platforms: list[str]
    fund_types: list[str]
    as_of: str
    dataset: DomesticTrendDataset


def load_domestic_trend_dataset(
    *,
    root=DOMESTIC_ASSETS_DIR,
    valuation_date: date | None = None,
    start_date: date = DEFAULT_TREND_START,
) -> DomesticTrendDataset:
    """只读加载国内资产持仓、逐日估值及含期初基准的累计净投入现金序列。"""
    h_data = holdings(root=root, valuation_date=valuation_date)
    # 排除历史汇总基线条目（如 ALIPAY_PRE_2022_CLOSED，无份额与市值，不参与逐月柱状）
    rows = [
        r
        for r in h_data.get("rows", [])
        if not r.get("is_historical_baseline")
    ]
    dv = daily_values(rows, root=root, carry_forward_shares=True)
    cutoff = max(
        (str(r.get("as_of") or "") for r in rows if r.get("as_of")),
        default=(valuation_date or date.today()).isoformat(),
    )

    with ExitStack() as stack:
        raw = stack.enter_context(connect(root / RAW_FILE, readonly=True))
        calc_path = root / CALC_FILE
        calc = (
            stack.enter_context(connect(calc_path, readonly=True))
            if calc_path.exists()
            else None
        )
        raw_tables = _sqlite_tables(raw)
        calc_tables = _sqlite_tables(calc) if calc is not None else set()
        net_cash_series = _build_cum_net_cash_series(
            raw, calc, raw_tables, calc_tables, rows, cutoff
        )

    days = sorted(d for d in dv.keys() if d >= start_date)
    as_of = days[-1].isoformat() if days else ""
    months = sorted({d.isoformat()[:7] for d in days})
    platforms = sorted({str(r.get("platform") or "—") for r in rows if r.get("platform")})
    fund_types = sorted({str(r.get("fund_type") or "待分类") for r in rows if r.get("fund_type")})

    return DomesticTrendDataset(
        rows=rows,
        daily_values=dv,
        net_cash_series=net_cash_series,
        money_funds=set(dv.money_funds),
        days=days,
        as_of=as_of,
        platforms=platforms,
        fund_types=fund_types,
        min_month=months[0] if months else "",
        max_month=months[-1] if months else "",
    )


def _sum_net_as_of(
    dataset: DomesticTrendDataset,
    keys: list[tuple[str, str]],
    day_str: str,
) -> Decimal:
    """累加指定标的集合截至 day_str（含当日）的累计净投入现金。"""
    total = ZERO
    for k in keys:
        cash_days, cash_vals = dataset.net_cash_series.get(k, ([], []))
        idx = bisect_right(cash_days, day_str) - 1
        if idx >= 0:
            total += cash_vals[idx]
    return total


def _sum_day_metrics(
    dataset: DomesticTrendDataset,
    keys: list[tuple[str, str]],
    day: date,
) -> tuple[Decimal, Decimal]:
    """返回给定日期的组合总市值与累计净投入（全历史含已清仓留存）。"""
    day_mvs = dataset.daily_values.get(day, {})
    mv_sum = ZERO
    for k in keys:
        mv = day_mvs.get(k)
        if mv is not None:
            mv_sum += mv
    net_sum = _sum_net_as_of(dataset, keys, day.isoformat())
    return mv_sum, net_sum


def _build_stacked_points(
    ordered_keys: list[str],
    mv_map: dict[str, Decimal],
    net_map: dict[str, Decimal],
) -> tuple[Series, Series, Series, Series]:
    """将市值与累计净投入拆解为堆叠柱与折线四条序列（兼容负净投入边界）。"""
    base_pts: list[tuple[str, Decimal | None]] = []
    gain_pts: list[tuple[str, Decimal | None]] = []
    loss_pts: list[tuple[str, Decimal | None]] = []
    asset_pts: list[tuple[str, Decimal | None]] = []

    for k in ordered_keys:
        mv = mv_map.get(k)
        principal = net_map.get(k)
        if mv is None or principal is None:
            base_pts.append((k, None))
            gain_pts.append((k, None))
            loss_pts.append((k, None))
            asset_pts.append((k, mv))
            continue

        if principal >= ZERO:
            base = min(principal, mv)
            gain = max(mv - principal, ZERO)
            loss = max(principal - mv, ZERO)
        else:
            # 单只高落袋标的可能出现累计净投入为负，柱子从 0 向上贴合市值，真实负净投入保留在 extra['principal']
            base = ZERO
            gain = max(mv, ZERO)
            loss = ZERO

        base_pts.append((k, base))
        gain_pts.append((k, gain))
        loss_pts.append((k, loss))
        asset_pts.append((k, mv))

    return (
        Series("累计净买入基柱", tuple(base_pts)),
        Series("市值高于净买入", tuple(gain_pts)),
        Series("市值低于净买入", tuple(loss_pts)),
        Series("资产市值", tuple(asset_pts)),
    )


def _month_prev_boundary(month_key: str) -> str:
    """返回指定月份 YYYY-MM 前一日的 ISO 日期字符串，用于扣除期初存量净投入。"""
    year_s, month_s = month_key.split("-", 1)
    first_day = date(int(year_s), int(month_s), 1)
    return (first_day - timedelta(days=1)).isoformat()


def _compose_note(
    as_of: str,
    *,
    platform: str | None,
    asset_type: str | None,
    keyword: str,
    include_money_funds: bool,
    month_key: str | None = None,
) -> str:
    parts = [
        "全历史净投入口径（含期初基准）",
        "币种 CNY",
        f"统计月份 {month_key} · 每日明细走势"
        if month_key
        else f"统计截至 {as_of or '—'}",
        f"渠道：{platform or '全部渠道'}",
        f"分类：{asset_type or '全部类型'}",
        "含货币基金" if include_money_funds else "不含货币基金",
    ]
    kw = (keyword or "").strip()
    if kw:
        parts.append(f"搜索：{kw}")
    return " · ".join(parts)


_DOMESTIC_FOOTER_DESC = (
    "说明：累计净买入基柱为全历史净投入（含2021-11期初基准）；"
    "绿色为市值高于净买入（正差额）；红色为市值低于净买入（负差额）；"
    "蓝线为资产市值。不含2022年前已清仓汇总基线。"
)


def build_domestic_trend(
    dataset: DomesticTrendDataset | None = None,
    *,
    platform: str | None = None,
    asset_type: str | None = None,
    keyword: str = "",
    start_month: str | None = None,
    end_month: str | None = None,
    include_money_funds: bool = False,
    root=DOMESTIC_ASSETS_DIR,
) -> DomesticTrendResult:
    """根据筛选条件构建国内资产月度走势图与顶部 KPI 数据。"""
    ds = dataset or load_domestic_trend_dataset(root=root)

    matched_rows = [
        r
        for r in ds.rows
        if _matches_trend_filter(
            r,
            platform=platform,
            asset_type=asset_type,
            keyword=keyword,
            include_money_funds=include_money_funds,
            money_funds=ds.money_funds,
        )
    ]
    keys = list(dict.fromkeys((r["account_id"], r["fund_code"]) for r in matched_rows))

    month_last_day: dict[str, date] = {}
    for d in ds.days:
        month_last_day[d.isoformat()[:7]] = d
    all_months = sorted(month_last_day.keys())

    selected_months = [
        m
        for m in all_months
        if (not start_month or m >= start_month)
        and (not end_month or m <= end_month)
    ]

    mv_map: dict[str, Decimal] = {}
    net_map: dict[str, Decimal] = {}
    period_inv_map: dict[str, Decimal] = {}

    with localcontext() as ctx:
        ctx.prec = 50
        for m in selected_months:
            d = month_last_day[m]
            mv_val, net_val = _sum_day_metrics(ds, keys, d)
            prev_net = _sum_net_as_of(ds, keys, _month_prev_boundary(m))
            mv_map[m] = mv_val
            net_map[m] = net_val
            period_inv_map[m] = net_val - prev_net

        series_tuple = _build_stacked_points(selected_months, mv_map, net_map)

        mv_spark = [mv_map[m] for m in selected_months]
        net_spark = [net_map[m] for m in selected_months]
        diff_spark = [mv_map[m] - net_map[m] for m in selected_months]

        if selected_months:
            last_m = selected_months[-1]
            latest_mv: Decimal | None = mv_map[last_m]
            latest_net: Decimal | None = net_map[last_m]
            latest_diff: Decimal | None = latest_mv - latest_net
            latest_rate: Decimal | None = (
                (latest_diff / latest_net) * Decimal(100)
                if latest_net != ZERO
                else None
            )
        else:
            latest_mv = latest_net = latest_diff = latest_rate = None

    note = _compose_note(
        ds.as_of,
        platform=platform,
        asset_type=asset_type,
        keyword=keyword,
        include_money_funds=include_money_funds,
    )

    chart = Chart(
        18,
        "国内资产走势图",
        "capital_assets",
        series_tuple,
        note,
        extra={
            "currency_symbol": "¥",
            "reporting_currency": "CNY",
            "asset_label": "资产市值",
            "title_text": "累计净买入与资产市值变化",
            "footer_desc": _DOMESTIC_FOOTER_DESC,
            "principal": dict(net_map),
            "monthly_investments": dict(period_inv_map),
            "latest_profit_day": ds.as_of,
            "is_daily_drill": False,
            "adaptive_x_labels": True,
        },
    )

    return DomesticTrendResult(
        chart=chart,
        latest_mv=latest_mv,
        latest_net_buy=latest_net,
        latest_diff=latest_diff,
        latest_diff_rate=latest_rate,
        mv_spark=mv_spark,
        net_spark=net_spark,
        diff_spark=diff_spark,
        matched_count=len(keys),
        available_months=all_months,
        platforms=ds.platforms,
        fund_types=ds.fund_types,
        as_of=ds.as_of,
        dataset=ds,
    )


def build_domestic_daily_drill_chart(
    dataset: DomesticTrendDataset,
    month_key: str,
    *,
    platform: str | None = None,
    asset_type: str | None = None,
    keyword: str = "",
    include_money_funds: bool = False,
) -> Chart | None:
    """构建指定月份 YYYY-MM 的逐日资产走势下钻图表。"""
    month_days = [d for d in dataset.days if d.isoformat().startswith(month_key)]
    if not month_days:
        return None

    matched_rows = [
        r
        for r in dataset.rows
        if _matches_trend_filter(
            r,
            platform=platform,
            asset_type=asset_type,
            keyword=keyword,
            include_money_funds=include_money_funds,
            money_funds=dataset.money_funds,
        )
    ]
    keys = list(dict.fromkeys((r["account_id"], r["fund_code"]) for r in matched_rows))

    ordered_days = [d.isoformat() for d in month_days]
    mv_map: dict[str, Decimal] = {}
    net_map: dict[str, Decimal] = {}
    day_inv_map: dict[str, Decimal] = {}

    with localcontext() as ctx:
        ctx.prec = 50
        prev_net = _sum_net_as_of(dataset, keys, _month_prev_boundary(month_key))
        for d in month_days:
            ds_str = d.isoformat()
            mv_val, net_val = _sum_day_metrics(dataset, keys, d)
            mv_map[ds_str] = mv_val
            net_map[ds_str] = net_val
            day_inv_map[ds_str] = net_val - prev_net
            prev_net = net_val

    series_tuple = _build_stacked_points(ordered_days, mv_map, net_map)
    note = _compose_note(
        dataset.as_of,
        platform=platform,
        asset_type=asset_type,
        keyword=keyword,
        include_money_funds=include_money_funds,
        month_key=month_key,
    )

    return Chart(
        18,
        f"{month_key} 每日走势明细",
        "capital_assets",
        series_tuple,
        note,
        extra={
            "currency_symbol": "¥",
            "reporting_currency": "CNY",
            "asset_label": "资产市值",
            "title_text": "累计净买入与资产市值变化",
            "footer_desc": _DOMESTIC_FOOTER_DESC,
            "principal": dict(net_map),
            "monthly_investments": dict(day_inv_map),
            "latest_profit_day": dataset.as_of,
            "is_daily_drill": True,
            "drill_month": month_key,
            "adaptive_x_labels": True,
        },
    )
