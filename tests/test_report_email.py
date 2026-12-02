"""复盘报告自动邮件推送服务与集成单元测试（全离线 Mock SMTP）。"""

from __future__ import annotations

import json
from datetime import date
from email import message_from_string
from email.header import decode_header
from pathlib import Path

import pytest

from portfolio.services.after_hours_report import (
    AfterHoursReportStore,
    generate_after_hours_report,
)
from portfolio.services.report_email import (
    dispatch_report_email_if_configured,
    get_public_email_config,
    load_report_email_config,
    markdown_to_email_html,
    render_daily_report_email,
    render_monthly_report_email,
    save_report_email_config,
    send_report_email,
    send_test_email,
    should_auto_send_email,
)


class _FakeSMTP:
    """记录 SMTP 交互过程的离线桩对象。"""

    def __init__(self, host, port, timeout=25, use_ssl=True, use_starttls=False):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.use_ssl = use_ssl
        self.use_starttls = use_starttls
        self.ehlo_count = 0
        self.starttls_called = False
        self.logged_in = None
        self.sent_calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def ehlo(self):
        self.ehlo_count += 1

    def starttls(self, context=None):
        self.starttls_called = True

    def login(self, user, password):
        self.logged_in = (user, password)

    def sendmail(self, sender, recipients, msg_str):
        self.sent_calls.append((sender, list(recipients), msg_str))


def _decode_mime_header(raw: str) -> str:
    parts = decode_header(raw or "")
    out = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(str(chunk))
    return "".join(out)


def _sample_daily_report(person_key: str = "个人", person_name: str = "个人") -> dict:
    return {
        "id": f"2026-12-01_{person_key}",
        "trade_date": "2026-12-01",
        "person_key": person_key,
        "person_name": person_name,
        "generated_at": "2026-12-02T09:15:00+08:00",
        "trigger": "auto",
        "provider": "gemini",
        "model": "gemini-4-neon-high",
        "snapshot": {
            "summary": {
                "day_pnl": "1491.19",
                "day_pnl_pct": "0.0348",
                "regular_day_pnl": "1491.19",
                "post_market_pnl": "0",
                "total_assets": "49220.55",
                "total_market_value": "44280.43",
                "cash_balance": "4940.12",
                "cash_pct": "0.1004",
                "leverage_pct": "0.1130",
                "effective_leverage": "1.11",
            },
            "benchmarks": {
                "SPY": {"change_pct": "0.0081"},
                "QQQ": {"change_pct": "0.0153"},
                "VIX": {"price": "19.6"},
            },
            "triggered_alerts": [
                {
                    "symbol": "QQQM",
                    "rule_name": "高点回撤提醒",
                    "trigger_reason": "自历史高点回撤 15.2%",
                    "triggered_time_bj": "22:40",
                }
            ],
        },
        "structured": {
            "regime": {"label": "科技领涨 · 温和修复", "tone": "good"},
            "tldr": "常规盘稳健收涨 +$1,491.19，今晚紧盯 MRVL 盘后财报与非农预期。",
            "next_session_watch": [
                {
                    "kind": "earnings",
                    "symbol": "MRVL",
                    "title": "MRVL 财报（美东盘后）",
                    "timing": "2026-12-01 美东盘后",
                    "key_metrics": ["总营收与 Non-GAAP EPS", "数据中心 AI 定制芯片增速"],
                    "action_guide": "指引超预期则逢高降杠杆，不及预期严禁盲目补仓。",
                }
            ],
            "risks": [
                {"severity": "high", "title": "现金垫偏薄", "detail": "可用现金占比 10.04%，建议维持在 15% 以上。"}
            ],
            "checklist": [
                {"id": "c1", "symbol": "MRVL", "trigger": "盘后财报", "action": "紧盯数据中心增速与下季指引"}
            ],
        },
        "markdown": "## 一、今日总结\n\n- 常规盘收益 **+$1,491.19**\n\n| 标的 | 盈亏 |\n| --- | --- |\n| QQQM | +$820.00 |\n",
    }


def _sample_monthly_report(person_key: str = "个人", person_name: str = "个人") -> dict:
    return {
        "id": f"2026-11_{person_key}",
        "month": "2026-11",
        "as_of_date": "2026-11-30",
        "person_key": person_key,
        "person_name": person_name,
        "generated_at": "2026-12-01T09:15:00+08:00",
        "trigger": "auto",
        "provider": "gemini",
        "model": "gemini-4-neon-high",
        "snapshot": {
            "summary": {
                "month_pnl": "-5200.50",
                "twr_pct": "-0.0985",
                "win_rate": "0.45",
                "max_drawdown_pct": "-0.142",
                "end_total_assets": "49220.55",
                "end_market_value": "44280.43",
                "end_cash": "4940.12",
                "end_leverage_pct": "0.113",
                "end_effective_leverage": "1.11",
            },
            "benchmarks": {"SPY": {"change_pct": "-0.0302"}, "QQQ": {"change_pct": "-0.0468"}},
        },
        "structured": {
            "regime": {"label": "回撤控仓", "tone": "danger"},
            "tldr": "11 月受半导体拖累回撤，下月核心是保留现金垫并纪律执行减仓线。",
            "risks": [{"severity": "medium", "title": "半导体集中度", "detail": "MU 财报窗口波动放大。"}],
            "checklist": [{"id": "m1", "symbol": "QQQM", "trigger": "12 月中旬", "action": "定投核心大盘仓位"}],
        },
        "markdown": "## 月度复盘正文\n\n- 本月 TWR `-9.85%`\n",
    }


