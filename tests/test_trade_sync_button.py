"""桌面端「交易明细」右上角「同步最新成交」按钮单元测试。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QApplication

from portfolio.ui.main_window import MainWindow


def _app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_sync_broker_trades_button_success_and_demo_guard():
    """验证按钮文案、真实库点击触发同步并重连、以及演示库安全退回。"""
    _app()
    win = MainWindow()
    try:
        assert win.trade_refresh_button.text() == "同步最新成交"

        # 1. 演示模式不应触发 sync_database_orders
        win.service = SimpleNamespace(path=Path("/tmp/demo.sqlite3"))
        win.info = SimpleNamespace(is_demo=True)
        win.refresh = MagicMock()
        with patch("portfolio.sync.database_sync.sync_database_orders") as mock_sync:
            win.trade_refresh_button.click()
            mock_sync.assert_not_called()
            win.refresh.assert_called_once()

        # 2. 真实库模式：拦截 _submit 同步执行 task & ready，验证调用 sync_database_orders 后重连
        win.info = SimpleNamespace(is_demo=False)
        win.reconnect = MagicMock()

        def fake_submit(_name, task, ready):
            res = task(lambda: False)
            ready(res)

        win._submit = fake_submit
        with patch("portfolio.sync.database_sync.sync_database_orders") as mock_sync:
            def _fake_sync(*_args, **_kwargs):
                print("[DONE] 交易流水 → 数据库同步完成，人员成交份额新增、修订或归档 2 笔；独立人工划转已保留。")
            mock_sync.side_effect = _fake_sync

            win.trade_refresh_button.click()

            mock_sync.assert_called_once_with(database=Path("/tmp/demo.sqlite3"), refresh_sources=True)
            win.reconnect.assert_called_once()
            assert win.trade_refresh_button.isEnabled()
            assert win.trade_refresh_button.text() == "同步最新成交"
            assert not win._broker_sync_running
    finally:
        win.close()


def test_sync_broker_trades_error_restores_button():
    """验证同步异常时恢复按钮状态并在 banner 显示错误提示。"""
    _app()
    win = MainWindow()
    try:
        win.service = SimpleNamespace(path=Path("/tmp/real.sqlite3"))
        win.info = SimpleNamespace(is_demo=False)

        def fake_submit(name, task, _ready):
            try:
                task(lambda: False)
            except Exception as exc:
                win._job_error(name, str(exc))

        win._submit = fake_submit
        with patch("portfolio.sync.database_sync.sync_database_orders", side_effect=RuntimeError("长桥接口超时")):
            win.trade_refresh_button.click()

        assert win.trade_refresh_button.isEnabled()
        assert win.trade_refresh_button.text() == "同步最新成交"
        assert not win._broker_sync_running
        assert "同步券商成交失败" in win.banner.text()
    finally:
        win.close()
