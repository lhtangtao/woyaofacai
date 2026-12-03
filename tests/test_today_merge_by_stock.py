"""桌面端「今日盈亏」页面「按股票汇总」功能单元测试。"""
from __future__ import annotations

from decimal import Decimal

from PySide6.QtWidgets import QApplication

from portfolio.domain.analytics import Report, ReportRow
from portfolio.engine.today_holdings import (
    merge_today_rows_by_ticker,
    today_summary,
    today_summary_row,
)
from portfolio.ui.report_page import ReportPage

TODAY_COLUMNS = (
    "渠道",
    "Ticker",
    "持仓数量",
    "昨收价($)",
    "最新价($)",
    "今日涨跌幅",
    "今日盈亏($)",
    "行情时段",
    "报价时间",
    "成本价($)",
    "累计盈亏($)",
    "当前市值($)",
    "回本涨幅",
    "占比",
)


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _row(
    channel: str,
    ticker: str,
    qty: str,
    prev: str,
    price: str,
    chg: str,
    pnl: str,
    cost: str | None,
    lifetime: str,
    mv: str,
    recovery: str | None,
    prop: str,
    *,
    session: str = "盘中",
    quote_time: str = "01:32:49",
) -> ReportRow:
    return ReportRow(
        (
            channel,
            ticker,
            Decimal(qty),
            Decimal(prev),
            Decimal(price),
            Decimal(chg),
            Decimal(pnl),
            session,
            quote_time,
            Decimal(cost) if cost is not None else None,
            Decimal(lifetime),
            Decimal(mv),
            Decimal(recovery) if recovery is not None else None,
            Decimal(prop),
        ),
        {
            "account_id": 1 if channel == "长桥" else 2,
            "instrument_id": 100 if ticker == "GGLL" else 200,
            "trading_day": "2026-12-03",
            "valuation_time": quote_time,
            "current_asset": Decimal(mv),
            "today_pnl": Decimal(pnl),
        },
    )


def test_merge_today_rows_by_ticker_cross_channel():
    """验证跨渠道同股合并的数量、加权成本、回本涨幅、盈亏与汇总一致性。"""
    r1 = _row(
        "长桥", "GGLL", "20", "67.41", "67.14", "-0.0040", "-5.40",
        "-140.62", "4155.27", "1342.80", None, "0.25",
    )
    r2 = _row(
        "嘉信", "GGLL", "20", "67.41", "67.14", "-0.0040", "-5.40",
        "86.20", "-381.10", "1342.80", "0.2838", "0.25",
    )
    r3 = _row(
        "长桥", "QQQM", "39.78", "274.35", "277.44", "0.0113", "122.92",
        "229.13", "1921.75", "11036.56", None, "0.50",
    )

    merged = merge_today_rows_by_ticker((r1, r2, r3))
    assert len(merged) == 2

    ggll = merged[0]
    assert ggll.values[0] == "长桥 / 嘉信"
    assert ggll.values[1] == "GGLL"
    assert ggll.values[2] == Decimal("40")
    assert ggll.values[6] == Decimal("-10.80")
    # 加权平均成本 = (20*-140.62 + 20*86.20) / 40 = -27.21 < 现价 67.14 -> 已回本 (None)
    assert ggll.values[9] == Decimal("-27.21")
    assert ggll.values[12] is None
    assert ggll.values[10] == Decimal("3774.17")
    assert ggll.values[11] == Decimal("2685.60")
    assert ggll.metadata["merged_by_stock"] is True

    # 汇总行与统计总计在合并前后完全一致
    assert today_summary((r1, r2, r3))[:2] == today_summary(merged)[:2]
    s_raw = today_summary_row((r1, r2, r3), TODAY_COLUMNS)
    s_merged = today_summary_row(merged, TODAY_COLUMNS)
    assert s_raw.values[6] == s_merged.values[6]
    assert s_raw.values[10] == s_merged.values[10]
    assert s_raw.values[11] == s_merged.values[11]


def test_merge_today_rows_recovery_and_missing_cost_guard():
    """验证合并后仍浮亏时正确计算回本涨幅，且缺失成本价不静默替换为 0。"""
    # 合并成本 (10*100 + 10*120)/20 = 110，现价 100 -> 回本涨幅 (110-100)/100 = 0.1
    a1 = _row("长桥", "CRCL", "10", "105", "100", "-0.0476", "-50", "100", "-100", "1000", None, "0.5")
    a2 = _row("嘉信", "CRCL", "10", "105", "100", "-0.0476", "-50", "120", "-200", "1000", "0.2", "0.5")
    merged = merge_today_rows_by_ticker((a1, a2))
    assert len(merged) == 1
    assert merged[0].values[9] == Decimal("110")
    assert merged[0].values[12] == Decimal("0.1")

    # 若其中一条缺失成本价，合并成本价必须保持 None
    b2 = _row("嘉信", "CRCL", "10", "105", "100", "-0.0476", "-50", None, "-200", "1000", None, "0.5")
    merged_missing = merge_today_rows_by_ticker((a1, b2))
    assert merged_missing[0].values[9] is None
    assert merged_missing[0].values[12] is None


def test_report_page_today_merge_button_ui():
    """无头 Qt 测试：今日盈亏页按钮显隐、开启合并/关闭恢复及渠道汇总图保留。"""
    _app()
    page = ReportPage(("当前持仓", "今日盈亏"), broker_people=False, show_selector=False)

    r1 = _row("长桥", "GGLL", "20", "67.41", "67.14", "-0.0040", "-5.40", "-140.62", "4155.27", "1342.80", None, "0.10")
    r2 = _row("嘉信", "GGLL", "20", "67.41", "67.14", "-0.0040", "-5.40", "86.20", "-381.10", "1342.80", "0.2838", "0.10")
    r3 = _row("长桥", "QQQM", "39.78", "274.35", "277.44", "0.0113", "122.92", "229.13", "1921.75", "11036.56", None, "0.80")

    today_rep = Report("今日盈亏", TODAY_COLUMNS, (r1, r2, r3), "测试今日盈亏")
    other_rep = Report("当前持仓", ("渠道", "Ticker"), (ReportRow(("长桥", "QQQM"), {}),), "测试持仓")
    page.set_reports({"今日盈亏": today_rep, "当前持仓": other_rep})

    page.select_report("当前持仓")
    assert page.today_merge_stock_btn.isHidden()

    page.select_report("今日盈亏")
    assert not page.today_merge_stock_btn.isHidden()
    assert not page.today_merge_stock_btn.isChecked()
    # 默认：1 条汇总行 + 3 条明细 = 4 行
    assert page.table.finance_model.rowCount() == 4
    assert "共 3 条" in page.status.text()

    # 点击开启「按股票汇总」
    page.today_merge_stock_btn.click()
    assert page.today_merge_stock_btn.isChecked()
    assert page.today_merge_stock_btn.text() == "✓ 按股票汇总"
    # 合并后：1 条汇总行 + 2 只股票 = 3 行
    assert page.table.finance_model.rowCount() == 3
    assert "共 2 只 · 按股票汇总" in page.status.text()
    # 顶部汇总行总今日盈亏保持不变 (-5.40 - 5.40 + 122.92 = 112.12)
    assert page.table.finance_model.rows[0].values[6] == Decimal("112.12")
    # 顶部渠道柱状图 overview_rows 仍保留原本分渠道记录
    assert len(page.overview_rows) == 3

    # 再次点击恢复按渠道拆分
    page.today_merge_stock_btn.click()
    assert not page.today_merge_stock_btn.isChecked()
    assert page.table.finance_model.rowCount() == 4
    assert "共 3 条" in page.status.text()
