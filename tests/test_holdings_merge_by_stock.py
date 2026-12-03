"""美股「持仓管理」：持仓中与已清仓明细「按股票合并」功能单元测试。"""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from portfolio.services.holdings_management_service import merge_closed_holdings_by_ticker
from portfolio.services.open_holdings_analytics_service import merge_open_holdings_by_ticker
from portfolio.ui.holdings_page import HoldingsPage


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_merge_open_holdings_by_ticker_cross_channel():
    """验证持仓中跨渠道同股合并的数量、成本、市值、均价、离回本需涨及持仓占比。"""
    rows = [
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 10,
            "channel": "长桥",
            "ticker": "TQQQ",
            "industry": "大盘",
            "quantity": 270.0,
            "cost_price": 41.48,
            "current_price": 54.15,
            "market_value": 14620.50,
            "cost_amount": 11200.93,
            "total_pnl": 3419.57,
            "pnl_rate": 0.3053,
            "breakeven_needed_rate": 0.0,
            "weight": 0.2924,
            "buy_count": 30,
            "sell_count": 13,
            "currency": "USD",
        },
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 11,
            "channel": "嘉信",
            "ticker": "TQQQ",
            "industry": "大盘",
            "quantity": 90.0,
            "cost_price": 67.60,
            "current_price": 54.15,
            "market_value": 4873.50,
            "cost_amount": 6083.66,
            "total_pnl": -1210.16,
            "pnl_rate": -0.1989,
            "breakeven_needed_rate": 0.2483,
            "weight": 0.0975,
            "buy_count": 7,
            "sell_count": 2,
            "currency": "USD",
        },
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 10,
            "channel": "长桥",
            "ticker": "MU",
            "industry": "正股",
            "quantity": 5.0,
            "cost_price": 624.46,
            "current_price": 771.20,
            "market_value": 3856.02,
            "cost_amount": 3122.31,
            "total_pnl": 733.72,
            "pnl_rate": 0.2350,
            "breakeven_needed_rate": 0.0,
            "weight": 0.0771,
            "buy_count": 5,
            "sell_count": 2,
            "currency": "USD",
        },
    ]

    scope_mv = Decimal("14620.50") + Decimal("4873.50") + Decimal("3856.02")
    merged = merge_open_holdings_by_ticker(rows, total_mv_scope=scope_mv)
    assert len(merged) == 2

    tqqq = next(r for r in merged if r["ticker"] == "TQQQ")
    assert tqqq["channel"] == "长桥 / 嘉信"
    assert tqqq["person_name"] == "个人"
    assert tqqq["person_id"] == 1
    assert tqqq["account_id"] is None
    assert tqqq["is_merged_by_stock"] is True
    assert tqqq["is_cross_channel"] is True
    assert Decimal(str(tqqq["quantity"])) == Decimal("360")
    assert Decimal(str(tqqq["market_value"])) == Decimal("19494.00")
    assert Decimal(str(tqqq["cost_amount"])) == Decimal("17284.59")
    assert Decimal(str(tqqq["total_pnl"])) == Decimal("2209.41")
    # 合并均价 17284.59 / 360 = 48.01275 < 当前价 54.15 -> 已回本 (0)
    assert tqqq["breakeven_needed_rate"] == 0.0
    assert tqqq["buy_count"] == 37
    assert tqqq["sell_count"] == 15

    mu = next(r for r in merged if r["ticker"] == "MU")
    assert mu["channel"] == "长桥"
    assert mu["is_cross_channel"] is False
    assert mu["is_merged_by_stock"] is True


