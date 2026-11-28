"""AI 投资问答行情走势、技术指标与双引擎联网搜索（方式 A/B）单元测试。"""
from __future__ import annotations

import io
import json
import sqlite3
import urllib.error
from datetime import date, timedelta
from decimal import Decimal

from portfolio.services.ai_service import CodexAIService


def _create_market_db(path):
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE market_prices ("
            "id INTEGER PRIMARY KEY, symbol TEXT, price_type TEXT, trade_date TEXT, price_e8 INTEGER)"
        )
        # 插入 25 个交易日收盘价（满足 MA5/MA10/MA20/RSI14 全部计算）
        base_d = date(2026, 10, 20)
        for i in range(25):
            d_str = (base_d + timedelta(days=i)).isoformat()
            px = Decimal("100") + Decimal(i) * Decimal("2")
            conn.execute(
                "INSERT INTO market_prices (symbol, price_type, trade_date, price_e8) VALUES (?, ?, ?, ?)",
                ("NVDA", "DAILY_CLOSE", d_str, int(px * Decimal("100000000"))),
            )
        # 插入不足 15 日的短序列标的 AAPL（10 日）
        for i in range(10):
            d_str = (base_d + timedelta(days=i)).isoformat()
            px = Decimal("200") + Decimal(i)
            conn.execute(
                "INSERT INTO market_prices (symbol, price_type, trade_date, price_e8) VALUES (?, ?, ?, ?)",
                ("AAPL", "DAILY_CLOSE", d_str, int(px * Decimal("100000000"))),
            )
        conn.commit()
    finally:
        conn.close()


def test_local_market_prices_technicals_and_insufficient_rsi_graceful(tmp_path, monkeypatch):
    """验证从只读 SQLite market_prices 提取走势并计算 MA5/MA10/MA20/RSI14，数据不足时标注数据不足。"""
    db_file = tmp_path / "mkt.sqlite3"
    _create_market_db(db_file)

    monkeypatch.setattr(
        "portfolio.services.after_hours_report.fetch_after_hours_quotes",
        lambda syms: {
            "NVDA": {
                "regular_close": 149.5,
                "regular_change_pct": 0.0101,
                "after_hours_price": 151.0,
                "after_hours_change_pct": 0.01,
                "total_change_pct": 0.0202,
            }
        },
    )
    monkeypatch.setattr(
        "portfolio.services.after_hours_report.fetch_upcoming_earnings_events",
        lambda hs, td, days_ahead=14: [
            {"date": "2026-12-02", "days_away": 3, "symbol": "NVDA", "title": "NVDA 财报 (盘后)"}
        ],
    )

    ctx = CodexAIService.build_market_and_news_context(
        ["NVDA", "AAPL"],
        db_path=db_file,
        include_market_data=True,
        include_news=False,
    )
    assert "=== 最新行情报价、历史收盘走势与技术指标" in ctx
    assert "MA5=" in ctx and "MA10=" in ctx and "MA20=" in ctx
    assert "RSI(14)=100.00" in ctx  # 连续上涨 25 天 RSI14=100.00
    assert "RSI(14)=数据不足" in ctx  # AAPL 仅 10 天数据，严禁造数
    assert "近20日区间:" in ctx
    assert "近10日收盘轨迹:" in ctx
    assert "盘后: $151.00" in ctx
    assert "【近期财报预警（未来14天）】" in ctx and "NVDA 财报 (盘后)" in ctx


