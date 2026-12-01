from datetime import datetime, timezone

from portfolio.ui.intraday_pnl import IntradayPnlChart


def test_intraday_chart_shows_loading_until_data_arrives_and_pauses_when_hidden(qtbot):
    chart = IntradayPnlChart()
    qtbot.addWidget(chart)
    chart.resize(1200, 460)
    chart.day = "2026-11-19"
    chart.has_report = True
    chart.history = ()
    chart.history_state = {
        "state": "NOT_GENERATED",
        "pipeline": {
            "running": True,
            "state": "FETCHING",
            "message": "正在获取缺失的真实五分钟K线；已有本地数据保留。",
        },
    }
    chart.show()
    chart.draw()

    assert "正在加载当日五分钟走势" in chart.canvas.loading_message
    assert "正在获取缺失的真实五分钟K线" in chart.canvas.loading_message
    assert chart.canvas.loading_timer.isActive()
    assert chart.status.isHidden()

    # 隐藏时停止动画定时器，避免后台空耗
    chart.hide()
    assert not chart.canvas.loading_timer.isActive()
    chart.show()
    assert chart.canvas.loading_timer.isActive()

    # 折线点数据到达后，立即结束加载态并正常绘制折线
    chart.history = (
        (
            datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc),
            "History5",
            [{"channel": "长桥", "ticker": "NVDA", "pnl": "123.45", "person_id": 1}],
        ),
    )
    chart.draw()
    assert chart.canvas.loading_message == ""
    assert not chart.canvas.loading_timer.isActive()


def test_intraday_chart_does_not_spin_on_filtered_empty_or_terminal_states(qtbot):
    chart = IntradayPnlChart()
    qtbot.addWidget(chart)
    chart.day = "2026-11-19"
    chart.has_report = True
    chart.history = (
        (
            datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc),
            "History5",
            [{"channel": "长桥", "ticker": "NVDA", "pnl": "123.45", "person_id": 1}],
        ),
    )
    chart.show()

    # 搜索不到匹配标的时不显示加载中
    chart.draw(search="NONEXISTENT")
    assert chart.canvas.loading_message == ""
    assert chart.canvas.empty_message == "当前筛选条件下暂无当日走势数据"

    # 明确无美股持仓或缺少凭证时不显示加载中
    chart.history = ()
    chart.history_state = {
        "state": "AVAILABLE",
        "pipeline": {"running": True, "state": "NO_HOLDINGS", "message": "无持仓"},
    }
    chart.draw()
    assert chart.canvas.loading_message == ""
    assert "美股持仓" in chart.canvas.empty_message


def test_collect_day_prices_circuit_breaker_stops_after_two_network_errors(tmp_path, monkeypatch):
    """长桥连续 2 次网络 Connect/Timeout 失败后应立即熔断，不再逐个撞 10+ 只股票超时。"""
    from datetime import date
    from types import SimpleNamespace

    from portfolio.services import intraday_history as ih

    class _FakeStore:
        source = None

        def load(self, now):
            return (), {date(2026, 12, 1)}, set(), None

        def intraday_candles(self, symbol, day):
            return [], None

        def save_intraday_candles(self, symbol, day, bars, now):
            pass

    calls = []

    class _FailingCtx:
        def history_candlesticks_by_date(self, symbol, *args, **kwargs):
            calls.append(symbol)
            raise RuntimeError("OpenApiException: error sending request for url (Connect)")

    monkeypatch.setattr(ih, "create_context", lambda cred: _FailingCtx())
    snap = SimpleNamespace(
        instruments={
            i: {"market": "US", "symbol": sym}
            for i, sym in enumerate(("AAOX", "CRCL", "GGLL", "INTC", "NVDA"), 1)
        }
    )
    res = ih.collect_day_prices(
        snap,
        "2026-12-01",
        datetime(2026, 12, 1, 16, 40, tzinfo=timezone.utc),
        _FakeStore(),
        tmp_path / "cred.json",
        instrument_ids=[1, 2, 3, 4, 5],
    )
    assert res["circuit_open"] is True
    assert len(calls) == 2
    assert res["failed"] == {1, 2, 3, 4, 5}


def test_intraday_algorithm_decoupled_from_scalping():
    """五分钟走势 ALGORITHM 不包含微操 scalping.py，REPORT_ALGORITHM 包含完整引擎文件。"""
    from portfolio.services import derived_store as ds

    assert ds.ALGORITHM.startswith("money3-derived-v1:")
    assert ds.REPORT_ALGORITHM.startswith("money3-derived-v1:")
    assert ds.ALGORITHM != ds.REPORT_ALGORITHM
    assert "scalping.py" in ds._NON_INTRADAY_ENGINE_FILES
    assert "replay.py" not in ds._NON_INTRADAY_ENGINE_FILES


def test_intraday_chart_keeps_existing_curve_during_transient_empty_refresh(qtbot, monkeypatch, tmp_path):
    """同一交易日已有本地曲线时，后台刷新短暂返回空不应清空曲线变白转圈。"""
    from datetime import date

    from portfolio.domain.models import Ledger, QueryScope
    from portfolio.services import derived_queries as dq

    chart = IntradayPnlChart()
    qtbot.addWidget(chart)
    chart.resize(1200, 460)
    chart.show()

    scope = QueryScope(as_of=date(2026, 12, 1), ledger=Ledger.PERSON, person_ids=(1,))
    sample_history = (
        (
            datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc),
            "History5",
            [{"channel": "长桥", "ticker": "NVDA", "pnl": "321.00", "person_id": 1}],
        ),
    )
    # 第一次读取成功拿到有效曲线
    monkeypatch.setattr(dq, "day_history", lambda *a, **kw: (sample_history, {"state": "AVAILABLE", "pipeline": {"state": "READY", "running": True}}))
    chart.bind(object(), tmp_path / "fake.sqlite3", scope, None, None, datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc), trading_days=("2026-12-01",))
    chart.draw()
    assert len(chart.history) == 1
    assert chart.canvas.loading_message == ""

    # 第二次轮询恰逢后台写库间隙返回空且正在 FETCHING -> 保留原曲线不闪白
    monkeypatch.setattr(dq, "day_history", lambda *a, **kw: ((), {"state": "INVALID", "pipeline": {"state": "FETCHING", "running": True, "message": "正在获取缺失的真实五分钟K线；已有本地数据保留。"}}))
    chart.bind(object(), tmp_path / "fake.sqlite3", scope, None, None, datetime(2026, 12, 1, 16, 5, tzinfo=timezone.utc), trading_days=("2026-12-01",))
    chart.draw()
    assert len(chart.history) == 1
    assert chart.canvas.loading_message == ""