def test_merge_closed_holdings_by_ticker_person_and_account():
    """验证已清仓明细在 person 与 account 两种结构下的跨渠道按股票合并。"""
    # 1. person 模式（float 序列化行）
    person_rows = [
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 10,
            "channel": "长桥",
            "ticker": "NVDA",
            "first_buy_date": "2024-02-01",
            "last_close_date": "2024-06-15",
            "buy_quantity": 100.0,
            "sell_quantity": 100.0,
            "total_buy_amount": 10000.0,
            "total_sell_amount": 13000.0,
            "realized_pnl": 3000.0,
            "realized_pnl_rate": 0.30,
            "avg_buy_price": 100.0,
            "avg_sell_price": 130.0,
            "close_price": 132.0,
            "current_price": 140.0,
            "post_close_change": (140.0 - 130.0) / 130.0,
            "buy_count": 2,
            "sell_count": 1,
        },
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 11,
            "channel": "嘉信",
            "ticker": "NVDA",
            "first_buy_date": "2024-01-10",
            "last_close_date": "2024-09-20",
            "buy_quantity": 50.0,
            "sell_quantity": 50.0,
            "total_buy_amount": 5500.0,
            "total_sell_amount": 6500.0,
            "realized_pnl": 1000.0,
            "realized_pnl_rate": 1000.0 / 5500.0,
            "avg_buy_price": 110.0,
            "avg_sell_price": 130.0,
            "close_price": 128.0,
            "current_price": 140.0,
            "post_close_change": (140.0 - 130.0) / 130.0,
            "buy_count": 1,
            "sell_count": 2,
        },
    ]
    merged_p = merge_closed_holdings_by_ticker(person_rows)
    assert len(merged_p) == 1
    nvda = merged_p[0]
    assert nvda["channel"] == "长桥 / 嘉信"
    assert nvda["first_buy_date"] == "2024-01-10"
    assert nvda["last_close_date"] == "2024-09-20"
    assert nvda["sell_quantity"] == 150.0
    assert nvda["total_buy_amount"] == 15500.0
    assert nvda["total_sell_amount"] == 19500.0
    assert nvda["realized_pnl"] == 4000.0
    assert nvda["close_price"] == 128.0  # 取最新清仓日 2024-09-20 对应清仓价
    assert nvda["buy_count"] == 3
    assert nvda["sell_count"] == 3
    assert nvda["is_merged_by_stock"] is True

    # 2. account 模式（Decimal 原生行）
    acc_rows = [
        {
            "account_id": 10,
            "channel": "长桥",
            "ticker": "AAPL",
            "category": "正股",
            "sell_quantity": Decimal("10"),
            "total_buy_amount": Decimal("1500"),
            "total_sell_amount": Decimal("1800"),
            "realized_pnl": Decimal("300"),
            "operation_count": 3,
            "avg_buy_price": Decimal("150"),
            "avg_sell_price": Decimal("180"),
            "close_price": Decimal("180"),
            "current_price": Decimal("210"),
            "first_buy_date": "2024-01-01",
            "last_close_date": "2024-03-01",
        },
        {
            "account_id": 11,
            "channel": "第一证券",
            "ticker": "AAPL",
            "category": "正股",
            "sell_quantity": Decimal("10"),
            "total_buy_amount": Decimal("1700"),
            "total_sell_amount": Decimal("1900"),
            "realized_pnl": Decimal("200"),
            "operation_count": 2,
            "avg_buy_price": Decimal("170"),
            "avg_sell_price": Decimal("190"),
            "close_price": Decimal("192"),
            "current_price": Decimal("210"),
            "first_buy_date": "2024-02-01",
            "last_close_date": "2024-05-01",
        },
    ]
    merged_a = merge_closed_holdings_by_ticker(acc_rows)
    assert len(merged_a) == 1
    aapl = merged_a[0]
    assert isinstance(aapl["realized_pnl"], Decimal)
    assert aapl["realized_pnl"] == Decimal("500")
    assert aapl["operation_count"] == 5
    assert aapl["channel"] == "长桥 / 第一证券"
    assert aapl["close_price"] == Decimal("192")