def test_config_save_preserves_other_sections_and_masks_password(tmp_path: Path):
    cfg_path = tmp_path / "api_config.json"
    cfg_path.write_text(json.dumps({"longbridge": {"app_key": "keep_me"}}, ensure_ascii=False), encoding="utf-8")

    pub1 = save_report_email_config(
        {
            "enabled": True,
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 465,
            "use_ssl": True,
            "username": "sender@gmail.com",
            "password": "abcd efgh ijkl mnop",
            "to_addresses": "target@example.com, target@example.com",
            "only_personal": True,
        },
        config_path=cfg_path,
    )
    assert "password" not in pub1
    assert pub1["password_set"] is True
    assert pub1["to_addresses"] == ["target@example.com"]

    raw_loaded = load_report_email_config(config_path=cfg_path)
    # 带空格的 16 位 Gmail 应用专用密码应自动去除空格
    assert raw_loaded["password"] == "abcdefghijklmnop"

    # 再次保存时不传 password，应保留原密码且不破坏 longbridge 配置
    pub2 = save_report_email_config({"from_name": "个人复盘助手"}, config_path=cfg_path)
    assert pub2["password_set"] is True
    assert load_report_email_config(config_path=cfg_path)["password"] == "abcdefghijklmnop"
    full_doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert full_doc["longbridge"]["app_key"] == "keep_me"
    assert get_public_email_config(config_path=cfg_path)["from_name"] == "个人复盘助手"