def test_method_a_injects_yahoo_news_for_gemini_and_codex(tmp_path, monkeypatch):
    """验证方式 A：include_news=True 时拉取新闻并注入上下文，且调用 gemini 时不传 web_search。"""
    db_file = tmp_path / "mkt.sqlite3"
    _create_market_db(db_file)

    monkeypatch.setattr("portfolio.services.after_hours_report.fetch_after_hours_quotes", lambda syms: {})
    monkeypatch.setattr("portfolio.services.after_hours_report.fetch_upcoming_earnings_events", lambda hs, td, days_ahead=14: [])
    monkeypatch.setattr(
        "portfolio.services.after_hours_report.fetch_ticker_news",
        lambda syms, hours_window=168, max_per_symbol=5: {
            "NVDA": [
                {
                    "title": "NVIDIA launches next-gen AI chip",
                    "publisher": "Reuters",
                    "published_bj": "11-29 00:30",
                    "summary": "Strong data center demand continues.",
                }
            ]
        },
    )

    ctx = CodexAIService.build_market_and_news_context(
        ["NVDA"],
        db_path=db_file,
        include_market_data=True,
        include_news=True,
    )
    assert "【最新外围新闻（近7天）】" in ctx
    assert "NVIDIA launches next-gen AI chip" in ctx
    assert "Reuters" in ctx

    captured_prompt = []
    monkeypatch.setattr(
        CodexAIService,
        "_ask_gemini",
        classmethod(lambda cls, full_prompt, **kw: captured_prompt.append(full_prompt) or "综合走势偏强。"),
    )
    ans = CodexAIService.ask("NVDA 后市怎么看", context=ctx, provider="gemini", enable_web_search=False)
    assert "综合走势偏强" in ans
    assert "NVIDIA launches next-gen AI chip" in captured_prompt[0]
    assert "严禁编造上下文和搜索结果中未出现的新闻" in captured_prompt[0]


def test_method_b_google_api_search_grounding_and_fallback(monkeypatch):
    """验证方式 B：google_api 启用 tools=[{google_search:{}}] 并解析参考来源；400 不支持时静默降级重试。"""
    monkeypatch.setattr(
        CodexAIService,
        "get_google_api_config",
        classmethod(lambda cls: {"api_key": "test-key", "model": "gemini-3.8-flash", "monthly_budget_usd": "8.50", "max_output_tokens": 8192}),
    )
    monkeypatch.setattr(
        CodexAIService,
        "get_google_api_monthly_usage",
        classmethod(lambda cls: {"estimated_cost_usd": "0.10"}),
    )
    monkeypatch.setattr(CodexAIService, "record_google_api_usage", classmethod(lambda cls, m, p, o: None))

    # 场景 1：原生搜索成功并返回 groundingChunks
    sent_payloads = []

    class _FakeResp:
        def __init__(self, obj):
            self._data = json.dumps(obj).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._data

    def _fake_urlopen_ok(req, timeout=180.0):
        sent_payloads.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp({
            "candidates": [{
                "content": {"parts": [{"text": "结合走势与最新消息，NVDA 维持多头趋势。"}]},
                "groundingMetadata": {
                    "groundingChunks": [
                        {"web": {"title": "Reuters NVDA Report", "uri": "https://www.reuters.com/nvda"}},
                        {"web": {"title": "Reuters Dup", "uri": "https://www.reuters.com/nvda"}},
                        {"web": {"title": "Yahoo Finance", "uri": "https://finance.yahoo.com/quote/NVDA"}},
                    ]
                },
            }],
            "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50},
        })

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_ok)
    reply = CodexAIService.ask(
        "NVDA 怎么看",
        context="=== 上下文 ===",
        provider="google_api",
        enable_web_search=True,
    )
    assert sent_payloads[0].get("tools") == [{"google_search": {}}]
    assert "🌐 联网参考来源" in reply
    assert "[Reuters NVDA Report](https://www.reuters.com/nvda)" in reply
    assert reply.count("https://www.reuters.com/nvda") == 1  # 去重

    # 场景 2：模型返回 HTTP 400 不支持 google_search -> 自动去掉 tools 重试并降级补充新闻
    retry_payloads = []
    monkeypatch.setattr(
        "portfolio.services.after_hours_report.fetch_ticker_news",
        lambda syms, hours_window=168, max_per_symbol=5: {
            "NVDA": [{"title": "Fallback News Headline", "publisher": "CNBC", "published_bj": "11-29 01:00", "summary": ""}]
        },
    )

    def _fake_urlopen_400_then_ok(req, timeout=180.0):
        body = json.loads(req.data.decode("utf-8"))
        retry_payloads.append(body)
        if "tools" in body:
            err_fp = io.BytesIO(json.dumps({"error": {"message": "google_search tool is not supported for this model"}}).encode("utf-8"))
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, err_fp)
        return _FakeResp({
            "candidates": [{"content": {"parts": [{"text": "已基于降级财经新闻完成分析。"}]}}],
            "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 40},
        })

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen_400_then_ok)
    fallback_reply = CodexAIService.ask(
        "NVDA 怎么看",
        context="=== 上下文 ===",
        provider="google_api",
        enable_web_search=True,
        web_search_fallback_symbols=["NVDA"],
    )
    assert "tools" in retry_payloads[0]
    assert "tools" not in retry_payloads[1]
    assert "Fallback News Headline" in retry_payloads[1]["contents"][0]["parts"][0]["text"]
    assert "已自动降级为内置财经新闻" in fallback_reply


