"""美股月度复盘报告后端引擎、Web API 与桌面端 UI 综合测试。"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from decimal import Decimal

import pytest
from PySide6.QtCore import Qt

from portfolio.services.after_hours_report import NY_TZ
from portfolio.services.monthly_review_report import (
    MonthlyReviewReportStore,
    _build_monthly_review_prompt,
    ask_monthly_review_followup,
    build_monthly_review_snapshot,
    fetch_monthly_triggered_alerts,
    generate_monthly_review_report,
    month_date_bounds,
    resolve_default_review_month,
    should_auto_generate_monthly_report,
)


def test_monthly_date_helpers_and_auto_trigger_rules():
    # 美东 2026-12-01 盘中 -> 默认推荐已收官的 2026-11
    now_dec1 = datetime(2026, 12, 1, 11, 30, tzinfo=NY_TZ)
    assert resolve_default_review_month(now_dec1) == "2026-11"
    s, e, as_of, is_mtd = month_date_bounds("2026-11", now_ny=now_dec1)
    assert (s, e, as_of, is_mtd) == (date(2026, 11, 1), date(2026, 11, 30), date(2026, 11, 30), False)

    # 进行中的 2026-12 -> is_mtd=True
    _, _, as_of_dec, is_mtd_dec = month_date_bounds("2026-12", now_ny=now_dec1)
    assert is_mtd_dec is True
    assert as_of_dec == date(2026, 12, 1)

    # 未来月份拒绝
    with pytest.raises(ValueError):
        month_date_bounds("2027-01", now_ny=now_dec1)

    # 自动调度判定：2026-11 已过 11-30 20:10 ET -> 无存档时应自动生成，已有完整终版时不重复生成
    assert should_auto_generate_monthly_report(None, "2026-11", now_ny=now_dec1) is True
    assert should_auto_generate_monthly_report(
        {"is_month_to_date": True, "generated_at": "2026-11-28T20:00:00+08:00"},
        "2026-11",
        now_ny=now_dec1,
    ) is True
    assert should_auto_generate_monthly_report(
        {"is_month_to_date": False, "generated_at": "2026-12-01T10:00:00+08:00"},
        "2026-11",
        now_ny=now_dec1,
    ) is False


def test_fetch_monthly_triggered_alerts_filters_by_us_month(tmp_path):
    db_file = tmp_path / "monitoring.sqlite3"
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            CREATE TABLE alert_events (
                event_id TEXT PRIMARY KEY,
                rule_id TEXT, rule_name TEXT,
                analysis_symbol TEXT, monitored_symbol TEXT,
                observed_price TEXT, threshold_value TEXT,
                trigger_reason TEXT, quote_session TEXT,
                observed_at TEXT, detected_at TEXT,
                notification_status TEXT, created_at TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO alert_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("e1", "r1", "NVDA 跌破 $150", "NVDA.US", "NVDA.US", "148.5", "150", "现价 $148.50 跌破 $150.00", "盘中",
                 "2026-11-25T15:15:00+00:00", "2026-11-25T15:15:01+00:00", "DELIVERED", "2026-11-25T15:15:01+00:00"),
                ("e2", "r2", "TSLA 上穿 $400", "TSLA.US", "TSLA.US", "424.05", "400", "现价 $424.05 上穿 $400.00", "盘中",
                 "2026-12-01T16:28:00+00:00", "2026-12-01T16:28:01+00:00", "DELIVERED", "2026-12-01T16:28:01+00:00"),
            ],
        )

    nov_alerts = fetch_monthly_triggered_alerts("2026-11", monitor_db_paths=[db_file])
    assert len(nov_alerts) == 1
    assert nov_alerts[0]["symbol"] == "NVDA"
    assert nov_alerts[0]["trade_date"] == "2026-11-25"

    oct_alerts = fetch_monthly_triggered_alerts("2026-10", monitor_db_paths=[db_file])
    assert oct_alerts == []


def test_monthly_snapshot_prompt_store_and_followup(demo_path, tmp_path, monkeypatch):
    """端到端测试月度快照（TWR/回撤/周度/贡献/微操/清仓）、Prompt 条件注入监控、生成闭环与追问。"""
    from portfolio.services import monthly_review_report as mrr

    class _FakeRow:
        def __init__(self, values):
            self.values = values

    class _FakeTable:
        def __init__(self, columns, rows):
            self.columns = columns
            self.rows = rows

    class _FakeRes:
        def __init__(self):
            self.scalping_modes = {
                "SHORT_5": {
                    "pairs": [
                        {"month": "2026-11", "ticker": "TQQQ", "mode": "POS_T", "qty": Decimal("20"), "pnl": Decimal("180.00")},
                        {"month": "2026-11", "ticker": "LITX", "mode": "REV_T", "qty": Decimal("50"), "pnl": Decimal("-60.00")},
                    ]
                }
            }
            daily_cols = ["日期", "渠道", "分类", "Ticker", "日末状态"] + [f"c{i}" for i in range(5, 11)] + [
                "日末市值($)", "c12", "c13", "c14", "期初市值($)", "c16", "c17", "c18", "当日收益($)"
            ]

            def _drow(ds, sym, end_mv, prev_mv, pnl):
                return _FakeRow([ds, "LONGBRIDGE", "杠杆", sym, "持仓"] + [""] * 6 + [end_mv, "", "", "", prev_mv, "", "", "", pnl])

            self.reports = {
                "每日持仓收益": _FakeTable(daily_cols, [
                    _drow("2026-11-03", "TQQQ", "11000", "10000", "1000"),   # +10%
                    _drow("2026-11-10", "TQQQ", "9900", "11000", "-1100"),   # -10% (dd=-10%)
                    _drow("2026-11-24", "TQQQ", "10395", "9900", "495"),     # +5%
                ]),
                "每月持仓收益": _FakeTable(
                    ["月份", "渠道", "分类", "Ticker", "月末状态"] + [f"c{i}" for i in range(5, 15)] + ["期初市值($)", "本月买入金额($)", "本月卖出金额($)", "本月微操收益($)", "本月操作笔数", "本月收益($)"],
                    [
                        _FakeRow(["2026-11", "LONGBRIDGE", "杠杆", "TQQQ", "持仓"] + [""] * 10 + ["10000", "1000", "0", "180", 2, "395"]),
                        _FakeRow(["2026-11", "LONGBRIDGE", "杠杆", "LITX", "当日已清仓"] + [""] * 10 + ["2000", "600", "2400", "-60", 2, "-200"]),
                    ],
                ),
                "月度净投入明细": _FakeTable(
                    ["月份", "渠道", "分类", "Ticker", "月初持仓数量", "月末持仓数量", "本月买入金额($)", "本月卖出金额($)", "本月净投入($)", "月末累计净投入($)"],
                    [
                        _FakeRow(["2026-11", "LONGBRIDGE", "杠杆", "TQQQ", "100", "120", "1600", "2400", "-800", "9200"]),
                    ],
                ),
                "当前持仓": _FakeTable(
                    ["渠道", "分类", "Ticker", "持仓数量", "累计净投入($)", "持仓成本价($)", "持仓市值($)", "持仓盈亏金额($)"],
                    [
                        _FakeRow(["LONGBRIDGE", "杠杆", "TQQQ", "120", "9200", "76.67", "10395", "1195"]),
                    ],
                ),
                "交易回放": _FakeTable(
                    ["交易时间", "渠道", "分类", "Ticker", "方向", "成交数量", "成交均价($)", "成交金额($)", "微操标记"],
                    [
                        _FakeRow(["2026-11-10 10:00:00", "LONGBRIDGE", "杠杆", "LITX", "买入", "100", "6.00", "600", ""]),
                        _FakeRow(["2026-11-10 14:00:00", "LONGBRIDGE", "杠杆", "LITX", "卖出", "100", "5.00", "500", ""]),
                    ],
                ),
                "清仓收益": _FakeTable(
                    ["渠道", "分类", "Ticker", "历史总买入数量", "历史总卖出数量", "历史总买入金额($)", "历史总卖出金额($)", "清仓收益($)", "操作笔数", "买入均价($)", "卖出均价($)", "当前价($)", "首次买入时间", "最终清仓时间"],
                    [
                        _FakeRow(["LONGBRIDGE", "杠杆", "LITX", "100", "100", "600", "500", "-100", 2, "6.00", "5.00", "5.94", "2026-11-10 10:00:00", "2026-11-10 14:00:00"]),
                    ],
                ),
            }

    class _FakeSvc:
        def __init__(self, _db):
            pass

        def calculate(self, _scope):
            return _FakeRes()

    monkeypatch.setattr(mrr, "AnalyticsService", _FakeSvc)
    monkeypatch.setattr(
        mrr,
        "resolve_channel_cash_details",
        lambda _res: {"LONGBRIDGE": {"channel": "LONGBRIDGE", "amount": Decimal("2000"), "source": "mock"}},
    )

    def fake_bm(s, e, p=None):
        return {
            "SPY": {"symbol": "SPY", "start_close": 580.0, "end_close": 591.6, "month_change_pct": 0.02},
            "QQQ": {"symbol": "QQQ", "start_close": 500.0, "end_close": 515.0, "month_change_pct": 0.03},
        }
    now_dec1 = datetime(2026, 12, 1, 11, 30, tzinfo=NY_TZ)

    # 1. 无监控触发时 Prompt 不含监控段落
    snap_no_alert = build_monthly_review_snapshot(
        demo_path, "2026-11", "个人", 1, "个人",
        benchmarks_fetcher=fake_bm,
        earnings_fetcher=lambda h, d, n=21: [],
        alerts_fetcher=lambda m: [],
        now_ny=now_dec1,
    )
    s = snap_no_alert["summary"]
    assert s["month_pnl"] == 395.0
    # TWR = 1.1 * 0.9 * 1.05 - 1 = 0.0395
    assert round(s["month_return_pct"], 6) == 0.0395
    assert round(s["max_drawdown_pct"], 6) == -0.1
    assert round(s["alpha_vs_qqq"], 6) == 0.0095
    assert s["scalping_source"] == "short_5"
    assert s["scalping_total_pnl"] == 120.0
    assert s["day_trade_count"] == 1 and s["day_trade_total_pnl"] == -100.0
    assert s["cleared_count"] == 1 and s["cleared_total_pnl"] == -100.0
    assert "本月监控规则触发" not in _build_monthly_review_prompt(snap_no_alert, {"ran": False, "ok": True})

    # 2. 有监控触发 + 上月清单闭环 -> 完整生成、落盘与追问
    store = MonthlyReviewReportStore(tmp_path / "monthly.json")
    store.save_report({
        "id": "2026-10::ALL",
        "month": "2026-10",
        "person_key": "ALL",
        "person_name": "全部人员",
        "generated_at": "2026-11-01T09:00:00+08:00",
        "snapshot": {"summary": {}},
        "structured": {"checklist": [{"id": "m1", "ticker": "TQQQ", "level": "杠杆<50%", "text": "反弹降杠杆"}]},
        "checked_ids": ["m1"],
        "markdown": "## 一、总览",
    })

    captured_prompts = []

    def _fake_ai(prompt, prov, mdl):
        captured_prompts.append(prompt)
        return (
            "```json\n"
            + json.dumps({
                "regime": {"label": "震荡收红 · 控杠杆", "tone": "success"},
                "tldr": "本月复利收益 +3.95% 跑赢 QQQ，但杠杆偏高且做T磨损需收手。",
                "mover_reasons": {"TQQQ": "跟随纳指反弹贡献主要盈利，但波动放大。", "LITX": "日内做T止损果断但磨损净值。"},
                "risks": [{"level": "高危", "title": "杠杆占比过高", "detail": "月末全杠杆敞口需降至 50% 以下"}],
                "checklist": [{"id": "m1", "ticker": "TQQQ", "level": "$88", "text": "若反弹至 $88 → 减仓 20% 补充现金"}],
                "prev_checklist_review": {"prev_month": "2026-10", "summary": "上月降杠杆计划已勾选核查。", "items": [{"ticker": "TQQQ", "status": "已执行", "note": "已执行部分减仓"}]},
                "discipline_summary": "短线微操正盈利 +$120，但单日做T亏损 -$100。",
                "discipline_points": [{"category": "日内做T", "verdict": "冲动磨损", "tone": "error", "detail": "避免在杠杆 ETF 上频繁追涨杀跌。"}],
                "followups": ["下月如何把杠杆降到 40%？"],
            }, ensure_ascii=False)
            + "\n```\n\n## 一、本月业绩总览与大盘对比\n\n测试月报长文"
        )

    rep = generate_monthly_review_report(
        month_str="2026-11",
        person_key="ALL",
        run_sync=False,
        db_path=demo_path,
        store=store,
        benchmarks_fetcher=fake_bm,
        earnings_fetcher=lambda h, d, n=21: [],
        alerts_fetcher=lambda m: [{"event_id": "a1", "symbol": "NVDA", "trade_date": "2026-11-25", "trigger_reason": "现价跌破 $150.00", "quote_session": "盘中"}],
        ai_asker=_fake_ai,
        now_ny=now_dec1,
    )
    assert rep["id"] == "2026-11::ALL"
    assert "【本月监控规则触发记录（共 1 条）】" in captured_prompts[0]
    assert "上月 (2026-10) 核心策略清单" in captured_prompts[0]

    fu = ask_monthly_review_followup(
        rep,
        "下月怎么降杠杆？",
        store=store,
        ai_asker=lambda p, prov, mdl: "建议逢反弹分批减仓 TQQQ 20%。",
    )
    assert len(fu["followups_history"]) == 1


def test_desktop_daily_monthly_mode_switch_and_monthly_ui(demo_path, tmp_path, qtbot):
    """验证桌面端顶部「日度复盘 | 月度复盘」切换、月报渲染（监控显隐/勾选/零横向溢出）。"""
    from portfolio.services.after_hours_report import AfterHoursReportStore
    from portfolio.ui.after_hours_report_page import AfterHoursReportPage

    daily_store = AfterHoursReportStore(tmp_path / "daily.json")
    page = AfterHoursReportPage(store=daily_store, db_path=demo_path)
    qtbot.addWidget(page)
    page.resize(1280, 800)
    page.show()

    # 替换月报 store 为临时测试 store 并写入两份月报（一份有监控触发，一份无监控触发）
    m_store = MonthlyReviewReportStore(tmp_path / "monthly.json")
    m_store.save_report({
        "id": "2026-11::个人",
        "month": "2026-11",
        "as_of_date": "2026-11-30",
        "is_month_to_date": False,
        "person_key": "个人",
        "person_name": "个人",
        "generated_at": "2026-12-01T09:10:00+08:00",
        "trigger": "auto",
        "provider": "gemini",
        "model": "gemini-4-neon-high",
        "snapshot": {
            "summary": {
                "month_pnl": -1200.5,
                "month_return_pct": -0.052,
                "max_drawdown_pct": -0.095,
                "trading_days": 20,
                "win_days": 11,
                "loss_days": 9,
                "win_rate": 0.55,
                "total_assets": 50000.0,
                "end_market_value": 45000.0,
                "cash_balance": 5000.0,
                "cash_pct": 0.1,
                "end_leverage_pct": 0.45,
                "effective_leverage": 1.65,
                "trade_count": 12,
                "buy_count": 6,
                "sell_count": 6,
                "scalping_total_pnl": 300.0,
                "scalping_pair_count": 4,
                "day_trade_count": 2,
                "day_trade_wins": 1,
                "day_trade_total_pnl": -50.0,
                "cleared_count": 1,
                "cleared_total_pnl": 200.0,
            },
            "market_benchmarks": {"SPY": {"month_change_pct": 0.02}, "QQQ": {"month_change_pct": 0.03}},
            "symbol_contributions": [
                {"symbol": "TQQQ", "month_pnl": -800.0, "month_return_pct": -0.08, "end_weight_pct": 0.4, "end_market_value": 18000.0, "is_cleared": False, "is_leveraged": True, "trade_count": 4},
            ],
            "weekly_breakdown": [{"week": "2026-W45", "start_date": "2026-11-02", "end_date": "2026-11-06", "days": 5, "pnl": -500.0, "ret_pct": -0.02}],
            "triggered_alerts": [{"event_id": "a1", "symbol": "NVDA", "trade_date": "2026-11-25", "trigger_reason": "现价跌破 $150.00", "quote_session": "盘中"}],
        },
        "structured": {
            "regime": {"label": "高波动承压", "tone": "warning"},
            "tldr": "本月震荡小亏，下月严控杠杆。",
            "risks": [{"level": "高危", "title": "杠杆偏高", "detail": "建议降至 35%"}],
            "checklist": [{"id": "m1", "ticker": "TQQQ", "level": "$88", "text": "反弹减仓 20%"}],
        },
        "markdown": "## 一、本月业绩总览与大盘对比\n\n测试正文",
    })
    m_store.save_report({
        "id": "2026-10::个人",
        "month": "2026-10",
        "as_of_date": "2026-10-31",
        "is_month_to_date": False,
        "person_key": "个人",
        "person_name": "个人",
        "generated_at": "2026-11-01T09:10:00+08:00",
        "trigger": "manual",
        "provider": "gemini",
        "model": "gemini-4-neon-high",
        "snapshot": {"summary": {"month_pnl": 500.0}, "triggered_alerts": []},
        "structured": {"tldr": "稳步收红", "checklist": []},
        "markdown": "## 一、总览",
    })

    page.monthly_widget.store = m_store
    # 默认日度模式，点击切换到月度模式
    assert page.mode_stack.currentIndex() == 0
    page.monthly_mode_btn.click()
    qtbot.wait(40)
    assert page.mode_stack.currentIndex() == 1
    mw = page.monthly_widget
    assert not mw.alerts_frame.isHidden()
    assert "NVDA" in mw.alerts_lbl.text()
    assert mw.right_scroll.widgetResizable() is True
    assert mw.right_scroll.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert mw.right_container.width() <= mw.right_scroll.viewport().width() + 2
    # 验证 KPI 卡片、风险项、清单项与标的贡献卡片均正常垂直舒展不被压扁
    assert mw.kpi_card_1.height() >= 70
    assert mw.risks_box.itemAt(0).widget().height() >= 36
    assert mw.checklist_box.itemAt(0).widget().height() >= 28
    assert mw.contribs_box.itemAt(0).widget().height() >= 48

    # 切到 2026-10（无监控触发）-> 监控提醒条完全隐藏
    mw.report_list.setCurrentRow(1)
    qtbot.wait(30)
    assert mw.alerts_frame.isHidden()