def test_should_auto_send_email_filters(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MONEY3_DISABLE_REPORT_EMAIL", raising=False)
    base_cfg = {
        "enabled": True,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "use_ssl": True,
        "username": "sender@gmail.com",
        "password": "apppassword12345",
        "to_addresses": ["target@example.com"],
        "only_personal": True,
        "send_daily": True,
        "send_monthly": True,
        "send_on_manual": True,
        "send_on_auto": True,
    }
    personal_daily = _sample_daily_report("个人", "个人")
    all_daily = _sample_daily_report("ALL", "全部人员")

    assert should_auto_send_email(personal_daily, "daily", "auto", base_cfg)[0] is True
    assert should_auto_send_email(personal_daily, "daily", "manual", base_cfg)[0] is True
    # 仅个人开启时跳过全部人员
    ok_all, msg_all = should_auto_send_email(all_daily, "daily", "auto", base_cfg)
    assert ok_all is False
    assert "仅推送「个人」" in msg_all

    # 缺少应用专用密码时明确提示
    no_pwd = dict(base_cfg, password="")
    ok_np, msg_np = should_auto_send_email(personal_daily, "daily", "auto", no_pwd)
    assert ok_np is False
    assert "应用专用密码" in msg_np

    # 关闭手动触发时仅跳过 manual
    auto_only = dict(base_cfg, send_on_manual=False)
    assert should_auto_send_email(personal_daily, "daily", "manual", auto_only)[0] is False
    assert should_auto_send_email(personal_daily, "daily", "auto", auto_only)[0] is True


def test_render_and_send_daily_and_monthly_html_emails():
    daily_rep = _sample_daily_report()
    subj_d, plain_d, html_d = render_daily_report_email(daily_rep)
    assert "[盘后复盘] 2026-12-01 个人" in subj_d
    assert "+$1,491.19" in subj_d
    assert "MRVL 财报" in html_d
    assert "QQQM" in html_d
    assert "<table" in html_d
    assert "常规盘稳健收涨" in plain_d

    monthly_rep = _sample_monthly_report()
    subj_m, plain_m, html_m = render_monthly_report_email(monthly_rep)
    assert "[月度复盘] 2026-11 个人" in subj_m
    assert "-$5,200.50" in subj_m
    assert "下月核心策略清单" in html_m
    assert "月度复盘正文" in plain_m

    # 验证 Markdown 转 HTML 安全转义脚本标签
    safe_html = markdown_to_email_html("## 标题\n\n- <script>alert(1)</script> **安全**")
    assert "<script>" not in safe_html
    assert "&lt;script&gt;" in safe_html
    assert "<strong" in safe_html

    # Mock SSL 发送验证
    created_clients = []

    def _factory(host, port, timeout=25, use_ssl=True, use_starttls=False):
        c = _FakeSMTP(host, port, timeout=timeout, use_ssl=use_ssl, use_starttls=use_starttls)
        created_clients.append(c)
        return c

    cfg = {
        "enabled": True,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "use_ssl": True,
        "use_starttls": False,
        "username": "sender@gmail.com",
        "password": "abcd efgh ijkl mnop",
        "from_name": "我要发财 · 投资复盘",
        "to_addresses": ["target@example.com"],
    }
    res = send_report_email(daily_rep, report_kind="daily", config=cfg, smtp_factory=_factory)
    assert res["sent"] is True
    assert res["recipients"] == ["target@example.com"]
    assert len(created_clients) == 1
    client = created_clients[0]
    assert client.logged_in == ("sender@gmail.com", "abcdefghijklmnop")
    assert client.starttls_called is False
    sender, rcpts, raw_msg = client.sent_calls[0]
    assert sender == "sender@gmail.com"
    assert rcpts == ["target@example.com"]
    parsed = message_from_string(raw_msg)
    assert "[盘后复盘] 2026-12-01 个人" in _decode_mime_header(parsed["Subject"])
    assert parsed.is_multipart() is True

    # Mock STARTTLS (587) 测试邮件发送
    res_test = send_test_email(
        override_config={**cfg, "smtp_port": 587, "use_ssl": False, "use_starttls": True},
        smtp_factory=_factory,
    )
    assert res_test["sent"] is True
    assert created_clients[-1].starttls_called is True


def test_dispatch_failure_is_isolated_and_does_not_raise(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MONEY3_DISABLE_REPORT_EMAIL", raising=False)

    def _broken_factory(*args, **kwargs):
        raise OSError("network unreachable")

    cfg = {
        "enabled": True,
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "use_ssl": True,
        "username": "sender@gmail.com",
        "password": "abcdefghijklmnop",
        "to_addresses": ["target@example.com"],
        "only_personal": True,
        "send_daily": True,
        "send_on_manual": True,
        "send_on_auto": True,
    }
    status = dispatch_report_email_if_configured(
        _sample_daily_report(),
        report_kind="daily",
        trigger="manual",
        config=cfg,
        smtp_factory=_broken_factory,
    )
    assert status["sent"] is False
    assert status["skipped"] is False
    assert "network unreachable" in status["message"]


def test_generate_after_hours_report_invokes_email_dispatcher(demo_path: Path, tmp_path: Path):
    store = AfterHoursReportStore(tmp_path / "reports.json")
    dispatched = []

    def _fake_dispatcher(rep: dict, kind: str, trig: str) -> dict:
        dispatched.append((rep["id"], kind, trig))
        return {
            "sent": True,
            "skipped": False,
            "recipients": ["target@example.com"],
            "sent_at": "2026-12-02T09:20:00+08:00",
            "message": "已发送至 target@example.com",
        }

    report = generate_after_hours_report(
        trade_date=date(2026, 11, 20),
        person_key="个人",
        run_sync=False,
        trigger="manual",
        db_path=demo_path,
        store=store,
        quote_fetcher=lambda syms: {},
        news_fetcher=lambda syms: {},
        earnings_fetcher=lambda holdings, ref_date, days_ahead=10: [],
        alerts_fetcher=lambda d: [],
        ai_asker=lambda p, prov, m: "## 测试复盘\n今日平稳。",
        email_dispatcher=_fake_dispatcher,
    )
    assert dispatched == [(report["id"], "daily", "manual")]
    assert report["email_status"]["sent"] is True
    # 确认已落盘保存
    reloaded = store.get_report(report["id"])
    assert reloaded is not None
    assert reloaded["email_status"]["sent"] is True


def test_report_email_web_api_admin_guard_and_config_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from flask import Flask, g

    from portfolio.services import report_email as email_mod
    from portfolio.web import api_v1 as api_module
    from portfolio.web.security.auth_context import build_auth_context

    cfg_path = tmp_path / "api_config.json"
    monkeypatch.setattr(email_mod, "API_CONFIG_PATH", cfg_path)

    def _client(auth_ctx):
        app = Flask(__name__)
        app.register_blueprint(api_module.api_v1)

        @app.before_request
        def _inject():
            g.auth_context = auth_ctx

        return app.test_client()

    user_client = _client(
        build_auth_context(
            "REMOTE_PUBLIC",
            session_user={"user_id": 2, "username": "guest", "role": "user", "person_id": 5, "person_name": "访客"},
        )
    )
    assert user_client.get("/api/v1/ai/report-email/config").status_code == 403

    admin_client = _client(
        build_auth_context(
            "REMOTE_PUBLIC",
            session_user={"user_id": 1, "username": "admin", "role": "admin", "person_id": None, "person_name": "管理员"},
        )
    )
    resp_save = admin_client.post(
        "/api/v1/ai/report-email/config",
        json={
            "enabled": True,
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 465,
            "use_ssl": True,
            "username": "sender@gmail.com",
            "password": "xxxx yyyy zzzz wwww",
            "to_addresses": "target@example.com",
        },
    )
    assert resp_save.status_code == 200
    body = resp_save.get_json()
    assert body["config"]["password_set"] is True
    assert "password" not in body["config"]
    assert body["config"]["to_addresses"] == ["target@example.com"]

    resp_get = admin_client.get("/api/v1/ai/report-email/config")
    assert resp_get.status_code == 200
    assert resp_get.get_json()["config"]["username"] == "sender@gmail.com"
