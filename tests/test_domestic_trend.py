"""国内资产走势图（计算口径 A、筛选、下钻及 Desktop UI）单元测试。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from PySide6.QtCore import QPoint
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from portfolio.domestic.holdings_history import HistoricalValues
from portfolio.domestic.trend import (
    DomesticTrendDataset,
    build_domestic_daily_drill_chart,
    build_domestic_trend,
)
from portfolio.services.charts_service import Chart, Series
from portfolio.ui.charts_page import ChartCanvas
from portfolio.ui.domestic_trend_page import DomesticTrendPage
from portfolio.ui.interactions import DESCRIPTIONS, TITLES
from portfolio.ui.sidebar import GROUPS


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_synthetic_dataset(months_count: int = 3) -> DomesticTrendDataset:
    """构造含期初基准（口径 A）、多渠道、股基混合与货币基金的合成数据集。"""
    rows = [
        {
            "account_id": "ALIPAY_FUND",
            "platform": "支付宝",
            "fund_code": "110011",
            "fund_name": "易方达中小盘混合",
            "fund_type": "混合型-偏股",
        },
        {
            "account_id": "TIANTIAN_FUND",
            "platform": "天天基金",
            "fund_code": "000001",
            "fund_name": "华夏成长混合",
            "fund_type": "混合型-灵活",
        },
        {
            "account_id": "THS_STOCK",
            "platform": "同花顺",
            "fund_code": "513300",
            "fund_name": "纳斯达克ETF华夏",
            "fund_type": "股票-ETF",
        },
        {
            "account_id": "ALIPAY_FUND",
            "platform": "支付宝",
            "fund_code": "000198",
            "fund_name": "天弘余额宝货币",
            "fund_type": "货币型-普通货币",
        },
    ]

    dv = HistoricalValues()
    dv.money_funds = {"000198"}

    start = date(2022, 1, 1)
    days: list[date] = []
    # 每月生成 2 个交易日（月首与月末），覆盖 months_count 个月
    cur_y, cur_m = start.year, start.month
    for idx in range(months_count):
        d1 = date(cur_y, cur_m, 10)
        d2 = date(cur_y, cur_m, 25)
        for d in (d1, d2):
            days.append(d)
            mv_a = Decimal("12000") + Decimal(idx * 300) + (Decimal("200") if d == d2 else ZERO_DEC)
            mv_t = Decimal("5000") + Decimal(idx * 100)
            mv_s = Decimal("8000") - Decimal(idx * 150)
            mv_m = Decimal("3000")
            dv[d] = {
                ("ALIPAY_FUND", "110011"): mv_a,
                ("TIANTIAN_FUND", "000001"): mv_t,
                ("THS_STOCK", "513300"): mv_s,
                ("ALIPAY_FUND", "000198"): mv_m,
            }
        cur_m += 1
        if cur_m > 12:
            cur_y += 1
            cur_m = 1

    # 口径 A：支付宝 110011 在 2021-11-11 已有 10,000 期初成本基准，2022-01-25 净买入 1,000
    # 天天 000001 在 2022-01-10 净买入 5,000
    # 同花顺 513300 在 2022-01-10 净买入 9,000（模拟市值低于净买入）
    # 货币基金 000198 在 2021-11-11 期初 3,000
    net_cash_series = {
        ("ALIPAY_FUND", "110011"): (
            ["2021-11-11", "2022-01-25"],
            [Decimal("10000"), Decimal("11000")],
        ),
        ("TIANTIAN_FUND", "000001"): (
            ["2022-01-10"],
            [Decimal("5000")],
        ),
        ("THS_STOCK", "513300"): (
            ["2022-01-10"],
            [Decimal("9000")],
        ),
        ("ALIPAY_FUND", "000198"): (
            ["2021-11-11"],
            [Decimal("3000")],
        ),
    }

    months = sorted({d.isoformat()[:7] for d in days})
    return DomesticTrendDataset(
        rows=rows,
        daily_values=dv,
        net_cash_series=net_cash_series,
        money_funds={"000198"},
        days=days,
        as_of=days[-1].isoformat(),
        platforms=["同花顺", "天天基金", "支付宝"],
        fund_types=["混合型-偏股", "混合型-灵活", "股票-ETF", "货币型-普通货币"],
        min_month=months[0],
        max_month=months[-1],
    )


ZERO_DEC = Decimal("0")


def test_domestic_trend_opening_baseline_and_money_fund_filter():
    """验证口径 A 期初成本基准、2022-01 单月净买入隔离及货币基金默认剔除。"""
    ds = _make_synthetic_dataset(months_count=3)
    res = build_domestic_trend(ds)

    # 默认剔除货币基金 000198 -> 匹配 3 只标的
    assert res.matched_count == 3
    extra = res.chart.extra
    # 2022-01 累计净买入 = 11000 + 5000 + 9000 = 25000（含 2021-11-11 期初 10000）
    assert extra["principal"]["2022-01"] == Decimal("25000")
    # 2022-01 当月净买入仅计 2022-01-01~2022-01-31 增量：1000 + 5000 + 9000 = 15000（不含 2021-11-11 期初）
    assert extra["monthly_investments"]["2022-01"] == Decimal("15000")

    # 2022-01-25 市值 = 12200 + 5000 + 8000 = 25200 -> 正差额 +200
    pts = [dict(s.points) for s in res.chart.series]
    assert pts[0]["2022-01"] == Decimal("25000")  # 基柱
    assert pts[1]["2022-01"] == Decimal("200")    # 高于净买入
    assert pts[2]["2022-01"] == Decimal("0")      # 低于净买入
    assert pts[3]["2022-01"] == Decimal("25200")  # 资产市值

    # 开启包含货币基金后，累计净买入与市值均多 3000
    res_with_mf = build_domestic_trend(ds, include_money_funds=True)
    assert res_with_mf.matched_count == 4
    assert res_with_mf.chart.extra["principal"]["2022-01"] == Decimal("28000")
    assert dict(res_with_mf.chart.series[3].points)["2022-01"] == Decimal("28200")


def test_domestic_trend_filters_and_negative_principal_guard():
    """验证渠道/分类/关键词/时间区间筛选，以及负累计净投入边界保护。"""
    ds = _make_synthetic_dataset(months_count=4)

    # 按同花顺渠道（市值 8000 < 净买入 9000 -> 红色缺额 1000）
    res_ths = build_domestic_trend(ds, platform="同花顺", start_month="2022-01", end_month="2022-02")
    assert res_ths.matched_count == 1
    assert len(res_ths.chart.series[3].points) == 2
    pts = [dict(s.points) for s in res_ths.chart.series]
    assert pts[0]["2022-01"] == Decimal("8000")
    assert pts[1]["2022-01"] == Decimal("0")
    assert pts[2]["2022-01"] == Decimal("1000")
    assert pts[3]["2022-01"] == Decimal("8000")

    # 按分类“股票”与“基金”互不重叠
    res_stock = build_domestic_trend(ds, asset_type="股票")
    res_fund = build_domestic_trend(ds, asset_type="基金")
    assert res_stock.matched_count == 1
    assert res_fund.matched_count == 2

    # 按关键词搜索
    res_kw = build_domestic_trend(ds, keyword="纳斯达克")
    assert res_kw.matched_count == 1

    # 负累计净投入场景：高盈利落袋后 net = -2000, mv = 3000 -> 基柱 0, 绿柱 3000, extra['principal'] = -2000
    ds.net_cash_series[("ALIPAY_FUND", "110011")] = (["2022-01-01"], [Decimal("-2000")])
    res_neg = build_domestic_trend(ds, platform="支付宝", keyword="110011")
    pts_neg = [dict(s.points) for s in res_neg.chart.series]
    assert pts_neg[0]["2022-01"] == Decimal("0")
    assert pts_neg[1]["2022-01"] == Decimal("12200")
    assert res_neg.chart.extra["principal"]["2022-01"] == Decimal("-2000")
    assert res_neg.latest_diff == res_neg.latest_mv - Decimal("-2000")


def test_domestic_daily_drill_reconciles_monthly_investment():
    """验证单月日度下钻中，逐日净买入之和严格等于当月净买入。"""
    ds = _make_synthetic_dataset(months_count=2)
    monthly = build_domestic_trend(ds)
    drill = build_domestic_daily_drill_chart(ds, "2022-01")
    assert drill is not None
    assert drill.extra["is_daily_drill"] is True
    assert drill.extra["drill_month"] == "2022-01"
    day_inv_sum = sum(drill.extra["monthly_investments"].values(), Decimal(0))
    assert day_inv_sum == monthly.chart.extra["monthly_investments"]["2022-01"]


def test_domestic_trend_page_ui_and_60_months_paint():
    """无头 Qt 测试：60 个月渲染、KPI 卡片人民币格式、货币基金开关与下钻/返回。"""
    _app()
    ds = _make_synthetic_dataset(months_count=60)
    page = DomesticTrendPage()
    page.resize(1280, 760)
    page.set_dataset(ds)

    assert page.card_market_val.lbl_value.text().startswith("¥")
    assert page.card_net_buy.lbl_value.text().startswith("¥")
    assert page.start_month_combo.count() == 60
    assert not page.include_money_cb.isChecked()

    # 渲染 60 个月画布到 QImage，确保自适应 X 轴抽稀与绘制无异常
    img = QImage(1180, 480, QImage.Format.Format_ARGB32)
    img.fill(0xFFFFFFFF)
    painter = QPainter(img)
    page.canvas.resize(1180, 480)
    page.canvas.render(painter, QPoint())
    painter.end()

    # 模拟点击下钻到 2022-01 并返回月度总览
    page.drill_down_month("2022-01")
    assert page.canvas.chart.extra["is_daily_drill"] is True
    page.restore_monthly_chart()
    assert page.canvas.chart.extra["is_daily_drill"] is False

    # 美股 ChartCanvas 向后兼容渲染回归检查
    us_canvas = ChartCanvas(card_mode=True)
    us_canvas.resize(900, 420)
    us_canvas.chart = Chart(
        18,
        "资产走势图",
        "capital_assets",
        (
            Series("累计净买入基柱", (("2025-01", Decimal("1000")), ("2025-02", Decimal("1500")))),
            Series("市值高于净买入", (("2025-01", Decimal("200")), ("2025-02", Decimal("0")))),
            Series("市值低于净买入", (("2025-01", Decimal("0")), ("2025-02", Decimal("100")))),
            Series("股票市值", (("2025-01", Decimal("1200")), ("2025-02", Decimal("1400")))),
        ),
        "Excel兼容口径",
        extra={"reporting_currency": "USD", "latest_profit_day": "2025-02-28"},
    )
    us_img = QImage(900, 420, QImage.Format.Format_ARGB32)
    us_painter = QPainter(us_img)
    us_canvas.render(us_painter, QPoint())
    us_painter.end()


def test_sidebar_and_titles_registration():
    """校验侧边栏国内资产菜单项与 TITLES/DESCRIPTIONS 索引 34 对齐。"""
    domestic_group = next(items for name, items in GROUPS if name == "国内资产")
    assert any(page_id == 34 and label == "资产走势图" for label, page_id, *_ in domestic_group)
    assert len(TITLES) == 35
    assert len(DESCRIPTIONS) == 35
    assert TITLES[34] == "国内资产 · 资产走势图"