def test_web_api_chat_routes_include_market_news_by_provider(monkeypatch):
    """验证 /api/v1/ai/chat 正确接收 include_market_news 并按 google_api vs gemini 分流。"""
    from flask import Flask, g

    from portfolio.web import api_v1 as api_module
    from portfolio.web.security.auth_context import build_auth_context

    app = Flask(__name__)
    app.register_blueprint(api_module.api_v1)

    @app.before_request
    def _inject_auth():
        g.auth_context = build_auth_context(
            "REMOTE_PUBLIC",
            session_user={"user_id": 1, "username": "admin", "role": "admin", "person_id": None, "person_name": "管理员"},
        )

    client = app.test_client()

    calls = []

    class _FakeSvc:
        def calculate(self, scope):
            return object()

    monkeypatch.setattr("portfolio.web.api_v1.get_analytics_service", lambda: _FakeSvc())
    monkeypatch.setattr("portfolio.web.api_v1.load_ai_sessions", lambda fname: {})
    monkeypatch.setattr("portfolio.web.api_v1.save_ai_sessions", lambda fname, data: None)
    monkeypatch.setattr(
        "portfolio.web.api_v1.AIService.build_portfolio_context",
        lambda *a, **kw: calls.append(("portfolio", kw)) or "PORTFOLIO_CTX",
    )
    monkeypatch.setattr(
        "portfolio.web.api_v1.AIService.build_market_and_news_context",
        lambda *a, **kw: calls.append(("market_only", kw)) or "MARKET_ONLY_CTX",
    )
    monkeypatch.setattr(
        "portfolio.web.api_v1.AIService.ask",
        lambda prompt, **kw: calls.append(("ask", kw)) or "OK_ANSWER",
    )

    # 1. google_api + include_market_news=True -> enable_web_search=True, include_news=False
    r1 = client.post(
        "/api/v1/ai/chat",
        json={"prompt": "分析 NVDA", "provider": "google_api", "symbol": "NVDA", "include_context": True, "include_market_news": True},
    )
    assert r1.status_code == 200
    assert calls[0][0] == "portfolio"
    assert calls[0][1]["include_market_data"] is True
    assert calls[0][1]["include_news"] is False
    assert calls[1][1]["enable_web_search"] is True

    # 2. gemini + include_context=False + include_market_news=True -> 仅注入行情与方式 A 新闻
    calls.clear()
    r2 = client.post(
        "/api/v1/ai/chat",
        json={"prompt": "分析 NVDA", "provider": "gemini", "symbol": "NVDA", "include_context": False, "include_market_news": True},
    )
    assert r2.status_code == 200
    assert calls[0][0] == "market_only"
    assert calls[0][1]["include_market_data"] is True
    assert calls[0][1]["include_news"] is True
    assert calls[1][1]["enable_web_search"] is False
