"""Web「资产总览」后端聚合服务与接口回归测试（对齐桌面端 DashboardPage）。"""
from datetime import date

from portfolio.domain.models import Ledger, QueryScope
from portfolio.services.analytics_service import AnalyticsService
from portfolio.services.overview_payload import build_overview_payload


def test_build_overview_payload_matches_native_18_cards_calendar_and_summaries(demo_path):
    """验证 build_overview_payload 返回完整 18 张 KPI 卡、交易日历、年度季度矩阵、底部 4 表与兼容旧字段。"""
    svc = AnalyticsService(demo_path)
    scope = QueryScope(as_of=date(2026, 4, 15), ledger=Ledger.PERSON, person_ids=(1,), reporting_currency="USD")
    payload = build_overview_payload(svc, scope, live_enabled=False)

    assert payload["status"] == "ok"
    assert payload["currency"] == "USD"

    # 1. 严格 18 张 KPI 卡片且名称顺序与桌面端完全一致
    cards = payload["metric_cards"]
    assert len(cards) == 18
    names = [c["name"] for c in cards]
    assert names[:6] == ["当前总资产", "当日收益率", "全时期总盈亏", "已清仓收益", "浮动盈亏", "回本缺口"]
    assert names[6:12] == ["昨日盈亏", "今日盈亏", "上月盈亏", "本月盈亏", "去年盈亏", "本年盈亏"]
    assert names[12:18] == ["本月微操收益", "本年微操收益", "本月收益率", "本年收益率", "全时期收益率", "当前持仓总成本"]
    assert cards[0]["tone"] == "neutral"
    assert cards[17]["tone"] == "neutral"

    # 2. 现金与仓位横幅：个人(1)可见，他人(2)不可见
    assert payload["cash_summary"]["visible"] is True
    assert len(payload["cash_summary"]["channels"]) == 4

    other_scope = QueryScope(as_of=date(2026, 4, 15), ledger=Ledger.PERSON, person_ids=(2,), reporting_currency="USD")
    other_payload = build_overview_payload(svc, other_scope, live_enabled=False)
    assert other_payload["cash_summary"]["visible"] is False

    # 3. 收益交易日历与年度季度矩阵结构完整
    cal = payload["calendar_data"]
    assert cal["currency"] == "USD"
    assert len(cal["months"]) > 0
    assert len(cal["years"]) > 0
    first_m = cal["months"][0]
    weeks = cal["by_month"][first_m]["weeks"]
    assert len(weeks) >= 4
    for wk in weeks:
        assert len(wk["days"]) == 5
        assert "week_total" in wk

    first_y = cal["years"][0]
    yr_data = cal["by_year"][first_y]
    assert len(yr_data["months"]) == 12
    assert len(yr_data["quarters"]) == 4
    assert "annual_total" in yr_data

    # 4. 底部 4 张汇总报表（渠道汇总 / 分类汇总 / 季度矩阵 / 月度趋势）
    rep_names = [r["name"] for r in payload["summary_reports"]]
    assert rep_names == ["渠道汇总", "分类汇总", "季度矩阵", "月度趋势"]
    for rep in payload["summary_reports"]:
        assert len(rep["columns"]) > 0

    # 5. 向下兼容旧字段
    assert "metrics" in payload and "当前总资产" in payload["metrics"]
    assert "kpis" in payload and "overview" in payload
    assert "category_distribution" in payload
    assert "channel_distribution" in payload
    for ch in payload["channel_distribution"]:
        assert "name" in ch and "value" in ch and "channel" in ch


def test_build_overview_payload_cny_disables_live_quote_overlay(demo_path):
    """验证 CNY 币种遵循桌面端约束：不混入 USD 实时行情，明确提示状态。"""
    svc = AnalyticsService(demo_path)
    scope = QueryScope(as_of=date(2026, 4, 15), ledger=Ledger.PERSON, person_ids=(1,), reporting_currency="CNY")
    payload = build_overview_payload(svc, scope, live_enabled=True, today_service=object())
    assert payload["currency"] == "CNY"
    assert payload["live_status"]["active"] is False
    assert "USD" in payload["live_status"]["status_text"]