def test_holdings_page_merge_buttons_ui_toggle():
    """无头 Qt 测试：验证持仓中与已清仓的「按股票合并」按钮联动刷新与状态切换。"""
    _app()
    page = HoldingsPage()
    page.analytics = SimpleNamespace(
        scope=SimpleNamespace(account_ids=(), person_id=None, reporting_currency="USD", as_of="2026-12-03"),
        reports={},
    )

    assert not page.open_merge_stock_btn.isChecked()
    assert not page.closed_merge_stock_btn.isChecked()

    open_sample_rows = [
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 10,
            "channel": "长桥",
            "ticker": "TQQQ",
            "industry": "大盘",
            "stock_type": "ETF",
            "currency": "USD",
            "quantity": 200.0,
            "cost_price": 40.0,
            "current_price": 50.0,
            "market_value": 10000.0,
            "cost_amount": 8000.0,
            "total_pnl": 2000.0,
            "pnl_rate": 0.25,
            "breakeven_needed_rate": 0.0,
            "weight": 0.5,
            "buy_count": 4,
            "sell_count": 1,
        },
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 11,
            "channel": "嘉信",
            "ticker": "TQQQ",
            "industry": "大盘",
            "stock_type": "ETF",
            "currency": "USD",
            "quantity": 100.0,
            "cost_price": 60.0,
            "current_price": 50.0,
            "market_value": 5000.0,
            "cost_amount": 6000.0,
            "total_pnl": -1000.0,
            "pnl_rate": -1000.0 / 6000.0,
            "breakeven_needed_rate": 0.2,
            "weight": 0.25,
            "buy_count": 2,
            "sell_count": 0,
        },
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 10,
            "channel": "长桥",
            "ticker": "MU",
            "industry": "正股",
            "stock_type": "正股",
            "currency": "USD",
            "quantity": 10.0,
            "cost_price": 600.0,
            "current_price": 500.0,
            "market_value": 5000.0,
            "cost_amount": 6000.0,
            "total_pnl": -1000.0,
            "pnl_rate": -1000.0 / 6000.0,
            "breakeven_needed_rate": 0.2,
            "weight": 0.25,
            "buy_count": 1,
            "sell_count": 0,
        },
    ]
    fake_open_payload = {
        "cards": {},
        "broker_distribution": [],
        "industry_distribution": [],
        "person_summary": [],
        "mv_trend": {},
        "mv_trend_all": {},
        "ticker_top10": {},
        "table_counts": {"all": 3, "profit": 1, "loss": 2, "flat": 0},
        "table_summary": {
            "market_value": 20000.0,
            "cost_amount": 20000.0,
            "floating_pnl": 0.0,
            "return_rate": 0.0,
            "count": 3,
        },
        "available_filters": {"brokers": ["长桥", "嘉信"], "stock_types": ["ETF", "正股"], "industries": ["大盘", "正股"], "currencies": ["USD"]},
        "scoped_rows": open_sample_rows,
        "rows": open_sample_rows,
    }

    closed_sample_rows = [
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 10,
            "channel": "长桥",
            "ticker": "NVDA",
            "first_buy_date": "2024-01-01",
            "last_close_date": "2024-05-01",
            "buy_quantity": 10.0,
            "sell_quantity": 10.0,
            "total_buy_amount": 1000.0,
            "total_sell_amount": 1500.0,
            "realized_pnl": 500.0,
            "realized_pnl_rate": 0.5,
            "avg_buy_price": 100.0,
            "avg_sell_price": 150.0,
            "close_price": 150.0,
            "current_price": 160.0,
            "post_close_change": 0.0667,
            "buy_count": 1,
            "sell_count": 1,
        },
        {
            "person_id": 1,
            "person_name": "个人",
            "account_id": 11,
            "channel": "嘉信",
            "ticker": "NVDA",
            "first_buy_date": "2024-02-01",
            "last_close_date": "2024-06-01",
            "buy_quantity": 10.0,
            "sell_quantity": 10.0,
            "total_buy_amount": 1800.0,
            "total_sell_amount": 1600.0,
            "realized_pnl": -200.0,
            "realized_pnl_rate": -200.0 / 1800.0,
            "avg_buy_price": 180.0,
            "avg_sell_price": 160.0,
            "close_price": 160.0,
            "current_price": 160.0,
            "post_close_change": 0.0,
            "buy_count": 1,
            "sell_count": 1,
        },
    ]

    with (
        patch("portfolio.ui.holdings_page.HoldingsManagementService.get_holdings_detail_rows", return_value=open_sample_rows),
        patch("portfolio.ui.holdings_page.build_open_holdings_dashboard", return_value=fake_open_payload),
        patch("portfolio.ui.holdings_page.build_closed_dashboard_analytics", return_value={"cards": {}, "person_summary": []}),
    ):
        # 1. 持仓中默认（分渠道）：3 行
        page.set_view("detail", dimension="person", status="持有中")
        assert page.detail_model.rowCount() == 3
        assert page.open_table_title_lbl.text() == "持仓明细 (共 3 只)"

        # 2. 点击「按股票合并」：TQQQ 合并后总盈利 +1000，共 2 只（1 盈 1 亏）
        page.open_merge_stock_btn.click()
        assert page.open_merge_stock_btn.isChecked()
        assert page.open_merge_stock_btn.text() == "✓ 按股票合并"
        assert page.detail_model.rowCount() == 2
        assert "按股票合并" in page.open_table_title_lbl.text()
        assert page._open_pnl_btns["all"].text() == "全部 (2)"
        assert page._open_pnl_btns["profit"].text() == "盈利 (1)"
        assert page._open_pnl_btns["loss"].text() == "亏损 (1)"

        # 3. 关闭「按股票合并」恢复 3 行
        page.open_merge_stock_btn.click()
        assert page.detail_model.rowCount() == 3
        assert page.open_table_title_lbl.text() == "持仓明细 (共 3 只)"

    with (
        patch("portfolio.ui.holdings_page.HoldingsManagementService.get_holdings_detail_rows", return_value=closed_sample_rows),
        patch("portfolio.ui.holdings_page.build_closed_dashboard_analytics", return_value={"cards": {}, "person_summary": []}),
    ):
        # 4. 已清仓默认：2 条（1 盈 1 亏）
        page.set_view("detail", dimension="person", status="已清仓")
        assert page.detail_model.rowCount() == 2
        assert page.closed_table_title_lbl.text() == "已清仓明细 (共 2 条)"

        # 5. 点击「按股票合并」：NVDA 合并为 1 只（净盈利 +300）
        page.closed_merge_stock_btn.click()
        assert page.closed_merge_stock_btn.isChecked()
        assert page.detail_model.rowCount() == 1
        assert "按股票合并" in page.closed_table_title_lbl.text()
        assert page._closed_pnl_btns[""].text() == "全部 (1)"
        assert page._closed_pnl_btns["win"].text() == "盈利 (1)"
        assert page._closed_pnl_btns["loss"].text() == "亏损 (0)"
