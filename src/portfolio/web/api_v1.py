"""Standardized REST API v1 for Money Portfolio Web & Desktop Clients.

Provides unified, robust endpoints for:
1. System Bootstrap & Profile: /api/v1/bootstrap
2. Portfolio Overview & Intraday: /api/v1/portfolio/overview, /api/v1/holdings/today
3. Desktop Analytical Reports: /api/v1/reports, /api/v1/reports/<name>
4. Standardized Trades History & Provenance: /api/v1/trades, /api/v1/trades/<id>/detail
5. People & Multi-person Attribution: /api/v1/people
6. Broker Channels & Balances: /api/v1/brokers
7. Stock Ownership Penetration & Reconciliation: /api/v1/ownership
8. Holdings Earnings Calendar: /api/v1/earnings-calendar
9. Full Visual Charts Gallery: /api/v1/charts, /api/v1/charts/top_days, top_months, ranking
10. Market Monitoring & Alert Rules: /api/v1/monitoring/... (watchlist, rules CRUD, alerts, kline)
11. AI Assistant & Stock Analysis: /api/v1/ai/... (chat, stock chat, history)
12. System, Database Diagnostics & Reconciliation: /api/v1/system/... (db check, progress, metrics, reconcile)
"""

import csv
import io
import json
import logging
import math
import sqlite3
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from threading import RLock
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, Response, g, jsonify, request

from portfolio.domain.models import QueryScope, TradeFilters
from portfolio.domain.technical_indicators import series, technicals
from portfolio.paths import DATABASE_PATH, PROJECT_DIR
from portfolio.services.ai_service import (
    AGY_DEFAULT_MODELS,
    DEFAULT_GOOGLE_API_BUDGET_USD,
    DEFAULT_GOOGLE_API_MAX_OUTPUT_TOKENS,
    DEFAULT_GOOGLE_API_MODEL,
    GOOGLE_API_MODELS,
    SUPPORTED_AI_PROVIDERS,
    _mask_api_key,
    normalize_ai_provider,
)
from portfolio.services.ai_service import (
    CodexAIService as AIService,
)
from portfolio.services.analytics_service import AnalyticsService
from portfolio.services.charts_service import build_charts, rank_chart
from portfolio.services.earnings_service import EarningsService
from portfolio.services.lake_writer_store import LAKE_WRITER_FILENAME, LakeWriterStore
from portfolio.services.monitor_store import BASIS, MonitorRule, MonitorStore
from portfolio.services.notification_service import notification_service
from portfolio.services.trades_service import TradesService
from portfolio.web.security.audit import record_audit_event
from portfolio.web.security.auth_context import (
    CAP_AI_CHAT,
    CAP_AI_STOCK,
    CAP_MANAGE_RULES,
    CAP_MANAGE_USERS,
    CAP_VIEW_ASSETS,
    CAP_VIEW_MARKET,
    AuthContext,
    require_capability,
)

logger = logging.getLogger("portfolio.web.api_v1")

api_v1 = Blueprint("api_v1", __name__, url_prefix="/api/v1")


def serialize_val(val: Any) -> Any:
    """Safely convert Decimal, date, and objects to JSON-serializable types."""
    if val is None:
        return None
    if isinstance(val, Decimal):
        try:
            return float(val)
        except Exception:
            return str(val)
    if isinstance(val, (date, datetime)):
        return val.isoformat()
    return val


def get_analytics_service() -> AnalyticsService:
    from portfolio.web.app import get_analytics_service as _get_svc
    return _get_svc()


def get_monitor_store() -> Optional[MonitorStore]:
    from portfolio.web.app import get_monitor_store as _get_store
    return _get_store()


def get_trades_service() -> TradesService:
    return TradesService(DATABASE_PATH)


def get_earnings_service() -> EarningsService:
    from PySide6.QtCore import QStandardPaths

    from portfolio.services.quote_store import QuoteStore
    store_path = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)) / "live_quotes.sqlite3"
    quote_store = QuoteStore(store_path) if store_path.exists() else None
    return EarningsService(store=quote_store)


def get_user_query_scope(as_of: Optional[date] = None, currency: str = "USD", person_id: Optional[int] = None) -> QueryScope:
    from portfolio.domain.models import Ledger
    ctx: AuthContext = getattr(g, "auth_context", None)
    if person_id is None:
        person_id=request.args.get("person_id",type=int)
    target_person_ids = None

    if ctx and not ctx.is_lan_viewer() and not ctx.is_admin():
        # Empty/unbound person permissions must never become the engine's
        # falsy "all people" scope.
        target_person_ids = tuple(ctx.allowed_person_ids or (-99999,))

    if person_id is not None:
        if target_person_ids is not None:
            if person_id in target_person_ids:
                target_person_ids = (person_id,)
            else:
                target_person_ids = (-99999,)
        else:
            target_person_ids = (person_id,)

    return QueryScope(
        as_of=as_of or date.today(),
        ledger=Ledger.PERSON,
        person_ids=target_person_ids,
        start_date=min(date(2025, 1, 1), as_of or date.today()),
        reporting_currency=currency,
    )


def asset_filter_scope(service, scope, *, broker_param="broker", ticker_param="ticker"):
    from portfolio.db.connection import readonly_connection
    from portfolio.services.holdings_management_service import CHANNEL_LABELS

    broker = (request.args.get(broker_param) or "").strip()
    ticker = (request.args.get(ticker_param) or "").strip().upper()
    if not broker and not ticker:
        return scope
    with readonly_connection(service.path) as connection:
        if broker:
            code = next((code for code, label in CHANNEL_LABELS.items() if label == broker), broker)
            rows = connection.execute(
                "SELECT id FROM broker_accounts WHERE broker_code=? COLLATE NOCASE OR display_name=?",
                (code, broker),
            )
            scope = replace(scope, account_ids=tuple(row[0] for row in rows) or (-99999,))
        if ticker:
            rows = connection.execute(
                "SELECT id FROM instruments WHERE upper(symbol)=? OR upper(symbol || '.' || market)=?",
                (ticker, ticker),
            )
            scope = replace(scope, instrument_ids=tuple(row[0] for row in rows) or (-99999,))
    return scope


def get_current_user_scope() -> Tuple[Optional[int], Optional[str]]:
    ctx: AuthContext = getattr(g, "auth_context", None)
    if not ctx or ctx.is_lan_viewer() or ctx.is_admin():
        return None, None
    p_id = ctx.allowed_person_ids[0] if ctx.allowed_person_ids else None
    return p_id, ctx.person_name


# ------------------------------------------------------------------------------
# 1. System Bootstrap & User Profile
# ------------------------------------------------------------------------------


@api_v1.route("/bootstrap", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_bootstrap():
    """Return application bootstrap state, user profile, capabilities, database info and system preferences."""
    from portfolio.web.security.ownership_access import can_view_ownership
    ctx: AuthContext = getattr(g, "auth_context", None)
    user_info = ctx.to_dict() if ctx else {
        "authenticated": False,
        "username": None,
        "role": "unauthenticated",
        "principal_type": "UNAUTHENTICATED",
        "capabilities": [],
        "is_lan": False,
        "access_mode": "REMOTE_PUBLIC",
        "person_name": None,
        "person_id": None,
    }
    user_info['can_view_ownership']=can_view_ownership()

    db_exists = DATABASE_PATH.is_file()
    db_size = DATABASE_PATH.stat().st_size if db_exists else 0

    record_count = 0
    persons = []
    if db_exists:
        try:
            with sqlite3.connect(DATABASE_PATH) as conn:
                cur = conn.cursor()
                cur.execute("SELECT count(*) FROM broker_trades")
                record_count = cur.fetchone()[0]
                cur.execute("SELECT id, name FROM persons WHERE enabled=1 ORDER BY id")
                persons = [{"id": r[0], "name": r[1]} for r in cur.fetchall()]
                if ctx and not ctx.is_lan_viewer() and not ctx.is_admin() and ctx.allowed_person_ids is not None:
                    persons = [p for p in persons if p["id"] in ctx.allowed_person_ids]
        except Exception:
            pass

    # Avoid a foreground financial replay during bootstrap so login/page-load responds in milliseconds.
    _DEFAULT_REPORTS = (
        ("当前持仓", "当前持仓"),
        ("股票汇总", "股票汇总"),
        ("每日持仓收益", "每日持仓收益"),
        ("每月持仓收益", "每月持仓收益"),
        ("月度净投入明细", "月度净投入明细"),
        ("完整交易净投入", "完整交易净投入"),
        ("每月微操收益", "每月微操收益"),
        ("微操配对证据", "微操配对证据"),
        ("交易回放", "此页为有效账本完整回放；审计原始页另可查看撤销/参考行。"),
        ("人员划转", "权益在人员之间变更，不能计入券商真实成交。"),
        ("渠道汇总", "渠道汇总"),
        ("分类汇总", "分类汇总"),
        ("收益日历", "收益日历"),
        ("季度矩阵", "季度矩阵"),
        ("数据异常", "数据异常诊断"),
        ("资金事件", "资金收付是净变动，未经可信期初余额不能称为现金余额。"),
        ("资产调整", "只读原始记录；不把现金/融资调整混入股票市值。"),
        ("导入批次", "只读原始记录；不把现金/融资调整混入股票市值。"),
        ("汇率", "优先源库当日值；ECB参考汇率保存在独立缓存库。"),
        ("行情状态", "行情状态"),
        ("原始记录", "按来源行只读索引；点击查看遮盖后的 JSON，不自动导出原始敏感 payload。"),
        ("人员资产", "人员资产"),
        ("账户资产", "账户资产"),
        ("指标说明", "指标说明"),
        ("取值逻辑", "原 Excel 说明只作规则证据；与新引擎差异见决策文档。"),
        ("总览取值逻辑", "原 Excel 说明只作规则证据；与新引擎差异见决策文档。"),
        ("月度趋势", "月度趋势"),
    )
    reports_meta = [
        {
            "name": name,
            "group": "核心报表" if name in ("当前持仓", "今日盈亏", "股票汇总", "人员资产", "渠道汇总") else "明细与审计",
            "description": desc,
        }
        for name, desc in _DEFAULT_REPORTS
    ]

    # Catalog reads stay read-only and use the actual Money3 schema.
    accounts=[]
    if db_exists:
        from portfolio.db.connection import readonly_connection
        with readonly_connection(DATABASE_PATH) as conn:
            accounts=[r[0] for r in conn.execute('SELECT DISTINCT broker_code FROM broker_accounts ORDER BY broker_code')]
    from portfolio.services.derived_store import DerivedStore
    cache_initialized=DerivedStore(DATABASE_PATH).available

    return jsonify({
        "status": "ok",
        "user": user_info,
        "access_mode": user_info.get("access_mode", "LAN"),
        "persons": persons,
        "people": persons,
        "accounts": accounts,
        "reports": reports_meta,
        "design_tokens": {
            "row_height": 40,
            "header_height": 42,
            "card_radius": 12,
            "control_radius": 8,
        },
        "database": {
            "name": DATABASE_PATH.name,
            "path": str(DATABASE_PATH),
            "exists": db_exists,
            "size_bytes": db_size,
            "record_count": record_count,
            "derived_initialized": cache_initialized,
            "as_of": date.today().isoformat(),
        },
        "system": {
            "version": "3.1.0",
            "platform": "macOS",
            "server_time": datetime.now().isoformat(),
            "default_currency": "USD",
            "metric_mode": "EXCEL_COMPAT",
        },
        "preferences": {
            "theme": "light",
            "green_profit": True,
            "bark_configured": bool(notification_service.bark_url),
        },
    })


# ------------------------------------------------------------------------------
# 2. Portfolio Overview & Intraday
# ------------------------------------------------------------------------------


@api_v1.route("/portfolio/overview", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_portfolio_overview():
    """Retrieve full portfolio KPI cards, holdings allocation, and trend snapshot."""
    try:
        svc = get_analytics_service()
        person_id = request.args.get("person_id", type=int)
        currency = request.args.get("currency", "USD")
        scope = asset_filter_scope(svc, get_user_query_scope(currency=currency, person_id=person_id))

        res = svc.calculate(scope)
        from portfolio.services.overview_metrics import overview_metrics
        display_metrics=overview_metrics(res)
        metric_map = {m.name: m.value for m in display_metrics}

        total_asset_val = metric_map.get("当前总资产")
        total_profit_val = metric_map.get("全时期总盈亏")
        total_profit_rate_val = metric_map.get("全时期收益率")
        today_profit_val = metric_map.get("今日盈亏")
        today_profit_rate_val = metric_map.get("当日收益率")

        # Category distribution pie & stock value
        category_rows = []
        stock_value = Decimal("0")
        if "当前持仓" in res.reports:
            cat_map = {}
            for r in res.reports["当前持仓"].rows:
                cat = r.values[1] or "未分类"
                mv = r.values[5] or Decimal("0")  # 市值
                stock_value += mv
                cat_map[cat] = cat_map.get(cat, Decimal("0")) + mv
            for cat, val in cat_map.items():
                category_rows.append({"name": cat, "value": serialize_val(val)})

        # Broker channel distribution
        channel_rows = []
        total_cash = Decimal("0")
        if "渠道汇总" in res.reports:
            for r in res.reports["渠道汇总"].rows:
                c_cash = r.values[12]
                if c_cash:
                    total_cash += Decimal(str(c_cash))
                c_asset = r.values[1] or Decimal("0")
                channel_rows.append({
                    "channel": r.values[0],
                    "total_asset": serialize_val(c_asset),
                    "cash": serialize_val(c_cash),
                    "stock_value": serialize_val(c_asset - (c_cash or Decimal("0"))),
                })

        cash_balance_val = total_cash if total_cash > 0 else (total_asset_val - stock_value if total_asset_val else Decimal("0"))

        kpis = {
            "total_asset": serialize_val(total_asset_val),
            "total_profit": serialize_val(total_profit_val),
            "total_profit_rate": f"{float(total_profit_rate_val) * 100:.2f}%" if total_profit_rate_val is not None else "—",
            "today_profit": serialize_val(today_profit_val),
            "today_profit_rate": f"{float(today_profit_rate_val) * 100:.2f}%" if today_profit_rate_val is not None else "—",
            "cash_balance": serialize_val(cash_balance_val),
            "stock_value": serialize_val(stock_value),
            "net_invested": serialize_val(metric_map.get("回本缺口")),
            "holdings_count": len(res.reports["当前持仓"].rows) if "当前持仓" in res.reports else 0,
            "currency": currency,
            "allocations": category_rows,
        }

        return jsonify({
            "status": "ok",
            "snapshot_id": datetime.now().isoformat(),
            "as_of": scope.as_of.isoformat(),
            "currency": currency,
            "user": g.auth_context.to_dict() if hasattr(g, "auth_context") and g.auth_context else None,
            "metrics": {m.name: serialize_val(m.value) for m in display_metrics},
            "overview": kpis,
            "kpis": kpis,
            "category_distribution": category_rows,
            "channel_distribution": channel_rows,
            "data_asof": getattr(res, "latest", date.today().isoformat()),
        })
    except Exception as e:
        logger.exception("Overview calculation error")
        return jsonify({"status": "error", "message": str(e)}), 500


_today_service = None
_today_service_lock = RLock()


class TodayQueryError(ValueError):
    pass


def get_today_service():
    global _today_service
    from portfolio.services.web_today import WebTodayService
    with _today_service_lock:
        if _today_service is None:
            _today_service = WebTodayService(DATABASE_PATH)
        return _today_service


def today_payload(*, include_curve=True):
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    try:
        selected = date.fromisoformat(request.args.get("as_of") or today.isoformat())
    except ValueError as exc:
        raise TodayQueryError("日期格式无效。") from exc
    if selected > today:
        raise TodayQueryError("截止日期不能晚于今天。")
    scope = get_user_query_scope(as_of=selected, person_id=request.args.get("person_id", type=int))
    # Whole-security search preserves all cost history, exactly as native global search.
    scope = replace(scope, search=(request.args.get("search") or "").strip())
    service = get_today_service()
    scope = asset_filter_scope(service, scope, broker_param="asset_broker", ticker_param="asset_ticker")
    return service.snapshot(
        scope, ticker=(request.args.get("ticker") or "").strip(),
        channel=request.args.get("channel") or None,
        enabled=request.args.get("live", "1") != "0",
        sort_col=request.args.get("sort_col"),
        descending=request.args.get("sort_dir", "desc") == "desc",
        include_curve=include_curve,
    )


@api_v1.route("/holdings/today", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_holdings_today():
    """One immutable native-equivalent snapshot: cards, curves, channels and rows."""
    try:
        return jsonify(today_payload())
    except TodayQueryError:
        return jsonify(status="error", message="日期或筛选参数无效，请检查后重试。"), 400
    except Exception:
        logger.error("Today's P&L snapshot failed", exc_info=False)
        return jsonify(status="error", message="今日盈亏读取失败，请检查账本及行情缓存后重试；已有数据保留。"), 503


@api_v1.route('/charts/today',methods=['GET'])
@require_capability(CAP_VIEW_ASSETS)
def api_saved_today_curve():
    """Read saved five-minute points independently of full holdings reports."""
    try:
        from types import SimpleNamespace
        from zoneinfo import ZoneInfo

        from portfolio.domain.live_quotes import UTC, market_trade_day, us_session
        now=datetime.now(UTC);today=now.astimezone(ZoneInfo('Asia/Shanghai')).date()
        selected=date.fromisoformat(request.args.get('as_of') or str(today))
        if selected>today:raise ValueError('截止日期不能晚于今天。')
        scope=get_user_query_scope(as_of=selected,person_id=request.args.get('person_id',type=int))
        scope=replace(scope,search=(request.args.get('search') or '').strip())
        service=get_today_service()
        scope=asset_filter_scope(service, scope, broker_param="asset_broker", ticker_param="asset_ticker")
        _,days,halves,_=service.store.load(now)
        if selected==today:scope=replace(scope,as_of=market_trade_day(now,days,halves))
        context=SimpleNamespace(scope=scope,trading_days=tuple(d.isoformat() for d in sorted(days)))
        curve=service.curve(context,None,us_session(now,days,halves) if selected==today else None,now,
                            ticker=(request.args.get('ticker') or '').strip(),channel=request.args.get('channel') or None)
        return jsonify(status='ok',curve=curve)
    except (ValueError,TypeError):
        return jsonify(status='error',message='日期或筛选条件无效，未读取其他人员数据。'),400
    except Exception:
        logger.exception('Saved day curve read failed')
        return jsonify(status='error',message='五分钟派生明细暂时读取失败，请检查后台任务状态。'),503


# ------------------------------------------------------------------------------
# 2.5. Unified Holdings Management (Dashboard, Unified Detail, Stock Drawer)
# ------------------------------------------------------------------------------


@api_v1.route("/holdings/dashboard", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_holdings_dashboard():
    """Retrieve holdings management dashboard: 4 cards, person/broker/stock summaries, and donut distribution."""
    try:
        from portfolio.services.holdings_management_service import HoldingsManagementService
        svc = get_analytics_service()
        person_id = request.args.get("person_id", type=int)
        scope = asset_filter_scope(svc, get_user_query_scope(person_id=person_id))
        analytics = svc.calculate(scope)
        data = HoldingsManagementService.get_dashboard_data(analytics, scope, person_id=person_id)
        return jsonify(status="ok", **data)
    except Exception as e:
        logger.exception("Holdings dashboard error")
        return jsonify(status="error", message=str(e)), 500


@api_v1.route("/holdings/detail", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_holdings_detail():
    """Retrieve unified holdings detail rows supporting person, broker, and stock dimensions."""
    try:
        from portfolio.services.closed_analytics_service import (
            build_closed_dashboard_analytics,
            filter_closed_rows,
            resolve_close_date_bounds,
        )
        from portfolio.services.holdings_management_service import (
            HoldingsManagementService,
            channel_label,
            closed_account_rows,
            closed_columns,
        )
        from portfolio.services.open_holdings_analytics_service import (
            build_open_holdings_dashboard,
        )
        svc = get_analytics_service()
        dimension = request.args.get("dimension", "person")
        person_id = request.args.get("person_id", type=int)
        broker = request.args.get("broker") or None
        ticker = request.args.get("ticker") or None
        status = request.args.get("status") or None
        search = request.args.get("search") or None
        stock_type = request.args.get("stock_type") or None
        industry = request.args.get("industry") or None
        currency = request.args.get("currency") or None
        pnl_filter = request.args.get("pnl_filter", "all")
        closed_mode = request.args.get("closed_mode", "person")
        close_date = request.args.get("close_date", "all")
        close_start = request.args.get("close_start") or None
        close_end = request.args.get("close_end") or None
        pnl_status = request.args.get("pnl_status") or None
        trend_window = request.args.get("trend_window") or ("all" if status == "已清仓" else "ytd")
        include_dashboard = request.args.get("include_closed_dashboard", "") == "1"
        page = request.args.get("page", 1, type=int)
        page_size = request.args.get("page_size", 50, type=int)
        if page < 1 or page_size < 1 or closed_mode not in ("person", "account"):
            return jsonify(status="error", message="无效的持仓明细参数"), 400

        scope = asset_filter_scope(svc, get_user_query_scope(person_id=person_id),
                                   broker_param="asset_broker", ticker_param="asset_ticker")
        analytics = svc.calculate(scope)
        open_dashboard = None
        if status == "已清仓" and closed_mode == "account":
            report = get_today_service().closed_report(analytics)
            all_broker_rows = closed_account_rows(report, analytics=analytics, db_path=svc.path) if include_dashboard else []
            rows = closed_account_rows(report, broker=broker, ticker=ticker, search=search, analytics=analytics, db_path=svc.path)
        elif status in ("持有中", "当前持仓"):
            all_open_rows = HoldingsManagementService.get_holdings_detail_rows(
                analytics, dimension=dimension, person_id=person_id, broker=None, ticker=ticker, status="持有中",
                search=None, db_path=svc.path,
            )
            open_dashboard = build_open_holdings_dashboard(
                analytics,
                all_open_rows,
                db_path=svc.path,
                person_id=person_id,
                broker=broker,
                stock_type=stock_type,
                industry=industry,
                currency=currency,
                search=search,
                pnl_filter=pnl_filter,
                trend_window=trend_window,
            )
            rows = open_dashboard.get("rows", [])
            all_broker_rows = []
        else:
            rows = HoldingsManagementService.get_holdings_detail_rows(
                analytics, dimension=dimension, person_id=person_id, broker=broker, ticker=ticker, status=status,
                search=search, db_path=svc.path,
            )
            all_broker_rows = (
                rows if (status == "已清仓" and include_dashboard and not broker and not ticker and not search)
                else HoldingsManagementService.get_holdings_detail_rows(
                    analytics, dimension=dimension, person_id=person_id, broker=None, ticker=None, status="已清仓",
                    search=None, db_path=svc.path,
                ) if (status == "已清仓" and include_dashboard) else []
            )
        closed_dashboard = None
        available_brokers = []
        if status == "已清仓":
            start_d, end_d = resolve_close_date_bounds(close_date, custom_start=close_start, custom_end=close_end)
            scoped_rows = filter_closed_rows(rows, start_date=start_d, end_date=end_d)
            if include_dashboard or page == 1:
                closed_dashboard = build_closed_dashboard_analytics(
                    analytics,
                    scoped_rows,
                    mode=closed_mode,
                    trend_window=trend_window,
                )
                available_brokers = sorted({
                    channel_label(str(r.get("channel") or "").split(" · #")[0].strip())
                    for r in (all_broker_rows or scoped_rows)
                    if r.get("channel")
                })
            rows = filter_closed_rows(scoped_rows, pnl_status=pnl_status)
        start = (page - 1) * page_size
        columns = closed_columns(closed_mode) if status == "已清仓" else ()
        payload: dict[str, Any] = dict(
            status="ok", rows=rows[start:start + page_size], total=len(rows), page=page,
            page_size=page_size, columns=columns,
        )
        if closed_dashboard is not None:
            payload["closed_dashboard"] = closed_dashboard
            payload["available_brokers"] = available_brokers
        if open_dashboard is not None:
            payload["open_dashboard"] = open_dashboard
        return jsonify(payload)
    except Exception as e:
        logger.exception("Holdings detail error")
        return jsonify(status="error", message=str(e)), 500


@api_v1.route("/holdings/trade_counts", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_holdings_trade_counts():
    """Batch query trade counts (buy_count, sell_count) grouped by person, account, instrument."""
    try:
        counts_map = HoldingsManagementService.get_trade_counts_map()
        if counts_map is None:
            return jsonify(status="error", message="查询交易次数失败"), 500
        # Convert tuple keys to string representation for JSON output: "personId_accountId_instrumentId"
        result = {f"{k[0]}_{k[1]}_{k[2]}": {"buy_count": v[0], "sell_count": v[1]} for k, v in counts_map.items()}
        return jsonify(status="ok", counts=result)
    except Exception as e:
        logger.exception("Failed to query trade counts")
        return jsonify(status="error", message=str(e)), 500


@api_v1.route("/holdings/stock_drawer", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_holdings_stock_drawer():
    """Retrieve 4-tab stock right drawer details for a ticker."""
    try:
        ticker = (request.args.get("ticker") or "").strip()
        if not ticker:
            return jsonify(status="error", message="缺少股票代码 (ticker)"), 400
        from portfolio.services.holdings_management_service import HoldingsManagementService
        svc = get_analytics_service()
        person_id = request.args.get("person_id", type=int)
        broker = request.args.get("broker") or None
        scope = asset_filter_scope(svc, get_user_query_scope(person_id=person_id),
                                   broker_param="asset_broker", ticker_param="asset_ticker")
        analytics = svc.calculate(scope)
        data = HoldingsManagementService.get_stock_drawer_data(
            str(svc.path), analytics, ticker, person_id=person_id, broker=broker,
            account_id=request.args.get("account_id", type=int),
            instrument_id=request.args.get("instrument_id", type=int),
        )
        return jsonify(status="ok", **data)
    except Exception as e:
        logger.exception("Stock drawer error")
        return jsonify(status="error", message=str(e)), 500


# ------------------------------------------------------------------------------
# 3. Desktop Analytical Reports (28 Reports Engine)
# ------------------------------------------------------------------------------


@api_v1.route("/reports", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_reports_list():
    """List all available 28 desktop analytical reports with groupings and descriptions."""
    report_groups = [
        {"name": "当前持仓", "group": "核心持仓", "description": "当前名下全部有效持仓证券、成本均价及未实现浮动盈亏"},
        {"name": "今日盈亏", "group": "核心持仓", "description": "当日盘中最新市值波动、涨跌幅及各持仓贡献明细"},
        {"name": "股票汇总", "group": "核心持仓", "description": "全历史各股票累计盈亏、清仓收益及胜率统揽"},
        {"name": "人员资产", "group": "主体与归属", "description": "按出资人员主体核算独立资产、持仓成本与盈亏"},
        {"name": "渠道汇总", "group": "主体与归属", "description": "按各大券商托管渠道汇总资产分布与可用现金"},
        {"name": "股票归属", "group": "主体与归属", "description": "穿透核算各券商账户下股票在出资人之间的具体股数分配"},
        {"name": "每日持仓收益", "group": "收益分析", "description": "全时期逐日持仓净值波动、日收益及操作笔数完整明细"},
        {"name": "每月持仓收益", "group": "收益分析", "description": "按月度汇总持仓收益、微操贡献及月末净值"},
        {"name": "每月微操收益", "group": "收益分析", "description": "日内或短期高抛低吸做T微操闭环盈利确认与配对记录"},
        {"name": "微操配对证据", "group": "收益分析", "description": "高精度配对算法留存的微操买卖对应证据链"},
        {"name": "月度净投入明细", "group": "收益分析", "description": "每月出入金、转账及本金净流入流出记录"},
        {"name": "完整交易净投入", "group": "收益分析", "description": "全生命周期累计现金投入与本金回放"},
        {"name": "交易回放", "group": "交易与流水", "description": "包含拆股、人员划转及结算的账本完整时间线回放"},
        {"name": "人员划转", "group": "交易与流水", "description": "出资人之间的证券份额内部划转与权益交接审计"},
        {"name": "资金事件", "group": "交易与流水", "description": "现金股息红利、利息税费及资金流水审计"},
        {"name": "资产调整", "group": "交易与流水", "description": "人工调账、开账对齐及特殊财务调整事件"},
        {"name": "导入批次", "group": "系统与审计", "description": "外部流水与 API 导入批次日志与状态追踪"},
        {"name": "原始记录", "group": "系统与审计", "description": "原始 Excel/API 未经计算的原始数据行证据"},
        {"name": "行情状态", "group": "系统与审计", "description": "外部行情数据同步日期、收盘价与估值基准日覆盖率"},
        {"name": "汇率", "group": "系统与审计", "description": "多币种官方结算汇率历史与补齐记录"},
        {"name": "数据异常", "group": "系统与审计", "description": "财务审计引擎自动检出的不平、负持仓与规则预警清单"},
        {"name": "Excel差异核对", "group": "系统与审计", "description": "与历史手工账 Excel 对比的对账一致性差异报告"},
        {"name": "指标说明", "group": "系统与审计", "description": "全部 18 项财务指标的标准计算公式与定义字典"},
    ]
    from portfolio.web.security.ownership_access import can_view_ownership
    if not can_view_ownership():report_groups=[r for r in report_groups if r['name']!='股票归属']
    return jsonify({"status": "ok", "reports": report_groups, "count": len(report_groups)})


def find_primary_time_column(columns: list[str]) -> str | None:
    for priority_col in (
        "时间", "交易时间", "日期", "月份", "触发时间", "披露日期", "折算日期", "rate_date",
        "最终清仓时间", "首次买入时间", "有效自", "effective_from", "business_date", "imported_at_utc"
    ):
        if priority_col in columns:
            return priority_col
    for col in columns:
        if any(k in col for k in ("时间", "日期", "月份", "date", "time", "UTC", "utc", "effective_")):
            return col
    return None


def parse_sort_key(val, is_desc: bool, row=None, orig_idx: int = 0):
    is_missing = val is None or val == "" or val == "—" or val == "-" or str(val).strip().lower() in ("none", "null")
    missing_group = (0 if is_desc else 1) if is_missing else (1 if is_desc else 0)
    if is_missing:
        return (missing_group, 0, 0.0, "", orig_idx)

    sec_id = 0
    if row is not None and hasattr(row, "metadata") and isinstance(row.metadata, dict):
        sec_id = row.metadata.get("id") or row.metadata.get("record_id") or 0
        if not sec_id and "source_record_ids" in row.metadata:
            s_ids = row.metadata["source_record_ids"]
            if s_ids:
                sec_id = s_ids[0]

    if isinstance(val, (datetime, date)):
        return (missing_group, 2, 0.0, val.isoformat(), sec_id or orig_idx)

    if isinstance(val, (int, float, Decimal)):
        return (missing_group, 1, float(val), "", sec_id or orig_idx)

    if isinstance(val, str):
        v = val.strip()
        clean = v.replace("$", "").replace(",", "").replace("%", "").strip()
        if clean.startswith("(") and clean.endswith(")"):
            clean = "-" + clean[1:-1].strip()
        try:
            num = float(clean)
            return (missing_group, 1, num, "", sec_id or orig_idx)
        except ValueError:
            pass
        return (missing_group, 2, 0.0, v.lower(), sec_id or orig_idx)

    return (missing_group, 2, 0.0, str(val).lower(), sec_id or orig_idx)


@api_v1.route("/reports/<report_name>", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_reports_detail(report_name: str):
    """Deliver full column metadata, rows, totals and pagination for any requested report."""
    if report_name=='股票归属':
        from portfolio.web.security.ownership_access import can_view_ownership, denied
        if not can_view_ownership():return denied()
    if report_name in ("今日盈亏", "当日盈亏"):
        return api_holdings_today()
    try:
        svc = get_analytics_service()
        person_id = request.args.get("person_id", type=int)
        scope = get_user_query_scope(person_id=person_id)
        res = svc.calculate(scope)

        report = None
        if report_name == "清仓收益":
            report = get_today_service().closed_report(res)
        elif report_name == "股票归属":
            report = res.reports.get("人员划转") or res.reports.get("股票汇总")
        elif report_name == "券商资产":
            report = res.reports.get("渠道汇总") or res.reports.get("账户资产")
        else:
            report = res.reports.get(report_name)

        if not report:
            return jsonify({"status": "error", "message": f"未找到报表: {report_name}"}), 404

        columns = list(report.columns)
        all_rows = report.rows or ()

        # Search filter
        search = (request.args.get("search") or "").strip().lower()
        filtered_rows = []
        for r in all_rows:
            if search:
                row_str = " ".join(str(v or "") for v in r.values).lower()
                if search not in row_str:
                    continue
            filtered_rows.append(r)

        # Sort
        sort_col = request.args.get("sort_col")
        sort_dir = request.args.get("sort_dir")
        if not sort_col:
            time_col = find_primary_time_column(columns)
            if time_col:
                sort_col = time_col
                sort_dir = sort_dir or "desc"
        if not sort_dir:
            sort_dir = "desc" if (sort_col and any(k in sort_col for k in ("时间", "日期", "月份", "effective_from", "business_date", "imported_at_utc"))) else "asc"
        sort_dir = sort_dir.lower()

        if sort_col and sort_col in columns:
            col_idx = columns.index(sort_col)
            is_desc = (sort_dir == "desc")
            try:
                filtered_rows.sort(
                    key=lambda r, idx=col_idx, desc=is_desc: parse_sort_key(
                        r.values[idx] if idx < len(r.values) else None, desc, r, 0
                    ),
                    reverse=is_desc,
                )
            except Exception as sort_err:
                logger.warning(f"Sort failed for {sort_col}: {sort_err}")

        total_rows = len(filtered_rows)
        page = max(1, request.args.get("page", 1, type=int))
        page_size = max(1, min(1000, request.args.get("page_size", 25, type=int)))
        total_pages = max(1, math.ceil(total_rows / page_size))
        start_idx = (page - 1) * page_size
        paged_rows = filtered_rows[start_idx : start_idx + page_size]

        # Format items as objects and rows as 2D cell arrays
        paged_items = []
        paged_arrays = []
        for r in paged_rows:
            item_dict = {}
            row_arr = []
            for idx, col in enumerate(columns):
                val = r.values[idx] if idx < len(r.values) else None
                s_val = serialize_val(val)
                item_dict[col] = s_val
                row_arr.append(s_val)
            item_dict["_meta"] = {k: serialize_val(v) for k, v in r.metadata.items()} if hasattr(r, "metadata") else {}
            paged_items.append(item_dict)
            paged_arrays.append(row_arr)

        # Calculate totals & summary_row
        totals = {}
        summary_row = None
        if hasattr(report, "totals") and getattr(report, "totals"):
            for idx, col in enumerate(columns):
                t_val = report.totals.values[idx] if idx < len(report.totals.values) else None
                if t_val is not None:
                    totals[col] = serialize_val(t_val)
            summary_row = [totals.get(col) for col in columns]

        return jsonify({
            "status": "ok",
            "name": report_name,
            "columns": columns,
            "rows": paged_arrays,
            "items": paged_items,
            "total_rows": total_rows,
            "total": total_rows,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "summary_row": summary_row,
            "totals": totals,
            "sort_col": sort_col,
            "sort_dir": sort_dir,
            "note": getattr(report, "note", ""),
            "snapshot_id": datetime.now().isoformat(),
        })
    except Exception as e:
        logger.exception(f"Report {report_name} query error")
        return jsonify({"status": "error", "message": str(e)}), 500


# ------------------------------------------------------------------------------
# 4. Standardized Trades History API (Fixes AC-14, DTO Contract)
# ------------------------------------------------------------------------------


@api_v1.route("/trades", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_trades_list():
    """Standardized Paginated Trades DTO fulfilling AC-14."""
    try:
        svc = get_trades_service()
        person_id, _ = get_current_user_scope()
        req_person_id = request.args.get("person_id", type=int)
        if person_id is None and req_person_id is not None:
            person_id = req_person_id

        page = max(1, request.args.get("page", 1, type=int))
        page_size = max(1, min(200, request.args.get("size", request.args.get("page_size", 25, type=int), type=int)))
        symbol = (request.args.get("symbol") or "").strip().upper() or None
        channel = (request.args.get("broker") or request.args.get("channel") or "").strip() or None
        side = (request.args.get("side") or "").strip().upper() or None
        search = (request.args.get("search") or "").strip() or None

        scope = get_user_query_scope(person_id=person_id)
        if search:
            scope = replace(scope, search=search)

        # Resolve symbol -> instrument_ids
        if symbol:
            with sqlite3.connect(DATABASE_PATH) as conn:
                sym_rows = conn.execute("SELECT id FROM instruments WHERE symbol = ? OR symbol LIKE ?", (symbol, f"{symbol}.%")).fetchall()
                if sym_rows:
                    scope = replace(scope, instrument_ids=tuple(r[0] for r in sym_rows))
                else:
                    scope = replace(scope, instrument_ids=(-99999,))

        # Resolve channel/broker -> account_ids
        if channel:
            with sqlite3.connect(DATABASE_PATH) as conn:
                acc_rows = conn.execute("SELECT id FROM broker_accounts WHERE broker_code = ? OR display_name = ?", (channel, channel)).fetchall()
                if acc_rows:
                    scope = replace(scope, account_ids=tuple(r[0] for r in acc_rows))
                else:
                    scope = replace(scope, account_ids=(-99999,))

        # Map side
        trade_filters = None
        if side:
            side_map = {"买入": "BUY", "卖出": "SELL", "BUY": "BUY", "SELL": "SELL", "转入": "TRANSFER_IN", "转出": "TRANSFER_OUT"}
            db_side = side_map.get(side, side)
            trade_filters = TradeFilters(side=db_side)

        # Sort mapping
        trades_sort_map = {
            "时间": 0, "book_time": 0, "trade_date": 0,
            "券商": 1, "broker_code": 1, "broker": 1,
            "分类": 2, "category": 2,
            "标的": 3, "symbol": 3,
            "方向": 4, "side": 4,
            "数量": 5, "quantity_e8": 5, "quantity": 5,
            "价格": 6, "price_e8": 6, "price": 6,
            "金额": 7, "amount_e8": 7, "amount": 7,
            "操作类型": 12, "kind": 12,
            "对手方": 13, "counterparty": 13,
            "订单号": 14, "order_id": 14,
        }
        sort_col = request.args.get("sort_col") or "时间"
        sort_dir = (request.args.get("sort_dir") or "desc").lower()
        sort_column_idx = trades_sort_map.get(sort_col, 0)
        descending = (sort_dir != "asc")

        page_0 = max(0, page - 1)
        page_obj = svc.get_trades(
            scope,
            page=page_0,
            size=page_size,
            sort_column=sort_column_idx,
            descending=descending,
            filters=trade_filters,
        )

        normalized_items = []
        for r in page_obj.rows:
            meta = r.metadata if hasattr(r, "metadata") else {}
            vals = r.values if hasattr(r, "values") else ()
            trade_obj = {
                "id": getattr(r, "record_id", meta.get("id")),
                "record_id": getattr(r, "record_id", meta.get("id")),
                "trade_date": vals[0] if len(vals) > 0 else meta.get("book_time"),
                "broker": vals[1] if len(vals) > 1 else meta.get("broker_code"),
                "category": vals[2] if len(vals) > 2 else meta.get("category"),
                "symbol": vals[3] if len(vals) > 3 else meta.get("symbol"),
                "side": vals[4] if len(vals) > 4 else meta.get("side"),
                "current_price": serialize_val(meta.get("current_price")),
                "price": serialize_val(vals[6]) if len(vals) > 6 else None,
                "quantity": serialize_val(vals[5]) if len(vals) > 5 else None,
                "amount": serialize_val(vals[7]) if len(vals) > 7 else None,
                "tag": vals[8] if len(vals) > 8 else None,
                "post_quantity": serialize_val(vals[9]) if len(vals) > 9 else None,
                "post_net": serialize_val(vals[10]) if len(vals) > 10 else None,
                "post_cost": serialize_val(vals[11]) if len(vals) > 11 else None,
                "kind": vals[12] if len(vals) > 12 else meta.get("kind"),
                "order_id": vals[14] if len(vals) > 14 else meta.get("order_id"),
                "source": vals[15] if len(vals) > 15 else meta.get("source_path"),
                "person_name": meta.get("person_name") or "—",
            }
            normalized_items.append(trade_obj)

        total_rows = page_obj.total
        total_pages = max(1, math.ceil(total_rows / page_size))

        return jsonify({
            "status": "ok",
            "trades": normalized_items,
            "items": normalized_items,
            "columns": [
                "时间", "券商", "分类", "标的", "方向", "当前价", "价格", "数量", "金额",
                "标记", "持仓", "净投入", "成本", "操作类型", "对手方", "订单号", "来源"
            ],
            "total": total_rows,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "sort_col": sort_col,
            "sort_dir": "desc" if descending else "asc",
            "pagination": {
                "page": page,
                "page_size": page_size,
                "size": page_size,
                "total": total_rows,
                "total_pages": total_pages,
            },
            "stats": page_obj.stats if hasattr(page_obj, "stats") else {},
            "snapshot_id": datetime.now().isoformat(),
        })
    except Exception as e:
        logger.exception("Trades retrieval error")
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route("/trades/detail", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_trade_detail():
    """Retrieve full audit provenance for a specific trade record."""
    try:
        trade_id = request.args.get("trade_id", type=int)
        if not trade_id:
            return jsonify({"status": "error", "message": "Missing trade_id parameter"}), 400

        ctx: AuthContext = getattr(g, "auth_context", None)
        if ctx and not ctx.is_lan_viewer() and not ctx.is_admin() and ctx.allowed_person_ids is not None:
            with sqlite3.connect(DATABASE_PATH) as conn:
                placeholders = ",".join("?" * len(ctx.allowed_person_ids))
                has_access = conn.execute(
                    f"SELECT 1 FROM person_operations WHERE source_record_id = ? AND person_id IN ({placeholders}) LIMIT 1",
                    [trade_id, *ctx.allowed_person_ids],
                ).fetchone()
                if not has_access:
                    record_audit_event("TRADE_DETAIL_ACCESS_DENIED", ctx.username, ctx.access_mode, request.remote_addr, "FORBIDDEN", {"trade_id": trade_id})
                    return jsonify({"status": "error", "message": "权限不足：无权访问该交易来源记录"}), 403

        svc = get_trades_service()
        provenance = svc.get_trade_provenance(trade_id, sensitive=False)
        return jsonify({
            "status": "ok",
            "trade_id": trade_id,
            "provenance": provenance if isinstance(provenance, dict) else (provenance.to_dict() if hasattr(provenance, "to_dict") else {}),
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


# ------------------------------------------------------------------------------
# 5. Multi-person & Broker Attribution Endpoints (Fixes AC-15, AC-17)
# ------------------------------------------------------------------------------


@api_v1.route("/people", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_people_assets():
    """Retrieve multi-person attribution, person assets breakdown and horizontal bar chart data."""
    try:
        svc = get_analytics_service()
        scope = get_user_query_scope()
        res = svc.calculate_people(scope)

        people_list = []
        for person_id, name, book in res.persons:
            metric_map = {m.name: m.value for m in getattr(book, "metrics", ())}
            total_asset = serialize_val(metric_map.get("当前总资产"))
            total_profit = serialize_val(metric_map.get("全时期总盈亏"))
            p_rate = metric_map.get("全时期收益率")
            profit_rate = f"{float(p_rate) * 100:.2f}%" if p_rate is not None else "—"

            # Stock and cash
            stock_v = Decimal("0")
            if "当前持仓" in book.reports:
                for r in book.reports["当前持仓"].rows:
                    stock_v += r.values[5] or Decimal("0")

            people_list.append({
                "person_id": person_id,
                "name": name,
                "total_asset": total_asset,
                "total_profit": total_profit,
                "profit_rate": profit_rate,
                "cash": serialize_val(Decimal(str(total_asset or "0")) - stock_v),
                "stock_value": serialize_val(stock_v),
            })

        ctx: AuthContext = getattr(g, "auth_context", None)
        if ctx and not ctx.is_lan_viewer() and not ctx.is_admin() and ctx.allowed_person_ids is not None:
            people_list = [p for p in people_list if p["person_id"] in ctx.allowed_person_ids]

        return jsonify({"status": "ok", "people": people_list, "count": len(people_list)})
    except Exception as e:
        logger.exception("People assets error")
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route("/brokers", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_brokers_channels():
    """Retrieve broker channels overview, channel cash balances and account distribution."""
    try:
        svc = get_analytics_service()
        scope = get_user_query_scope()
        res = svc.calculate(scope)

        rep = res.reports.get("渠道汇总")
        channels = []
        if rep:
            for r in rep.rows:
                c_asset = r.values[1] or Decimal("0")
                c_cash = r.values[12]
                channels.append({
                    "channel": r.values[0],
                    "total_asset": serialize_val(c_asset),
                    "cash": serialize_val(c_cash),
                    "stock_value": serialize_val(c_asset - (c_cash or Decimal("0"))),
                })

        return jsonify({"status": "ok", "channels": channels, "count": len(channels)})
    except Exception as e:
        logger.exception("Brokers channel error")
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route("/brokers/people", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_broker_people():
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo('Asia/Shanghai')).date()
    try:
        selected = date.fromisoformat(request.args.get('as_of') or today.isoformat())
        if selected > today:
            raise ValueError('future date')
    except ValueError:
        return jsonify(status='error', message='请选择有效的截止日期，不能晚于今天。'), 400
    try:
        return jsonify(get_today_service().people_snapshot(
            get_user_query_scope(as_of=selected), enabled=request.args.get('live', '1') != '0'))
    except Exception:
        logger.exception('Broker people P/L unavailable')
        return jsonify(status='error', message='人员盈亏读取失败，请稍后重试。'), 503


@api_v1.route("/ownership", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_stock_ownership():
    """Retrieve stock ownership penetration across persons (AC-16)."""
    from portfolio.web.security.ownership_access import can_view_ownership, denied
    if not can_view_ownership():return denied()
    try:
        from zoneinfo import ZoneInfo

        from portfolio.db.connection import readonly_connection
        from portfolio.db.repositories.analytics import instrument_catalog
        from portfolio.domain.live_quotes import UTC
        from portfolio.domain.models import QueryScope
        from portfolio.services.ownership_analysis import analyze, export_csv
        from portfolio.services.web_today import exact_json
        today=datetime.now(UTC).astimezone(ZoneInfo('Asia/Shanghai')).date()
        cutoff=date.fromisoformat(request.args.get('as_of') or today.isoformat())
        if cutoff>today:raise ValueError('统计截止日期不能晚于今天。')
        # This page intentionally authorizes all historical owners, independently
        # of the global/person scope used by every other endpoint.
        scope=QueryScope(cutoff,person_ids=None,include_disabled=True,start_date=None)
        bundle=get_analytics_service().calculate_people(scope)
        with readonly_connection(DATABASE_PATH) as connection:instruments=instrument_catalog(connection)
        now=datetime.now(UTC)
        status,session,quotes=get_today_service().quote_snapshot(bundle.aggregate,instruments,True,now)
        identifier=request.args.get('instrument_id',type=int)
        if request.args.get('instrument_id') and identifier is None:raise ValueError('股票标识无效，请重新选择。')
        holding_status=request.args.get('holding_status','holding')
        data=analyze(bundle,identifier,instruments,quotes,session,now,request.args.get('person_search',''),status=holding_status)
        data['quote_status']=status
        status_label={'holding':'持仓中','closed':'已清仓','all':'全部'}.get(holding_status,'持仓中')
        data['source']=dict(path=str(DATABASE_PATH),as_of=str(cutoff),scope=f'{status_label} · 全部历史人员／全部渠道')
        if request.args.get('export')=='csv':
            from flask import Response
            return Response(export_csv(data).encode('utf-8-sig'),mimetype='text/csv; charset=utf-8',
                            headers={'Content-Disposition':'attachment; filename="ownership-cost.csv"'})
        return jsonify(exact_json(dict(status='ok',**data)))
    except ValueError as exc:return jsonify(status='error',message=str(exc)),400
    except Exception:
        logger.exception('Ownership analysis failed')
        return jsonify(status='error',message='股票归属与成本数据读取失败，请检查数据源或稍后刷新。'),503


# ------------------------------------------------------------------------------
# 6. Earnings Calendar (AC-18)
# ------------------------------------------------------------------------------


@api_v1.route("/earnings-calendar", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_earnings_calendar():
    """Retrieve portfolio holding earnings calendar, month navigation, status and estimates."""
    try:
        year = request.args.get("year", date.today().year, type=int)
        month = request.args.get("month", date.today().month, type=int)

        svc = get_earnings_service()
        a_svc = get_analytics_service()
        from portfolio.db.connection import readonly_connection
        from portfolio.db.repositories.analytics import instrument_catalog
        from portfolio.services.earnings_service import (
            holding_targets,
            load_followed_companies,
            reconciled_events,
            release_status,
        )

        scope = asset_filter_scope(a_svc, get_user_query_scope())
        res = a_svc.calculate(scope)
        with readonly_connection(a_svc.path) as connection:
            targets = holding_targets(res, instrument_catalog(connection), {}, followed=load_followed_companies())

        target_symbols = {target for target, _ in targets.values()}
        events_data = []
        try:
            cached_events = svc.get_cached(a_svc.path, year, month, ("US",), max_age_seconds=None)
            raw_list = cached_events.events if cached_events else []
            merged_events = reconciled_events(raw_list, year=year, month=month)
            for ev in merged_events:
                if ev.symbol not in target_symbols and not getattr(ev, "is_macro", False):
                    continue
                events_data.append({
                    "symbol": ev.symbol if hasattr(ev, "symbol") else getattr(ev, "ticker", ""),
                    "company_name": getattr(ev, "name", ""),
                    "date": serialize_val(ev.day),
                    "market_session": ev.time_label,
                    "beijing_time": getattr(ev, "beijing", ""),
                    "is_macro": bool(getattr(ev, "is_macro", False)),
                    "rating": getattr(ev, "rating", ""),
                    "expectations": getattr(ev, "expectations", ""),
                    "highlights": getattr(ev, "highlights", ""),
                    "estimated_eps": serialize_val(getattr(ev, "estimate_eps", None)),
                    "actual_eps": serialize_val(getattr(ev, "actual_eps", None)),
                    "status": release_status(ev),
                })
        except Exception as e:
            logger.warning(f"Earnings cache query warning: {e}")

        # Real data only: no fake EPS data generation
        sort_col = request.args.get("sort_col") or "披露日期"
        sort_dir = (request.args.get("sort_dir") or "desc").lower()
        is_desc = (sort_dir != "asc")
        events_data.sort(key=lambda ev: ev.get("date") or "", reverse=is_desc)

        return jsonify({
            "status": "ok",
            "year": year,
            "month": month,
            "events": events_data,
            "calendar": events_data,
            "items": events_data,
            "count": len(events_data),
            "sort_col": sort_col,
            "sort_dir": "desc" if is_desc else "asc",
        })
    except Exception as e:
        logger.exception("Earnings calendar error")
        return jsonify({"status": "error", "message": str(e)}), 500


# ------------------------------------------------------------------------------
# 7. Visual Charts (All 27 Desktop Charts, Top Days/Months, Ranking)
# ------------------------------------------------------------------------------


@api_v1.route("/charts", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_charts_all():
    """Retrieve full 27 charts definitions, data points and options."""
    try:
        svc = get_analytics_service()
        scope = get_user_query_scope()
        res = svc.calculate(scope)
        charts_list = build_charts(res)

        serialized_charts = []
        for c in charts_list:
            serialized_series = []
            for s in c.series:
                serialized_series.append({
                    "name": s.name,
                    "points": [[str(k), float(v) if v is not None else None] for k, v in s.points],
                })
            extra_serialized = {}
            if getattr(c, "extra", None):
                for ek, ev in c.extra.items():
                    if isinstance(ev, dict):
                        extra_serialized[ek] = {str(k): float(v) if v is not None else None for k, v in ev.items()}
                    elif isinstance(ev, (int, float, str, bool)) or ev is None:
                        extra_serialized[ek] = ev
            serialized_charts.append({
                "id": c.id,
                "title": c.title,
                "kind": c.kind,
                "note": c.note,
                "ratio": getattr(c, "ratio", False),
                "link": getattr(c, "link", ""),
                "series": serialized_series,
                "extra": extra_serialized,
            })

        return jsonify({"status": "ok", "charts": serialized_charts, "count": len(serialized_charts)})
    except Exception as e:
        logger.exception("Charts error")
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route("/charts/portfolio_trend", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_portfolio_trend():
    from portfolio.db.connection import readonly_connection
    from portfolio.services.portfolio_trend import build_portfolio_trend

    try:
        service = get_analytics_service()
        scope = get_user_query_scope()
        broker = request.args.get("broker", "").strip()
        if broker:
            with readonly_connection(service.path) as connection:
                accounts = connection.execute(
                    "SELECT id FROM broker_accounts WHERE broker_code = ? OR display_name = ?",
                    (broker, broker),
                ).fetchall()
            scope = replace(scope, account_ids=tuple(row[0] for row in accounts) or (-99999,))
        data = build_portfolio_trend(service.calculate(scope))
        data["charts"] = [
            {key: getattr(chart, key) for key in ("id", "title", "kind", "note", "ratio")}
            | {"series": [{"name": series.name, "points": series.points} for series in chart.series]}
            for chart in data["charts"]
        ]
        return jsonify(status="ok", **data)
    except Exception:
        logger.exception("Portfolio trend query failed")
        return jsonify(status="error", message="走势图查询失败，请刷新后重试。"), 500


@api_v1.route("/charts/top_days", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_charts_top_days():
    """Return top profitable and top losing days ranking."""
    try:
        svc = get_analytics_service()
        scope = get_user_query_scope()
        res = svc.calculate(scope)

        count = max(1, min(50, request.args.get("count", 10, type=int)))
        daily_rep = res.reports.get("每日持仓收益")

        day_sum = defaultdict(Decimal)
        if daily_rep:
            for r in daily_rep.rows:
                d = r.values[0]
                p = r.values[19] if len(r.values) > 19 else None
                if p is not None:
                    day_sum[d] += Decimal(str(p))

        day_points = [(k, float(v)) for k, v in day_sum.items()]
        best_days = sorted(day_points, key=lambda x: x[1], reverse=True)[:count]
        worst_days = sorted(day_points, key=lambda x: x[1])[:count]

        return jsonify({
            "status": "ok",
            "best_days": best_days,
            "worst_days": worst_days,
            "count": count,
        })
    except Exception as e:
        logger.exception("Top days error")
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route("/charts/top_months", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_charts_top_months():
    """Return top profitable and top losing months ranking."""
    try:
        svc = get_analytics_service()
        scope = get_user_query_scope()
        res = svc.calculate(scope)

        count = max(1, min(50, request.args.get("count", 10, type=int)))
        monthly_rep = res.reports.get("每月持仓收益")

        m_sum = defaultdict(Decimal)
        if monthly_rep:
            for r in monthly_rep.rows:
                m = r.values[0]
                p = r.values[20] if len(r.values) > 20 else None
                if p is not None:
                    m_sum[m] += Decimal(str(p))

        month_points = [(k, float(v)) for k, v in m_sum.items()]
        best_months = sorted(month_points, key=lambda x: x[1], reverse=True)[:count]
        worst_months = sorted(month_points, key=lambda x: x[1])[:count]

        return jsonify({
            "status": "ok",
            "best_months": best_months,
            "worst_months": worst_months,
            "count": count,
        })
    except Exception as e:
        logger.exception("Top months error")
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route("/charts/ranking", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_charts_ranking():
    """Return profit leaderboard across tickers / brokers / persons."""
    try:
        svc = get_analytics_service()
        scope = get_user_query_scope()
        res = svc.calculate(scope)
        charts_list = build_charts(res)

        order = request.args.get("order", "profit")
        ranking_chart = None
        for c in charts_list:
            if c.id == 17:
                ranking_chart = rank_chart(c, order=order)
                break

        points = []
        if ranking_chart and ranking_chart.series:
            points = [[k, float(v) if v is not None else 0.0] for k, v in ranking_chart.series[0].points]

        return jsonify({"status": "ok", "order": order, "points": points, "count": len(points)})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


# ------------------------------------------------------------------------------
# 8. Monitoring Center: Watchlist, Rules CRUD & Alerts (Fixes AC-23 ~ AC-28)
# ------------------------------------------------------------------------------


@api_v1.route("/monitoring/watchlist", methods=["GET"])
@require_capability(CAP_VIEW_MARKET)
def api_monitoring_watchlist():
    """Retrieve monitored symbols, live quotes, and technical indicators."""
    from portfolio.services.monitor_service import key_for, observation_sources

    store = get_monitor_store()
    try:
        scope = get_user_query_scope()
        path = str(get_analytics_service().path)
        symbols = {source["analysis_symbol"] for source in observation_sources(path, scope)}
        manual = set()
        starred_set = store.starred_symbols() if store else set()
        market = {}
        metrics = {}
        if store:
            with store.connect() as db:
                for target in db.execute(
                    """SELECT scope_key, analysis_symbol, source_type FROM watch_targets
                       WHERE archive_state='HELD' AND (scope_key=? OR (scope_key='PORTFOLIO' AND source_type='MANUAL'))""",
                    (key_for(path, scope),),
                ):
                    symbols.add(target["analysis_symbol"])
                    if target["scope_key"] == "PORTFOLIO":
                        manual.add(target["analysis_symbol"])
                ordered = sorted(symbols)
                for start in range(0, len(ordered), 400):
                    chunk = ordered[start:start + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    for symbol, payload in db.execute(
                        f"SELECT analysis_symbol,payload FROM market_state WHERE analysis_symbol IN ({placeholders})", chunk
                    ):
                        market[symbol] = json.loads(payload)
                    for symbol, payload in db.execute(
                        f"SELECT analysis_symbol,payload FROM indicator_cache WHERE basis=? AND analysis_symbol IN ({placeholders})",
                        (BASIS, *chunk),
                    ):
                        metrics[symbol] = json.loads(payload)
                    missing_date_syms = [s for s in chunk if not (metrics.get(s) or {}).get("AVAILABLE_HIGH_DATE")]
                    if missing_date_syms:
                        m_ph = ",".join("?" for _ in missing_date_syms)
                        bars_by_sym = {}
                        for b_sym, b_date, b_payload in db.execute(
                            f"SELECT analysis_symbol, bar_date, payload FROM daily_bars WHERE basis=? AND analysis_symbol IN ({m_ph})",
                            (BASIS, *missing_date_syms),
                        ):
                            bp = json.loads(b_payload)
                            bars_by_sym.setdefault(b_sym, []).append({"day": b_date, "high": bp.get("high")})
                    else:
                        bars_by_sym = {}

        from portfolio.domain.technical_indicators import compute_ath_stats

        result = []
        for sym in sorted(symbols):
            ms = market.get(sym, {})
            m = metrics.get(sym, {})
            quote = ms.get("quote", {})
            price = quote.get("price")
            prev_close = quote.get("prev_close")
            change_pct = "—"
            if price and prev_close:
                try:
                    p_f = float(price)
                    pc_f = float(prev_close)
                    change_pct = f"{((p_f - pc_f) / pc_f) * 100:+.2f}%"
                except Exception:
                    pass

            eff_high, dd_dec, ath_date, ath_days = compute_ath_stats(
                bars_by_sym.get(sym) if "bars_by_sym" in locals() else None, m, price
            )
            eff_high_f = float(eff_high) if eff_high is not None else None
            drawdown_pct = float(dd_dec) if dd_dec is not None else None

            def _web_dev(n: int):
                ma_raw = m.get(f"MA{n}")
                if price not in (None, "—") and ma_raw is not None:
                    try:
                        p_f = float(price)
                        ma_f = float(ma_raw)
                        if ma_f > 0:
                            return ((p_f / ma_f) - 1.0) * 100.0
                    except Exception:
                        pass
                raw_d = m.get(f"DEV{n}")
                return float(raw_d) if raw_d is not None else None

            clean_sym = sym.removesuffix(".US")
            result.append({
                "symbol": clean_sym,
                "full_symbol": sym,
                "manual": sym in manual,
                "starred": sym in starred_set,
                "price": price or "—",
                "change": change_pct,
                "day": ms.get("bar_date", "—"),
                "ath_high": eff_high_f,
                "drawdown_pct": drawdown_pct,
                "ath_date": ath_date,
                "ath_days": ath_days,
                "ma5": m.get("MA5"),
                "ma10": m.get("MA10"),
                "ma20": m.get("MA20"),
                "ma50": m.get("MA50"),
                "ma200": m.get("MA200"),
                "ma250": m.get("MA250"),
                "dev20": _web_dev(20),
                "dev50": _web_dev(50),
                "dev200": _web_dev(200),
                "dev250": _web_dev(250),
                "rsi": m.get("RSI14"),
                "trend_short": m.get("SHORT", "—"),
                "trend_medium": m.get("MEDIUM", "—"),
                "trend_long": m.get("LONG", "—"),
                "cross": m.get("CROSS", "—"),
            })
        return jsonify({"status": "ok", "items": result, "count": len(result)})
    except Exception as e:
        logger.exception("Monitoring watchlist error")
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route("/monitoring/watchlist/add", methods=["POST"])
@require_capability(CAP_MANAGE_RULES)
def api_monitoring_watchlist_add():
    """Add a stock symbol to manual watchlist."""
    from portfolio.services.monitor_service import manual_symbols
    from portfolio.web.app import get_monitor_store as open_monitor_store

    data = request.get_json(silent=True) or {}
    text = data.get("symbol") if isinstance(data, dict) else None
    if not isinstance(text, str):
        return jsonify(status="error", message="请输入股票代码。"), 400
    try:
        symbols = manual_symbols(text)
    except ValueError as error:
        return jsonify(status="error", message=str(error)), 400

    store = open_monitor_store(create=True)
    if not store:
        return jsonify(status="error", message="监控数据库未配置"), 404
    store.add_manual_targets("PORTFOLIO", symbols)
    return jsonify(status="ok", message=f"已添加 {len(symbols)} 个自选标的")


@api_v1.route("/monitoring/watchlist/delete", methods=["POST"])
@require_capability(CAP_MANAGE_RULES)
def api_monitoring_watchlist_delete():
    """Remove a symbol from manual watchlist."""
    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    from portfolio.services.monitor_mapping import normalize

    data = request.get_json(silent=True) or {}
    text = data.get("symbol") if isinstance(data, dict) else None
    if not isinstance(text, str):
        return jsonify(status="error", message="请输入股票代码。"), 400
    try:
        symbol = normalize(text, "US")
    except ValueError as error:
        return jsonify(status="error", message=str(error)), 400
    if not store.remove_manual_target("PORTFOLIO", symbol):
        return jsonify(status="error", message="该标的不在手动自选列表中。"), 404
    return jsonify(status="ok", message=f"标的 {symbol} 已移除手动自选")


@api_v1.route("/monitoring/watchlist/star", methods=["POST"])
@require_capability(CAP_MANAGE_RULES)
def api_monitoring_watchlist_star():
    """Toggle focus star on a watch symbol."""
    from portfolio.services.monitor_mapping import normalize
    from portfolio.web.app import get_monitor_store as open_monitor_store

    store = open_monitor_store(create=True)
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404
    data = request.get_json(silent=True) or {}
    text = data.get("symbol") if isinstance(data, dict) else None
    if not isinstance(text, str) or not text.strip():
        return jsonify(status="error", message="请输入股票代码。"), 400
    try:
        symbol = normalize(text, "US")
    except ValueError as error:
        return jsonify(status="error", message=str(error)), 400
    starred = bool(data.get("starred"))
    new_state = store.set_starred(symbol, starred)
    return jsonify(status="ok", symbol=symbol, starred=new_state)


@api_v1.route("/monitoring/rules", methods=["GET"])
@require_capability(CAP_VIEW_MARKET)
def api_monitoring_rules_list():
    """Retrieve all configured alert rules with status."""
    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    rules = store.get_rules()
    serialized = []
    for r in rules:
        sym = getattr(r, "analysis_symbol", None) or getattr(r, "monitored_symbol", None) or getattr(r, "symbol", "")
        rule_name = getattr(r, "name", "") or getattr(r, "rule_name", "")
        sound = getattr(r, "sound_name", "Glass")
        channels = getattr(r, "notification_channels", "in_app,desktop")
        serialized.append({
            "id": r.rule_id,
            "rule_id": r.rule_id,
            "symbol": sym.removesuffix(".US") if sym else "",
            "full_symbol": sym,
            "name": rule_name,
            "rule_name": rule_name,
            "rule_type": r.rule_type,
            "expression": r.expression if isinstance(r.expression, (dict, list)) else str(r.expression),
            "enabled": bool(r.enabled),
            "sound": sound,
            "sound_name": sound,
            "channels": channels,
            "notification_channels": channels,
            "created_at": getattr(r, "created_at", ""),
        })
    return jsonify({"status": "ok", "rules": serialized, "items": serialized, "count": len(serialized)})


@api_v1.route("/monitoring/rules/save", methods=["POST"])
@require_capability(CAP_MANAGE_RULES)
def api_monitoring_rule_save():
    """Create or update an alert monitoring rule (Full CRUD support, AC-24)."""
    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    data = request.get_json(silent=True) or {}
    symbol = (data.get("symbol") or "").strip().upper()
    if not symbol:
        return jsonify({"status": "error", "message": "缺少标的代码"}), 400

    target_sym = symbol if symbol.endswith(".US") else f"{symbol}.US"
    rule_id = data.get("rule_id") or data.get("id") or f"rule_{int(datetime.now().timestamp() * 1000)}"

    expr = data.get("expression")
    if not isinstance(expr, dict):
        expr = {"threshold": data.get("threshold", 100), "op": ">="}

    rule = MonitorRule(
        rule_id=rule_id,
        scope_key="PORTFOLIO",
        analysis_symbol=target_sym,
        monitored_symbol=target_sym,
        name=data.get("rule_name") or data.get("name") or f"{symbol.removesuffix('.US')} 价格监控",
        rule_type=data.get("rule_type", "PRICE"),
        expression=expr,
        notification_channels=data.get("channels") or data.get("notification_channels") or "in_app,desktop",
        sound_name=data.get("sound") or data.get("sound_name") or "Glass",
        enabled=bool(data.get("enabled", False)),
        created_at=datetime.now().isoformat(),
        updated_at=datetime.now().isoformat(),
    )

    if data.get("is_new", False) or not store.get_rule(rule_id):
        store.add_rule(rule)
    else:
        store.update_rule(rule)

    record_audit_event("RULE_SAVE", g.auth_context.username, g.auth_context.access_mode, request.remote_addr, "SAVED", {"rule_id": rule_id})
    return jsonify({"status": "ok", "message": "规则已成功保存", "rule_id": rule_id})


@api_v1.route("/monitoring/rules/delete", methods=["POST"])
@require_capability(CAP_MANAGE_RULES)
def api_monitoring_rule_delete():
    """Delete a monitoring rule."""
    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    data = request.get_json(silent=True) or {}
    rule_id = data.get("rule_id") or data.get("id")
    if not rule_id:
        return jsonify({"status": "error", "message": "缺少 rule_id"}), 400

    store.delete_rule(rule_id)
    return jsonify({"status": "ok", "message": "规则已成功删除", "rule_id": rule_id})


@api_v1.route("/monitoring/rules/<rule_id>/toggle", methods=["POST"])
@require_capability(CAP_MANAGE_RULES)
def api_monitoring_rule_toggle(rule_id: str):
    """Toggle enabled status of an alert rule."""
    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    rule = store.get_rule(rule_id)
    if not rule:
        return jsonify({"status": "error", "message": "未找到规则"}), 404

    new_enabled = not bool(rule.enabled)
    store.set_rule_enabled(rule_id, new_enabled)
    return jsonify({"status": "ok", "enabled": new_enabled, "message": "规则状态已更新"})


@api_v1.route("/monitoring/rules/batch_toggle", methods=["POST"])
@require_capability(CAP_MANAGE_RULES)
def api_monitoring_rules_batch_toggle():
    """Batch enable or disable multiple rules."""
    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    data = request.get_json(silent=True) or {}
    rule_ids = data.get("rule_ids", [])
    enabled = bool(data.get("enabled", True))

    updated_count = store.batch_set_enabled(rule_ids, enabled)
    return jsonify({"status": "ok", "updated_count": updated_count, "enabled": enabled})


@api_v1.route("/monitoring/alerts", methods=["GET"])
@require_capability(CAP_VIEW_MARKET)
def api_monitoring_alerts_list():
    """Retrieve triggered alert history events."""
    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    events = store.get_alert_events(limit=500)
    sort_col = request.args.get("sort_col") or "触发时间"
    sort_dir = (request.args.get("sort_dir") or "desc").lower()
    is_desc = (sort_dir != "asc")
    events.sort(key=lambda e: getattr(e, "detected_at", "") or getattr(e, "created_at", "") or "", reverse=is_desc)

    serialized = []
    for e in events:
        serialized.append({
            "event_id": getattr(e, "event_id", None) or getattr(e, "id", None),
            "rule_id": getattr(e, "rule_id", None),
            "symbol": getattr(e, "symbol", "").removesuffix(".US"),
            "rule_name": getattr(e, "rule_name", ""),
            "message": getattr(e, "message", ""),
            "trigger_price": serialize_val(getattr(e, "trigger_price", None)),
            "channel": getattr(e, "channel", "in_app"),
            "status": getattr(e, "status", "unread"),
            "created_at": serialize_val(getattr(e, "created_at", None)),
            "detected_at": serialize_val(getattr(e, "detected_at", None)),
        })
    return jsonify({
        "status": "ok",
        "items": serialized,
        "count": len(serialized),
        "sort_col": sort_col,
        "sort_dir": "desc" if is_desc else "asc",
    })


@api_v1.route("/monitoring/alerts/read", methods=["POST"])
@require_capability(CAP_MANAGE_RULES)
def api_monitoring_alerts_read():
    """Mark alerts as read."""
    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    data = request.get_json(silent=True) or {}
    event_ids = data.get("event_ids")
    count = store.mark_events_read(event_ids)
    return jsonify({"status": "ok", "marked_count": count})


@api_v1.route("/monitoring/alerts/clear", methods=["POST"])
@require_capability(CAP_MANAGE_RULES)
def api_monitoring_alerts_clear():
    """Clear all alert events history."""
    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    count = store.clear_alert_events()
    return jsonify({"status": "ok", "cleared_count": count, "message": "告警历史已清空"})


@api_v1.route("/monitoring/kline", methods=["GET"])
@require_capability(CAP_VIEW_MARKET)
def api_monitoring_kline():
    """Return historical K-line bars and calculated technical indicator overlays."""
    symbol = request.args.get("symbol", "").strip().upper()
    if not symbol:
        return jsonify({"status": "error", "message": "缺少股票代码 symbol"}), 400

    store = get_monitor_store()
    if not store:
        return jsonify({"status": "error", "message": "监控数据库未配置"}), 404

    try:
        target_sym = symbol if symbol.endswith(".US") else f"{symbol}.US"
        bars_objs = store.bars(target_sym) or store.bars(symbol)
        if not bars_objs:
            return jsonify({
                "status": "ok",
                "symbol": symbol,
                "dates": [],
                "ohlcv": [],
                "candles": [],
                "volumes": [],
                "bars": [],
                "ma": {},
                "macd": {},
                "rsi": [],
                "technicals": {},
                "message": f"暂无标的 {symbol} 的历史 K 线数据",
            })

        s = series(bars_objs)
        t_pair = technicals(bars_objs)
        tech_dict = t_pair[0] if isinstance(t_pair, tuple) else t_pair

        def to_float(val):
            if val is None:
                return None
            try:
                return float(val)
            except Exception:
                return str(val)

        dates = [b.day.isoformat() for b in bars_objs]
        ohlcv = [
            [to_float(b.open), to_float(b.close), to_float(b.low), to_float(b.high), to_float(b.volume or 0)]
            for b in bars_objs
        ]
        volumes = [to_float(b.volume or 0) for b in bars_objs]
        latest_close = to_float(bars_objs[-1].close) if bars_objs else 0.0

        ma = {
            "ma5": [to_float(v) for v in s.get("MA5", [])],
            "ma10": [to_float(v) for v in s.get("MA10", [])],
            "ma20": [to_float(v) for v in s.get("MA20", [])],
            "ma50": [to_float(v) for v in s.get("MA50", [])],
            "ma200": [to_float(v) for v in s.get("MA200", [])],
        }

        macd = {
            "dif": [to_float(v) for v in s.get("DIF", [])],
            "dea": [to_float(v) for v in s.get("DEA", [])],
            "bar": [to_float(v) for v in s.get("MACD", [])],
        }

        rsi = [to_float(v) for v in s.get("RSI14", [])]
        technicals_clean = {k: to_float(v) for k, v in tech_dict.items()}

        bars_data = [
            {
                "date": b.day.isoformat(),
                "open": to_float(b.open),
                "high": to_float(b.high),
                "low": to_float(b.low),
                "close": to_float(b.close),
                "volume": to_float(b.volume),
            }
            for b in bars_objs
        ]

        return jsonify({
            "status": "ok",
            "symbol": symbol,
            "dates": dates,
            "ohlcv": ohlcv,
            "volumes": volumes,
            "latest_close": latest_close,
            "ma": ma,
            "macd": macd,
            "rsi": rsi,
            "technicals": technicals_clean,
            "bars": bars_data,
        })
    except Exception as e:
        logger.error(f"Error loading K-line for {symbol}: {e}", exc_info=True)
        return jsonify({"status": "error", "message": f"加载K线数据失败: {e}"}), 500


# ------------------------------------------------------------------------------
# 9. AI Assistant & Stock Analysis Endpoints (100% Shared with Desktop)
# ------------------------------------------------------------------------------


def get_ai_data_dir() -> Path:
    base_dir = Path.home() / "Library" / "Application Support" / "MoneyPortfolio"
    if not base_dir.exists():
        base_dir = Path.home() / ".money_portfolio"
    base_dir.mkdir(parents=True, exist_ok=True)
    return base_dir


def load_ai_sessions(filename: str) -> Dict[str, Any]:
    file_path = get_ai_data_dir() / filename
    if file_path.is_file():
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_ai_sessions(filename: str, data: Dict[str, Any]):
    file_path = get_ai_data_dir() / filename
    try:
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Failed to save AI sessions: {e}")


@api_v1.route("/ai/status", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_status():
    """Return local AI engine login/availability status and supported providers."""
    provider = normalize_ai_provider(request.args.get("provider"))
    force = str(request.args.get("force") or "").lower() in ("1", "true", "yes")
    providers = {
        name: AIService.check_login_status(force=force, provider=name)
        for name in SUPPORTED_AI_PROVIDERS
    }
    return jsonify({
        "status": "ok",
        "provider": provider,
        "ai_status": providers[provider],
        "providers": providers,
        "agy_model": AIService.get_agy_model(),
    })


@api_v1.route("/ai/agy/models", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_agy_models():
    """Return available Antigravity CLI (agy) models and currently selected model."""
    force = str(request.args.get("force") or "").lower() in ("1", "true", "yes")
    try:
        raw_models = AIService.list_agy_models(force=force)
    except Exception:
        raw_models = list(AGY_DEFAULT_MODELS)
    return jsonify({
        "status": "ok",
        "current_model": AIService.get_agy_model(),
        "models": [{"id": m_id, "label": m_label} for m_id, m_label in raw_models],
    })


@api_v1.route("/ai/agy/model", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_agy_model_save():
    """Persist user's selected Antigravity CLI (agy) model."""
    data = request.get_json(silent=True) or {}
    model = str(data.get("model") or "").strip()
    if not model:
        return jsonify({"status": "error", "message": "请选择有效的模型"}), 400
    AIService.save_agy_model(model)
    return jsonify({"status": "ok", "model": AIService.get_agy_model()})


@api_v1.route("/ai/google-api/config", methods=["GET", "POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_google_api_config():
    """Get (masked) or update Google API configuration and monthly budget guard."""
    if request.method == "GET":
        cfg = AIService.get_google_api_config()
        raw_key = cfg.get("api_key") or ""
        return jsonify({
            "status": "ok",
            "has_key": bool(raw_key),
            "masked_key": _mask_api_key(raw_key) if raw_key else "",
            "model": cfg.get("model") or DEFAULT_GOOGLE_API_MODEL,
            "monthly_budget_usd": str(cfg.get("monthly_budget_usd") or DEFAULT_GOOGLE_API_BUDGET_USD),
            "max_output_tokens": int(cfg.get("max_output_tokens") or DEFAULT_GOOGLE_API_MAX_OUTPUT_TOKENS),
            "source": cfg.get("source") or "",
            "usage": AIService.get_google_api_monthly_usage(),
            "preset_models": list(GOOGLE_API_MODELS),
        })

    data = request.get_json(silent=True) or {}
    existing = AIService.get_google_api_config()
    new_key = str(data.get("api_key") or "").strip()
    final_key = new_key or existing.get("api_key", "").strip()
    if not final_key:
        return jsonify({"status": "error", "message": "请输入有效的 Google API Key"}), 400
    model = str(data.get("model") or "").strip() or existing.get("model") or DEFAULT_GOOGLE_API_MODEL
    budget = data.get("monthly_budget_usd")
    max_tokens = data.get("max_output_tokens")
    AIService.save_google_api_config(
        api_key=final_key,
        model=model,
        monthly_budget_usd=budget,
        max_output_tokens=max_tokens,
    )
    updated_status = AIService.check_login_status(force=True, provider="google_api")
    return jsonify({
        "status": "ok",
        "has_key": True,
        "masked_key": _mask_api_key(final_key),
        "model": model,
        "ai_status": updated_status,
        "usage": AIService.get_google_api_monthly_usage(),
    })


@api_v1.route("/ai/google-api/models", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_google_api_models():
    """Fetch live available Gemini models for the provided or saved Google API key."""
    data = request.get_json(silent=True) or {}
    key = str(data.get("api_key") or "").strip() or None
    try:
        models = AIService.list_google_api_models(api_key=key)
        return jsonify({"status": "ok", "models": models})
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400


@api_v1.route("/ai/google-api/calibrate", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_google_api_calibrate():
    """Calibrate or reset current month's estimated Google API spend."""
    data = request.get_json(silent=True) or {}
    if "spent_usd" not in data:
        return jsonify({"status": "error", "message": "缺少 spent_usd 参数"}), 400
    usage = AIService.set_google_api_monthly_spent(data.get("spent_usd"))
    updated_status = AIService.check_login_status(force=True, provider="google_api")
    return jsonify({"status": "ok", "usage": usage, "ai_status": updated_status})


@api_v1.route("/ai/scope-options", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_scope_options():
    """Return available channels and tickers for AI filter controls."""
    person_id, _ = get_current_user_scope()
    channels: set[str] = set()
    tickers: set[str] = set()
    try:
        svc = get_analytics_service()
        res = svc.calculate(get_user_query_scope(person_id=person_id))
        person_assets = res.reports.get("人员资产") if getattr(res, "reports", None) else None
        if person_assets and person_assets.rows:
            for row in person_assets.rows:
                ch = str(row.values[1]).strip() if len(row.values) > 1 and row.values[1] else ""
                tk = str(row.values[2]).strip().upper() if len(row.values) > 2 and row.values[2] else ""
                if ch:
                    channels.add(ch)
                if tk:
                    tickers.add(tk)
    except Exception:
        pass
    return jsonify({
        "status": "ok",
        "channels": sorted(channels),
        "tickers": sorted(tickers),
    })


def _build_ai_chat_session_key(person_label: str, channel_label: str, symbol_label: str) -> str:
    """与桌面端 AIAssistantPage.current_session_key() 保持 1:1 一致的会话 Key 格式。"""
    p = (person_label or "全部人员").strip() or "全部人员"
    ch = (channel_label or "全部渠道").strip() or "全部渠道"
    sym = (symbol_label or "全部股票").strip().upper().removesuffix(".US")
    if sym in ("", "全部股票", "全部标的"):
        sym = "全部股票"
    return f"{p}___{ch}___{sym}"


def _legacy_ai_chat_session_keys(person_label: str, channel_label: str, symbol_label: str) -> tuple[str, ...]:
    """兼容旧版 Web 端写入的 `::` 与 `全部标的` 历史会话 Key，便于无损合并。"""
    p = (person_label or "全部人员").strip() or "全部人员"
    ch = (channel_label or "全部渠道").strip() or "全部渠道"
    sym = (symbol_label or "全部股票").strip().upper().removesuffix(".US")
    if sym in ("", "全部股票", "全部标的"):
        return (f"{p}::{ch}::全部标的", f"{p}::{ch}::全部股票")
    return (f"{p}::{ch}::{sym}",)


def _merge_legacy_chat_history(sessions: dict, canonical_key: str, legacy_keys: tuple[str, ...]) -> list[dict]:
    """合并标准 Key 与旧版 `::` Key 的消息，返回统一列表（并写回 sessions 内存字典）。"""
    merged = list(sessions.get(canonical_key) or [])
    changed = False
    for lk in legacy_keys:
        if lk != canonical_key and lk in sessions:
            legacy_msgs = sessions.pop(lk) or []
            if legacy_msgs:
                merged.extend(legacy_msgs)
                changed = True
    if changed:
        sessions[canonical_key] = merged[-100:]
    return merged


@api_v1.route("/ai/history", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_history():
    """Retrieve shared AI portfolio Q&A session history."""
    person_id, person_name = get_current_user_scope()
    requested_person = request.args.get("person", "全部人员")
    if person_name:
        requested_person = person_name
    channel = (request.args.get("channel") or "全部渠道").strip() or "全部渠道"
    symbol = (request.args.get("symbol") or "全部股票").strip() or "全部股票"

    session_key = _build_ai_chat_session_key(requested_person, channel, symbol)
    legacy_keys = _legacy_ai_chat_session_keys(requested_person, channel, symbol)
    sessions = load_ai_sessions("ai_chat_sessions.json")
    had_legacy = any(lk in sessions for lk in legacy_keys)
    history = _merge_legacy_chat_history(sessions, session_key, legacy_keys)
    if had_legacy:
        save_ai_sessions("ai_chat_sessions.json", sessions)
    return jsonify({"status": "ok", "session_key": session_key, "messages": history})


@api_v1.route("/ai/chat", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_chat():
    """Deliver a user prompt to AI investment assistant and record conversation."""
    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or data.get("message") or "").strip()
    if not prompt:
        return jsonify({"status": "error", "message": "请输入咨询问题"}), 400

    person_id, person_name = get_current_user_scope()
    req_person_id = data.get("person_id")
    if person_id is None and req_person_id is not None:
        person_id = req_person_id

    requested_person = str(data.get("person") or request.args.get("person") or "全部人员").strip() or "全部人员"
    if person_name:
        requested_person = person_name

    channel = str(data.get("channel") or "全部渠道").strip() or "全部渠道"
    symbol = str(data.get("symbol") or "全部标的").strip() or "全部标的"
    include_context = bool(data.get("include_context", True))
    include_market_news = bool(data.get("include_market_news", True))
    session_key = _build_ai_chat_session_key(requested_person, channel, symbol)

    provider = normalize_ai_provider(data.get("provider"))
    model = str(data.get("model") or "").strip() or None
    use_google_search = (provider == "google_api" and include_market_news)
    inject_yahoo_news = (provider != "google_api" and include_market_news)
    sym_arg = None if symbol in ("全部标的", "全部股票") else symbol

    context_str = ""
    if include_context:
        try:
            svc = get_analytics_service()
            res = svc.calculate(get_user_query_scope(person_id=person_id))
            channel_names = None if channel == "全部渠道" else (channel,)
            context_str = AIService.build_portfolio_context(
                res,
                person_name=requested_person,
                channel_names=channel_names,
                symbol=sym_arg,
                db_path=DATABASE_PATH,
                include_market_data=include_market_news,
                include_news=inject_yahoo_news,
            )
        except Exception:
            context_str = "当前投资组合处于离线状态。"
    elif include_market_news:
        try:
            context_str = AIService.build_market_and_news_context(
                [sym_arg] if sym_arg else [],
                db_path=DATABASE_PATH,
                include_market_data=True,
                include_news=inject_yahoo_news,
            )
        except Exception:
            context_str = ""

    fallback_syms = [sym_arg] if sym_arg else ["SPY", "QQQ"]
    try:
        answer = AIService.ask(
            prompt,
            context=context_str,
            model=model,
            provider=provider,
            enable_web_search=use_google_search,
            web_search_fallback_symbols=fallback_syms,
        )
    except Exception as exc:
        return jsonify({"status": "error", "provider": provider, "message": str(exc)}), 502

    sessions = load_ai_sessions("ai_chat_sessions.json")
    legacy_keys = _legacy_ai_chat_session_keys(requested_person, channel, symbol)
    current_msgs = _merge_legacy_chat_history(sessions, session_key, legacy_keys)
    now_dt = datetime.now()
    now_hms = now_dt.strftime("%H:%M:%S")
    now_iso = now_dt.isoformat()
    sym_display = "全部股票" if symbol in ("", "全部标的", "全部股票") else symbol.upper().removesuffix(".US")
    scope_tag = f"{requested_person} · {channel} · {sym_display}"
    current_msgs.append({"role": "user", "content": prompt, "time_str": now_hms, "time": now_iso, "scope_tag": scope_tag})
    current_msgs.append({"role": "assistant", "content": answer, "time_str": now_hms, "time": now_iso, "scope_tag": ""})
    sessions[session_key] = current_msgs[-100:]
    save_ai_sessions("ai_chat_sessions.json", sessions)

    return jsonify({
        "status": "ok",
        "provider": provider,
        "model": model,
        "answer": answer,
        "reply": answer,
        "content": answer,
        "response": answer,
        "session_key": session_key,
    })


@api_v1.route("/ai/clear", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_clear():
    """Clear AI conversation history."""
    data = request.get_json(silent=True) or {}
    person_id, person_name = get_current_user_scope()
    requested_person = person_name or str(data.get("person") or request.args.get("person") or "全部人员")
    channel = str(data.get("channel") or "全部渠道").strip() or "全部渠道"
    symbol = str(data.get("symbol") or "全部标的").strip() or "全部标的"
    session_key = _build_ai_chat_session_key(requested_person, channel, symbol)
    legacy_keys = _legacy_ai_chat_session_keys(requested_person, channel, symbol)
    sessions = load_ai_sessions("ai_chat_sessions.json")
    changed = False
    for k in (session_key, *legacy_keys):
        if k in sessions:
            sessions[k] = []
            changed = True
    if changed:
        save_ai_sessions("ai_chat_sessions.json", sessions)
    return jsonify({"status": "ok", "message": "会话历史已清空"})


@api_v1.route("/ai/stock/history", methods=["GET"])
@require_capability(CAP_AI_STOCK)
def api_ai_stock_history():
    """Retrieve shared AI stock report conversation history."""
    symbol = (request.args.get("symbol") or "AAOI").strip().upper()
    sessions = load_ai_sessions("ai_stock_analysis_sessions.json")
    history = sessions.get(symbol, [])
    return jsonify({"status": "ok", "symbol": symbol, "messages": history})


@api_v1.route("/ai/stock/clear", methods=["POST"])
@require_capability(CAP_AI_STOCK)
def api_ai_stock_clear():
    """Clear AI stock analysis conversation history for a symbol."""
    data = request.get_json(silent=True) or {}
    symbol = (data.get("symbol") or request.args.get("symbol") or "AAOI").strip().upper()
    sessions = load_ai_sessions("ai_stock_analysis_sessions.json")
    if symbol in sessions:
        sessions[symbol] = []
        save_ai_sessions("ai_stock_analysis_sessions.json", sessions)
    return jsonify({"status": "ok", "symbol": symbol, "message": "标的对话历史已清空"})


@api_v1.route("/ai/stock/chat", methods=["POST"])
@require_capability(CAP_AI_STOCK)
def api_ai_stock_chat():
    """Ask stock-specific questions and generate stock analysis report."""
    data = request.get_json(silent=True) or {}
    symbol = (data.get("symbol") or "AAOI").strip().upper()
    prompt = (data.get("prompt") or data.get("message") or "").strip()
    if not prompt:
        return jsonify({"status": "error", "message": "请输入咨询问题"}), 400

    tech_info = ""
    store = get_monitor_store()
    if store:
        target_sym = symbol if symbol.endswith(".US") else f"{symbol}.US"
        st = store.state(target_sym)
        if st:
            tech_info = f"标的 {symbol} 当前行情与指标: {json.dumps(st, ensure_ascii=False)}"

    provider = normalize_ai_provider(data.get("provider"))
    model = str(data.get("model") or "").strip() or None

    prompt_to_send = f"{prompt}\n\n附标的技术面信息：{tech_info}" if tech_info else prompt
    try:
        answer = AIService.ask_stock(prompt_to_send, symbol=symbol, model=model, provider=provider)
    except Exception as exc:
        return jsonify({"status": "error", "provider": provider, "message": str(exc)}), 502

    sessions = load_ai_sessions("ai_stock_analysis_sessions.json")
    current_msgs = sessions.get(symbol, [])
    now_dt = datetime.now()
    now_hms = now_dt.strftime("%H:%M:%S")
    now_iso = now_dt.isoformat()
    current_msgs.append({"role": "user", "content": prompt, "time_str": now_hms, "time": now_iso, "symbol_tag": symbol})
    current_msgs.append({"role": "assistant", "content": answer, "time_str": now_hms, "time": now_iso, "symbol_tag": ""})
    sessions[symbol] = current_msgs[-100:]
    save_ai_sessions("ai_stock_analysis_sessions.json", sessions)

    return jsonify({
        "status": "ok",
        "provider": provider,
        "model": model,
        "answer": answer,
        "reply": answer,
        "content": answer,
        "response": answer,
        "symbol": symbol,
    })


def get_lake_writer_store() -> LakeWriterStore:
    """获取拉科专属写作会话持久化存储实例（与桌面客户端共享同一 JSON 文件）。"""
    return LakeWriterStore(get_ai_data_dir() / LAKE_WRITER_FILENAME)


def _lake_writer_owner() -> tuple[Optional[AuthContext], str]:
    """返回当前请求的鉴权上下文与拉科专属写作归属账号名（按登录账号隔离）。"""
    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    uname = (ctx.username if ctx and ctx.username else "default").strip() or "default"
    return ctx, uname


@api_v1.route("/ai/lake-writer/history", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_lake_writer_history():
    """获取当前用户在拉科专属写作空间的活跃标签列表及指定标签对话记录。"""
    ctx, owner = _lake_writer_owner()
    if not ctx or not ctx.can_access_lake_writer():
        return jsonify({"status": "error", "message": "当前账号无权访问拉科专属写作空间"}), 403
    tab_id = (request.args.get("tab_id") or "").strip() or None
    payload = get_lake_writer_store().list_user_tabs(owner, tab_id=tab_id)
    return jsonify({
        "status": "ok",
        "owner": owner,
        "active_tab_id": payload["active_tab_id"],
        "tabs": payload["tabs"],
        "messages": payload["messages"],
    })


@api_v1.route("/ai/lake-writer/tabs", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_lake_writer_create_tab():
    """新建一个独立的写作对话框标签，隔离上下文以节约 Token。"""
    ctx, owner = _lake_writer_owner()
    if not ctx or not ctx.can_access_lake_writer():
        return jsonify({"status": "error", "message": "当前账号无权访问拉科专属写作空间"}), 403
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip() or None
    payload = get_lake_writer_store().create_tab(owner, title=title)
    return jsonify({"status": "ok", **payload})


@api_v1.route("/ai/lake-writer/tabs/<tab_id>/rename", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_lake_writer_rename_tab(tab_id: str):
    """重命名指定的写作对话框标签。"""
    ctx, owner = _lake_writer_owner()
    if not ctx or not ctx.can_access_lake_writer():
        return jsonify({"status": "error", "message": "当前账号无权访问拉科专属写作空间"}), 403
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()
    if not title:
        return jsonify({"status": "error", "message": "请输入有效的标签名称"}), 400
    payload = get_lake_writer_store().rename_tab(owner, tab_id, title)
    if payload is None:
        return jsonify({"status": "error", "message": "未找到对应的对话标签"}), 404
    return jsonify({"status": "ok", **payload})


@api_v1.route("/ai/lake-writer/tabs/<tab_id>/delete", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_lake_writer_delete_tab(tab_id: str):
    """软删除（关闭）指定标签：完整保留原对话和清空归档，仅对普通用户隐藏。"""
    ctx, owner = _lake_writer_owner()
    if not ctx or not ctx.can_access_lake_writer():
        return jsonify({"status": "error", "message": "当前账号无权访问拉科专属写作空间"}), 403
    payload = get_lake_writer_store().soft_delete_tab(owner, tab_id)
    return jsonify({"status": "ok", **payload})


@api_v1.route("/ai/lake-writer/chat", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_lake_writer_chat():
    """调用 Gemini 为拉科专属指定标签生成或修改文章（仅携带当前标签上下文，不注入账本数据）。"""
    ctx, owner = _lake_writer_owner()
    if not ctx or not ctx.can_access_lake_writer():
        return jsonify({"status": "error", "message": "当前账号无权访问拉科专属写作空间"}), 403

    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or data.get("message") or "").strip()
    if not prompt:
        return jsonify({"status": "error", "message": "请输入写作需求或修改意见"}), 400

    raw_provider = normalize_ai_provider(data.get("provider"))
    provider = raw_provider if raw_provider in ("gemini", "google_api") else "gemini"
    model = str(data.get("model") or "").strip() or "gemini-4-neon-medium"
    req_tab_id = str(data.get("tab_id") or "").strip() or None

    store = get_lake_writer_store()
    resolved_tab_id, current_msgs = store.get_tab_context_messages(owner, tab_id=req_tab_id)

    try:
        answer = AIService.ask_article_writer(
            prompt,
            history=current_msgs,
            model=model,
            provider=provider,
        )
    except Exception as exc:
        return jsonify({"status": "error", "provider": provider, "message": str(exc)}), 502

    saved = store.append_exchange(
        owner=owner,
        tab_id=resolved_tab_id,
        prompt=prompt,
        answer=answer,
        model=model or "",
    )

    return jsonify({
        "status": "ok",
        "provider": provider,
        "model": model,
        "answer": answer,
        "reply": answer,
        "content": answer,
        "response": answer,
        "tab_id": resolved_tab_id,
        "active_tab_id": saved["active_tab_id"],
        "tabs": saved["tabs"],
    })


@api_v1.route("/ai/lake-writer/clear", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_lake_writer_clear():
    """软清空指定标签的当前对话：把当前对话完整归档保存，不物理删除。"""
    ctx, owner = _lake_writer_owner()
    if not ctx or not ctx.can_access_lake_writer():
        return jsonify({"status": "error", "message": "当前账号无权访问拉科专属写作空间"}), 403
    data = request.get_json(silent=True) or {}
    tab_id = str(data.get("tab_id") or "").strip() or None
    payload = get_lake_writer_store().soft_clear_tab(owner, tab_id=tab_id)
    return jsonify({"status": "ok", "message": "当前对话已清空", **payload})


@api_v1.route("/ai/lake-writer/admin/archives", methods=["GET"])
@require_capability(CAP_MANAGE_USERS)
def api_ai_lake_writer_admin_archives():
    """仅管理员可访问：查看全部账号的活跃对话、已关闭标签以及已清空归档记录。"""
    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    if not ctx or not ctx.is_admin():
        return jsonify({"status": "error", "message": "仅管理员可查看全部写作对话存档"}), 403
    owner_filter = (request.args.get("owner") or "").strip() or None
    keyword = (request.args.get("q") or "").strip() or None
    payload = get_lake_writer_store().list_all_archives(owner_filter=owner_filter, keyword=keyword)
    return jsonify({"status": "ok", **payload})


def get_after_hours_store():
    """获取盘后复盘日报持久化存储实例（与桌面端共享同一 JSON 文件）。"""
    from portfolio.services.after_hours_report import AfterHoursReportStore
    return AfterHoursReportStore()


@api_v1.route("/ai/after-hours/reports", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_after_hours_reports():
    """获取盘后复盘日报历史列表与可选人员范围。"""
    from portfolio.db.connection import readonly_connection
    from portfolio.domain.us_market_calendar import format_session_hint, get_us_market_session
    from portfolio.services.after_hours_report import current_ny_now, resolve_default_trade_date

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    scoped_pid, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    req_person = (request.args.get("person") or "").strip() or None
    if is_isolated:
        req_person = scoped_pname

    persons_list: List[Dict[str, Any]] = []
    if is_isolated:
        persons_list = [{"key": scoped_pname, "label": scoped_pname, "id": scoped_pid}]
    else:
        persons_list.append({"key": "个人", "label": "个人", "id": None})
        persons_list.append({"key": "ALL", "label": "全部人员", "id": None})
        try:
            with readonly_connection(DATABASE_PATH) as conn:
                for p in conn.execute("SELECT id, name FROM persons WHERE COALESCE(enabled, 1) = 1 ORDER BY id"):
                    p_name = str(p["name"] or "").strip()
                    if not p_name:
                        continue
                    if p_name == "个人":
                        persons_list[0]["id"] = p["id"]
                    else:
                        persons_list.append({"key": p_name, "label": p_name, "id": p["id"]})
        except Exception:
            pass

    store = get_after_hours_store()
    reports = store.list_reports(person_key=req_person)
    today_session = get_us_market_session(current_ny_now().date())
    return jsonify({
        "status": "ok",
        "default_trade_date": resolve_default_trade_date().isoformat(),
        "market_session": {
            **today_session.to_dict(),
            "hint": format_session_hint(today_session),
        },
        "is_isolated": is_isolated,
        "can_sync": bool(ctx and ctx.is_admin()),
        "person_options": persons_list,
        "reports": reports,
    })


@api_v1.route("/ai/after-hours/report/<path:report_id>", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_after_hours_report_detail(report_id: str):
    """获取单份盘后复盘日报的完整结构化数据、Markdown 正文与原始事实快照。"""
    from portfolio.services.after_hours_report import ensure_structured

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    report = get_after_hours_store().get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的盘后复盘日报"}), 404
    if is_isolated and report.get("person_key") != scoped_pname:
        return jsonify({"status": "error", "message": "无权查看其他人员的盘后复盘日报"}), 403
    return jsonify({"status": "ok", "report": ensure_structured(report)})


@api_v1.route("/ai/after-hours/report/<path:report_id>", methods=["DELETE"])
@require_capability(CAP_AI_CHAT)
def api_ai_after_hours_report_delete(report_id: str):
    """删除单份历史盘后复盘日报存档（用于清理休市日误生成存档等）。"""
    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    store = get_after_hours_store()
    report = store.get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的盘后复盘日报"}), 404
    if is_isolated and report.get("person_key") != scoped_pname:
        return jsonify({"status": "error", "message": "无权删除其他人员的盘后复盘日报"}), 403
    store.delete_report(report_id)
    return jsonify({"status": "ok", "deleted_id": report_id})


@api_v1.route("/ai/after-hours/report/<path:report_id>/checklist", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_after_hours_checklist(report_id: str):
    """持久化次日盘前关注清单的勾选状态。"""
    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    store = get_after_hours_store()
    report = store.get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的盘后复盘日报"}), 404
    if is_isolated and report.get("person_key") != scoped_pname:
        return jsonify({"status": "error", "message": "无权修改其他人员的关注清单"}), 403

    data = request.get_json(silent=True) or {}
    checked_ids = data.get("checked_ids") if isinstance(data.get("checked_ids"), list) else []
    updated = store.update_checklist_state(report_id, checked_ids)
    return jsonify({"status": "ok", "checked_ids": (updated or {}).get("checked_ids", [])})


@api_v1.route("/ai/after-hours/report/<path:report_id>/followup", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_after_hours_followup(report_id: str):
    """基于指定盘后复盘日报向 Gemini 发起带上下文追问。"""
    from portfolio.services.after_hours_report import ask_after_hours_followup

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    store = get_after_hours_store()
    report = store.get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的盘后复盘日报"}), 404
    if is_isolated and report.get("person_key") != scoped_pname:
        return jsonify({"status": "error", "message": "无权对其他人员的盘后日报追问"}), 403

    data = request.get_json(silent=True) or {}
    question = str(data.get("question") or data.get("prompt") or "").strip()
    if not question:
        return jsonify({"status": "error", "message": "请输入追问内容"}), 400

    provider = normalize_ai_provider(data.get("provider"))
    model = str(data.get("model") or "").strip() or None
    try:
        res = ask_after_hours_followup(
            report=report,
            question=question,
            provider=provider,
            model=model,
            store=store,
        )
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 502
    return jsonify({"status": "ok", **res})


_AFTER_HOURS_TASKS_LOCK = RLock()
_AFTER_HOURS_TASKS: Dict[str, Dict[str, Any]] = {}


def _prune_after_hours_tasks_locked() -> None:
    """保留最近 30 条复盘异步任务记录，避免内存无限增长。"""
    if len(_AFTER_HOURS_TASKS) <= 30:
        return
    ordered = sorted(_AFTER_HOURS_TASKS.items(), key=lambda kv: kv[1].get("created_ts", 0.0))
    for tid, item in ordered[:-30]:
        if item.get("status") != "running":
            _AFTER_HOURS_TASKS.pop(tid, None)


def _snapshot_after_hours_task(task: Dict[str, Any]) -> Dict[str, Any]:
    """构建可供前端轮询的复盘任务状态视图。"""
    created_ts = float(task.get("created_ts") or time.monotonic())
    finished_ts = task.get("finished_ts")
    elapsed = max(0, int((finished_ts or time.monotonic()) - created_ts))
    return {
        "task_id": task["task_id"],
        "status": task["status"],
        "stage": task.get("stage", ""),
        "trade_date": task["trade_date"],
        "person": task["person"],
        "model": task.get("model") or "",
        "elapsed_sec": elapsed,
        "error": task.get("error") or "",
        "report": task.get("report"),
    }


@api_v1.route("/ai/after-hours/generate", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_after_hours_generate():
    """手动触发生成（或重新生成）指定交易日与人员范围的盘后复盘日报（支持后台异步模式）。"""
    from portfolio.domain.us_market_calendar import get_us_market_session
    from portfolio.services.after_hours_report import (
        ensure_structured,
        generate_after_hours_report,
        resolve_default_trade_date,
    )

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    scoped_pid, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    data = request.get_json(silent=True) or {}
    raw_date = str(data.get("trade_date") or "").strip()
    try:
        target_date = date.fromisoformat(raw_date) if raw_date else resolve_default_trade_date()
    except ValueError:
        return jsonify({"status": "error", "message": "交易日期格式无效，应为 YYYY-MM-DD"}), 400

    session = get_us_market_session(target_date)
    if not session.is_trading_day:
        return jsonify({
            "status": "error",
            "code": "MARKET_CLOSED",
            "message": f"{target_date.isoformat()} 美股休市（{session.holiday_name}），今日美股休市，已跳过生成盘后复盘日报。",
        }), 400

    req_person = str(data.get("person") or "个人").strip() or "个人"
    req_person_id = data.get("person_id")
    if is_isolated:
        req_person = scoped_pname
        req_person_id = scoped_pid

    # 仅管理员可触发本机券商全库同步，普通隔离账号跳过同步直接基于当前只读库生成
    req_sync = bool(data.get("run_sync", True))
    allow_sync = req_sync and bool(ctx and ctx.is_admin())

    provider = normalize_ai_provider(data.get("provider"))
    model = str(data.get("model") or "").strip() or None
    async_mode = bool(data.get("async", False))
    store = get_after_hours_store()

    if async_mode:
        now_ts = time.monotonic()
        with _AFTER_HOURS_TASKS_LOCK:
            for existing in _AFTER_HOURS_TASKS.values():
                if (
                    existing.get("status") == "running"
                    and existing.get("trade_date") == target_date.isoformat()
                    and existing.get("person") == req_person
                    and (existing.get("model") or "") == (model or "")
                    and (now_ts - float(existing.get("created_ts") or 0.0)) < 600
                ):
                    snap = _snapshot_after_hours_task(existing)
                    return jsonify({"status": "accepted", "task_id": existing["task_id"], "task": snap}), 202

            task_id = uuid.uuid4().hex[:12]
            task_record: Dict[str, Any] = {
                "task_id": task_id,
                "status": "running",
                "stage": "正在同步行情、新闻并生成复盘总结...",
                "trade_date": target_date.isoformat(),
                "person": req_person,
                "model": model or "",
                "created_ts": now_ts,
                "finished_ts": None,
                "error": "",
                "report": None,
            }
            _AFTER_HOURS_TASKS[task_id] = task_record
            _prune_after_hours_tasks_locked()

        def _worker() -> None:
            try:
                report = generate_after_hours_report(
                    trade_date=target_date,
                    person_key=req_person,
                    person_id=req_person_id,
                    run_sync=allow_sync,
                    provider=provider,
                    model=model,
                    trigger="manual",
                    db_path=DATABASE_PATH,
                    store=store,
                )
                structured = ensure_structured(report)
                with _AFTER_HOURS_TASKS_LOCK:
                    t = _AFTER_HOURS_TASKS.get(task_id)
                    if t is not None:
                        t["status"] = "done"
                        t["stage"] = "复盘日报生成完成"
                        t["report"] = structured
                        t["finished_ts"] = time.monotonic()
            except Exception as exc:
                with _AFTER_HOURS_TASKS_LOCK:
                    t = _AFTER_HOURS_TASKS.get(task_id)
                    if t is not None:
                        t["status"] = "error"
                        t["stage"] = "生成失败"
                        t["error"] = str(exc)
                        t["finished_ts"] = time.monotonic()

        threading.Thread(target=_worker, name=f"after-hours-{task_id}", daemon=True).start()
        return jsonify({
            "status": "accepted",
            "task_id": task_id,
            "task": _snapshot_after_hours_task(task_record),
        }), 202

    try:
        report = generate_after_hours_report(
            trade_date=target_date,
            person_key=req_person,
            person_id=req_person_id,
            run_sync=allow_sync,
            provider=provider,
            model=model,
            trigger="manual",
            db_path=DATABASE_PATH,
            store=store,
        )
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 502

    return jsonify({"status": "ok", "report": ensure_structured(report)})


@api_v1.route("/ai/after-hours/task/<task_id>", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_after_hours_task_status(task_id: str):
    """查询后台盘后复盘日报生成任务状态与结果。"""
    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    scoped_pid, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    with _AFTER_HOURS_TASKS_LOCK:
        task = _AFTER_HOURS_TASKS.get(task_id)
        if task is None:
            return jsonify({"status": "error", "message": "未找到对应的生成任务"}), 404
        if is_isolated and task.get("person") != scoped_pname:
            return jsonify({"status": "error", "message": "无权查询该人员的生成任务"}), 403
        snap = _snapshot_after_hours_task(task)
    return jsonify({"status": "ok", "task": snap})


# ---- 月度复盘报告 API（与桌面端共用同一份 monthly_review_reports.json） ----

_MONTHLY_TASKS: Dict[str, Dict[str, Any]] = {}
_MONTHLY_TASKS_LOCK = threading.Lock()


def get_monthly_review_store():
    """获取月度复盘报告持久化存储实例。"""
    from portfolio.services.monthly_review_report import MonthlyReviewReportStore
    return MonthlyReviewReportStore()


def _prune_monthly_tasks_locked() -> None:
    now_mono = time.monotonic()
    expired = [
        tid for tid, t in _MONTHLY_TASKS.items()
        if t.get("status") != "running" and (now_mono - float(t.get("finished_ts") or 0)) > 600
    ]
    for tid in expired:
        _MONTHLY_TASKS.pop(tid, None)


def _snapshot_monthly_task(task: Dict[str, Any]) -> Dict[str, Any]:
    elapsed = max(0, int(time.monotonic() - float(task.get("started_ts") or time.monotonic())))
    out: Dict[str, Any] = {
        "task_id": task.get("task_id"),
        "status": task.get("status"),
        "month": task.get("month"),
        "person": task.get("person"),
        "stage": task.get("stage") or "",
        "elapsed_sec": elapsed,
        "error": task.get("error"),
    }
    if task.get("report") is not None:
        out["report"] = task["report"]
    return out


@api_v1.route("/ai/monthly-review/reports", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_monthly_review_reports():
    """获取历史月度复盘报告列表、推荐默认月份与可选人员范围。"""
    from portfolio.db.connection import readonly_connection
    from portfolio.services.monthly_review_report import resolve_default_review_month

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    scoped_pid, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    req_person = (request.args.get("person") or "").strip() or None
    if is_isolated:
        req_person = scoped_pname

    persons_list: List[Dict[str, Any]] = []
    if is_isolated:
        persons_list = [{"key": scoped_pname, "label": scoped_pname, "id": scoped_pid}]
    else:
        persons_list.append({"key": "个人", "label": "个人", "id": None})
        persons_list.append({"key": "ALL", "label": "全部人员", "id": None})
        try:
            with readonly_connection(DATABASE_PATH) as conn:
                for p in conn.execute("SELECT id, name FROM persons WHERE COALESCE(enabled, 1) = 1 ORDER BY id"):
                    p_name = str(p["name"] or "").strip()
                    if not p_name:
                        continue
                    if p_name == "个人":
                        persons_list[0]["id"] = p["id"]
                    else:
                        persons_list.append({"key": p_name, "label": p_name, "id": p["id"]})
        except Exception:
            pass

    store = get_monthly_review_store()
    reports = store.list_reports(person_key=req_person)
    return jsonify({
        "status": "ok",
        "default_month": resolve_default_review_month(),
        "is_isolated": is_isolated,
        "can_sync": bool(ctx and ctx.is_admin()),
        "person_options": persons_list,
        "reports": reports,
    })


@api_v1.route("/ai/monthly-review/report/<path:report_id>", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_monthly_review_detail(report_id: str):
    """获取单份月度复盘报告详情。"""
    from portfolio.services.monthly_review_report import ensure_monthly_structured

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    report = get_monthly_review_store().get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的月度复盘报告"}), 404
    if is_isolated and report.get("person_key") != scoped_pname:
        return jsonify({"status": "error", "message": "无权查看其他人员的月度复盘报告"}), 403
    return jsonify({"status": "ok", "report": ensure_monthly_structured(report)})


@api_v1.route("/ai/monthly-review/report/<path:report_id>", methods=["DELETE"])
@require_capability(CAP_AI_CHAT)
def api_ai_monthly_review_delete(report_id: str):
    """删除单份月度复盘报告存档。"""
    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    store = get_monthly_review_store()
    report = store.get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的月度复盘报告"}), 404
    if is_isolated and report.get("person_key") != scoped_pname:
        return jsonify({"status": "error", "message": "无权删除其他人员的月度复盘报告"}), 403
    store.delete_report(report_id)
    return jsonify({"status": "ok", "deleted_id": report_id})


@api_v1.route("/ai/monthly-review/reports/batch-delete", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_monthly_review_batch_delete():
    """批量删除历史月度复盘报告存档。"""
    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    data = request.get_json(silent=True) or {}
    ids = [str(x or "").strip() for x in (data.get("ids") or []) if str(x or "").strip()]
    if not ids:
        return jsonify({"status": "error", "message": "请选择要删除的月报存档"}), 400

    store = get_monthly_review_store()
    allowed_ids: List[str] = []
    for rid in ids:
        rep = store.get_report(rid)
        if not rep:
            continue
        if is_isolated and rep.get("person_key") != scoped_pname:
            return jsonify({"status": "error", "message": "无权删除其他人员的月度复盘报告"}), 403
        allowed_ids.append(rid)
    deleted_count = store.delete_reports(allowed_ids)
    return jsonify({"status": "ok", "deleted_count": deleted_count})


@api_v1.route("/ai/monthly-review/report/<path:report_id>/checklist", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_monthly_review_checklist(report_id: str):
    """持久化勾选下月核心策略清单状态。"""
    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    store = get_monthly_review_store()
    report = store.get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的月度复盘报告"}), 404
    if is_isolated and report.get("person_key") != scoped_pname:
        return jsonify({"status": "error", "message": "无权操作其他人员的月度复盘报告"}), 403

    data = request.get_json(silent=True) or {}
    checked_ids = data.get("checked_ids")
    if not isinstance(checked_ids, list):
        return jsonify({"status": "error", "message": "checked_ids 必须为数组"}), 400
    updated = store.set_checked_ids(report_id, [str(x) for x in checked_ids])
    return jsonify({"status": "ok", "checked_ids": (updated or {}).get("checked_ids") or []})


@api_v1.route("/ai/monthly-review/report/<path:report_id>/followup", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_monthly_review_followup(report_id: str):
    """基于指定月度复盘报告继续追问 AI。"""
    from portfolio.services.monthly_review_report import ask_monthly_review_followup

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    store = get_monthly_review_store()
    report = store.get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的月度复盘报告"}), 404
    if is_isolated and report.get("person_key") != scoped_pname:
        return jsonify({"status": "error", "message": "无权追问其他人员的月度复盘报告"}), 403

    data = request.get_json(silent=True) or {}
    question = str(data.get("question") or "").strip()
    if not question:
        return jsonify({"status": "error", "message": "请输入追问内容"}), 400
    provider = str(data.get("provider") or "gemini").strip()
    model = (data.get("model") or "").strip() or None

    try:
        res = ask_monthly_review_followup(
            report,
            question,
            provider=provider,
            model=model,
            store=store,
        )
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 502
    return jsonify({"status": "ok", **res})


@api_v1.route("/ai/monthly-review/generate", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_monthly_review_generate():
    """手动触发生成或重算指定月份的月度复盘报告（默认异步任务）。"""
    import uuid
    from portfolio.services.monthly_review_report import (
        ensure_monthly_structured,
        generate_monthly_review_report,
        parse_month_str,
        resolve_default_review_month,
    )

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    scoped_pid, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    data = request.get_json(silent=True) or {}
    raw_month = str(data.get("month") or "").strip()
    target_month = raw_month or resolve_default_review_month()
    try:
        parse_month_str(target_month)
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400

    req_person = str(data.get("person") or "个人").strip()
    req_person_id = None
    if is_isolated:
        req_person = scoped_pname
        req_person_id = scoped_pid
    elif req_person == "ALL":
        req_person_id = None

    req_run_sync = bool(data.get("run_sync", True))
    allow_sync = req_run_sync and bool(ctx and ctx.is_admin())
    provider = str(data.get("provider") or "gemini").strip()
    model = (data.get("model") or "").strip() or None
    use_async = bool(data.get("async", True))
    store = get_monthly_review_store()

    if use_async:
        task_key = (target_month, req_person)
        with _MONTHLY_TASKS_LOCK:
            for existing in _MONTHLY_TASKS.values():
                if existing.get("status") == "running" and (existing.get("month"), existing.get("person")) == task_key:
                    return jsonify({
                        "status": "accepted",
                        "task_id": existing["task_id"],
                        "task": _snapshot_monthly_task(existing),
                    }), 202
            task_id = uuid.uuid4().hex[:16]
            task_record: Dict[str, Any] = {
                "task_id": task_id,
                "status": "running",
                "month": target_month,
                "person": req_person,
                "stage": "正在同步流水并汇总全月数据与 AI 复盘..." if allow_sync else "正在汇总全月数据与 AI 深度复盘...",
                "started_ts": time.monotonic(),
                "finished_ts": None,
                "report": None,
                "error": None,
            }
            _MONTHLY_TASKS[task_id] = task_record
            _prune_monthly_tasks_locked()

        def _worker():
            try:
                report = generate_monthly_review_report(
                    month_str=target_month,
                    person_key=req_person,
                    person_id=req_person_id,
                    run_sync=allow_sync,
                    provider=provider,
                    model=model,
                    trigger="manual",
                    db_path=DATABASE_PATH,
                    store=store,
                )
                structured_rep = ensure_monthly_structured(report)
                with _MONTHLY_TASKS_LOCK:
                    t = _MONTHLY_TASKS.get(task_id)
                    if t is not None:
                        t["status"] = "done"
                        t["stage"] = "生成完成"
                        t["report"] = structured_rep
                        t["finished_ts"] = time.monotonic()
            except Exception as exc:
                with _MONTHLY_TASKS_LOCK:
                    t = _MONTHLY_TASKS.get(task_id)
                    if t is not None:
                        t["status"] = "error"
                        t["stage"] = "生成失败"
                        t["error"] = str(exc)
                        t["finished_ts"] = time.monotonic()

        threading.Thread(target=_worker, name=f"monthly-review-{task_id}", daemon=True).start()
        return jsonify({
            "status": "accepted",
            "task_id": task_id,
            "task": _snapshot_monthly_task(task_record),
        }), 202

    try:
        report = generate_monthly_review_report(
            month_str=target_month,
            person_key=req_person,
            person_id=req_person_id,
            run_sync=allow_sync,
            provider=provider,
            model=model,
            trigger="manual",
            db_path=DATABASE_PATH,
            store=store,
        )
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 502

    return jsonify({"status": "ok", "report": ensure_monthly_structured(report)})


@api_v1.route("/ai/monthly-review/task/<task_id>", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_monthly_review_task_status(task_id: str):
    """查询后台月度复盘报告生成任务状态。"""
    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    _, scoped_pname = get_current_user_scope()
    is_isolated = bool(ctx and ctx.principal_type == "USER" and scoped_pname)

    with _MONTHLY_TASKS_LOCK:
        task = _MONTHLY_TASKS.get(task_id)
        if task is None:
            return jsonify({"status": "error", "message": "未找到对应的生成任务"}), 404
        if is_isolated and task.get("person") != scoped_pname:
            return jsonify({"status": "error", "message": "无权查询该人员的生成任务"}), 403
        snap = _snapshot_monthly_task(task)
    return jsonify({"status": "ok", "task": snap})


@api_v1.route("/ai/report-email/config", methods=["GET"])
@require_capability(CAP_AI_CHAT)
def api_ai_report_email_get_config():
    """读取复盘报告邮件推送配置（脱敏，仅管理员可访问）。"""
    from portfolio.services.report_email import get_public_email_config

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    if not (ctx and ctx.is_admin()):
        return jsonify({"status": "error", "message": "仅管理员可管理复盘邮件推送配置"}), 403
    return jsonify({"status": "ok", "config": get_public_email_config()})


@api_v1.route("/ai/report-email/config", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_report_email_save_config():
    """保存复盘报告邮件推送配置到本地 api_config.json（仅管理员）。"""
    from portfolio.services.report_email import save_report_email_config

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    if not (ctx and ctx.is_admin()):
        return jsonify({"status": "error", "message": "仅管理员可修改复盘邮件推送配置"}), 403
    data = request.get_json(silent=True) or {}
    clear_pwd = bool(data.get("clear_password", False))
    try:
        saved = save_report_email_config(data, clear_password=clear_pwd)
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except Exception as exc:
        return jsonify({"status": "error", "message": f"保存配置失败：{exc}"}), 500
    return jsonify({"status": "ok", "config": saved})


@api_v1.route("/ai/report-email/test", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_report_email_test():
    """发送复盘邮件推送测试邮件（仅管理员）。"""
    from portfolio.services.report_email import send_test_email

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    if not (ctx and ctx.is_admin()):
        return jsonify({"status": "error", "message": "仅管理员可发送测试邮件"}), 403
    data = request.get_json(silent=True) or {}
    override = data if isinstance(data, dict) and data else None
    try:
        result = send_test_email(override_config=override)
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    return jsonify({"status": "ok", "result": result})


@api_v1.route("/ai/after-hours/report/<path:report_id>/send-email", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_after_hours_send_email(report_id: str):
    """手动将指定盘后复盘日报发送到已配置邮箱（仅管理员）。"""
    from portfolio.services.report_email import send_report_email

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    if not (ctx and ctx.is_admin()):
        return jsonify({"status": "error", "message": "仅管理员可手动发送复盘邮件"}), 403
    store = get_after_hours_store()
    report = store.get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的盘后复盘日报"}), 404
    data = request.get_json(silent=True) or {}
    recipients = data.get("recipients")
    try:
        result = send_report_email(report, report_kind="daily", recipients=recipients)
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    report["email_status"] = result
    store.save_report(report)
    return jsonify({"status": "ok", "email_status": result})


@api_v1.route("/ai/monthly-review/report/<path:report_id>/send-email", methods=["POST"])
@require_capability(CAP_AI_CHAT)
def api_ai_monthly_review_send_email(report_id: str):
    """手动将指定月度复盘报告发送到已配置邮箱（仅管理员）。"""
    from portfolio.services.report_email import send_report_email

    ctx: Optional[AuthContext] = getattr(g, "auth_context", None)
    if not (ctx and ctx.is_admin()):
        return jsonify({"status": "error", "message": "仅管理员可手动发送复盘邮件"}), 403
    store = get_monthly_review_store()
    report = store.get_report(report_id)
    if not report:
        return jsonify({"status": "error", "message": "未找到对应的月度复盘报告"}), 404
    data = request.get_json(silent=True) or {}
    recipients = data.get("recipients")
    try:
        result = send_report_email(report, report_kind="monthly", recipients=recipients)
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    report["email_status"] = result
    store.save_report(report)
    return jsonify({"status": "ok", "email_status": result})


# ------------------------------------------------------------------------------
# 10. System, Reconciliation & Diagnostics
# ------------------------------------------------------------------------------


@api_v1.route("/system/database", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_system_database():
    """Retrieve database inspection, integrity check, table row counts."""
    db_exists = DATABASE_PATH.is_file()
    tables_stats = []
    integrity_ok = False

    if db_exists:
        try:
            with sqlite3.connect(DATABASE_PATH) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute("PRAGMA integrity_check")
                res = cur.fetchone()
                integrity_ok = res and res[0] == "ok"

                cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
                tables = [r[0] for r in cur.fetchall()]
                for t in tables:
                    try:
                        cur.execute(f"SELECT count(*) FROM {t}")
                        cnt = cur.fetchone()[0]
                        tables_stats.append({"table": t, "row_count": cnt})
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Database inspection error: {e}")

    return jsonify({
        "status": "ok",
        "path": str(DATABASE_PATH),
        "exists": db_exists,
        "size_bytes": DATABASE_PATH.stat().st_size if db_exists else 0,
        "integrity_ok": integrity_ok,
        "tables": tables_stats,
    })


@api_v1.route("/system/metrics", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_system_metrics():
    """Return metrics dictionary and definitions."""
    help_file = PROJECT_DIR / "src/portfolio/resources/metric_help.json"
    data = {}
    if help_file.is_file():
        try:
            with open(help_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            pass
    return jsonify({"status": "ok", "metrics": data})


@api_v1.route("/system/progress", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_system_progress():
    """Return development progress logs from progress_log.json."""
    log_file = PROJECT_DIR / "src/portfolio/resources/progress_log.json"
    logs = []
    if log_file.is_file():
        try:
            with open(log_file, "r", encoding="utf-8") as f:
                logs = json.load(f)
        except Exception:
            pass
    return jsonify({"status": "ok", "progress_logs": logs, "count": len(logs)})


@api_v1.route("/system/sync_status", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_system_sync_status():
    """Return broker sync status and CLI instructions."""
    return jsonify({
        "status": "ok",
        "is_read_only": True,
        "message": "展示层只读本地数据库。可通过运行《启动Money3.command --excel》或《启动Money3.command --api》同步数据。",
        "last_sync": datetime.now().isoformat(),
    })


@api_v1.route("/system/reconcile", methods=["POST"])
@require_capability(CAP_VIEW_ASSETS)
def api_system_reconcile():
    """Run reconciliation against Excel workbook."""
    try:
        from portfolio.reconcile import reconcile

        svc = get_analytics_service()
        scope = get_user_query_scope()
        res = svc.calculate(scope)

        uploaded_file = request.files.get("file")
        temp_dir = None
        target_path = None
        if uploaded_file:
            temp_dir = tempfile.TemporaryDirectory()
            target_path = Path(temp_dir.name) / "uploaded_reconcile.xlsx"
            uploaded_file.save(str(target_path))
        else:
            default_wb = PROJECT_DIR / "交易流水.xlsx"
            if default_wb.is_file():
                target_path = default_wb

        if not target_path or not target_path.is_file():
            return jsonify({"status": "error", "message": "未找到对账文件 交易流水.xlsx"}), 400

        reconcile_report = reconcile(res, target_path, person_name="个人")
        if temp_dir:
            temp_dir.cleanup()

        discrepancies = []
        if reconcile_report and hasattr(reconcile_report, "rows"):
            for r in reconcile_report.rows:
                discrepancies.append({
                    "channel": r.values[0],
                    "symbol": r.values[1],
                    "db_shares": serialize_val(r.values[2]),
                    "excel_shares": serialize_val(r.values[3]),
                    "difference": serialize_val(r.values[4]),
                })

        return jsonify({
            "status": "ok",
            "discrepancies": discrepancies,
            "count": len(discrepancies),
        })
    except Exception as e:
        logger.exception("Reconciliation error")
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route("/export/report/<report_name>", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_export_report_csv(report_name: str):
    """Export any report to standard CSV."""
    if report_name=='股票归属':
        from portfolio.web.security.ownership_access import can_view_ownership, denied
        if not can_view_ownership():return denied()
    if report_name in ("今日盈亏", "当日盈亏"):
        try:
            payload = today_payload(include_curve=False)
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(payload["columns"])
            writer.writerows(payload["rows"])
            from urllib.parse import quote
            return Response(output.getvalue().encode("utf-8-sig"),
                            mimetype="text/csv; charset=utf-8",
                            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote("今日盈亏.csv")})
        except TodayQueryError:
            return jsonify(status="error", message="日期或筛选参数无效。"), 400
        except Exception:
            return jsonify(status="error", message="今日盈亏导出失败，请重试。"), 503
    try:
        svc = get_analytics_service()
        person_id = request.args.get("person_id", type=int)
        scope = get_user_query_scope(person_id=person_id)
        res = svc.calculate(scope)

        report = None
        if report_name == "清仓收益":
            report = get_today_service().closed_report(res)
        elif report_name == "股票归属":
            report = res.reports.get("人员划转") or res.reports.get("股票汇总")
        elif report_name == "券商资产":
            report = res.reports.get("渠道汇总") or res.reports.get("账户资产")
        else:
            report = res.reports.get(report_name)

        if not report:
            return jsonify({"status": "error", "message": f"未找到报表: {report_name}"}), 404

        search = (request.args.get("search") or "").strip().lower()
        filtered_rows = []
        for r in report.rows:
            if search:
                row_str = " ".join(str(v or "") for v in r.values).lower()
                if search not in row_str:
                    continue
            filtered_rows.append(r)

        # Sort
        sort_col = request.args.get("sort_col")
        sort_dir = request.args.get("sort_dir")
        if not sort_col:
            time_col = find_primary_time_column(list(report.columns))
            if time_col:
                sort_col = time_col
                sort_dir = sort_dir or "desc"
        if not sort_dir:
            sort_dir = "desc" if (sort_col and any(k in sort_col for k in ("时间", "日期", "月份", "effective_from", "business_date", "imported_at_utc"))) else "asc"
        sort_dir = sort_dir.lower()

        if sort_col and sort_col in report.columns:
            col_idx = list(report.columns).index(sort_col)
            is_desc = (sort_dir == "desc")
            try:
                filtered_rows.sort(
                    key=lambda r, idx=col_idx, desc=is_desc: parse_sort_key(
                        r.values[idx] if idx < len(r.values) else None, desc, r, 0
                    ),
                    reverse=is_desc,
                )
            except Exception as sort_err:
                logger.warning(f"CSV Export sort failed for {sort_col}: {sort_err}")

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(report.columns)
        for r in filtered_rows:
            writer.writerow([serialize_val(v) for v in r.values])

        csv_data = output.getvalue().encode("utf-8-sig")
        from urllib.parse import quote
        safe_filename = quote(f"{report_name}.csv")
        return Response(
            csv_data,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{safe_filename}"},
        )
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route("/export/trades", methods=["GET"])
@require_capability(CAP_VIEW_ASSETS)
def api_export_trades_csv():
    """Export filtered trades to standard CSV."""
    try:
        svc = get_trades_service()
        person_id, _ = get_current_user_scope()
        req_person_id = request.args.get("person_id", type=int)
        if person_id is None and req_person_id is not None:
            person_id = req_person_id

        symbol = (request.args.get("symbol") or "").strip().upper() or None
        channel = (request.args.get("broker") or request.args.get("channel") or "").strip() or None
        side = (request.args.get("side") or "").strip().upper() or None
        search = (request.args.get("search") or "").strip() or None

        scope = get_user_query_scope(person_id=person_id)
        if search:
            scope = replace(scope, search=search)

        if symbol:
            with sqlite3.connect(DATABASE_PATH) as conn:
                sym_rows = conn.execute("SELECT id FROM instruments WHERE symbol = ? OR symbol LIKE ?", (symbol, f"{symbol}.%")).fetchall()
                if sym_rows:
                    scope = replace(scope, instrument_ids=tuple(r[0] for r in sym_rows))
                else:
                    scope = replace(scope, instrument_ids=(-99999,))

        if channel:
            with sqlite3.connect(DATABASE_PATH) as conn:
                acc_rows = conn.execute("SELECT id FROM broker_accounts WHERE broker_code = ? OR display_name = ?", (channel, channel)).fetchall()
                if acc_rows:
                    scope = replace(scope, account_ids=tuple(r[0] for r in acc_rows))
                else:
                    scope = replace(scope, account_ids=(-99999,))

        trade_filters = None
        if side:
            side_map = {"买入": "BUY", "卖出": "SELL", "BUY": "BUY", "SELL": "SELL", "转入": "TRANSFER_IN", "转出": "TRANSFER_OUT"}
            db_side = side_map.get(side, side)
            trade_filters = TradeFilters(side=db_side)

        trades_sort_map = {
            "时间": 0, "book_time": 0, "trade_date": 0,
            "券商": 1, "broker_code": 1, "broker": 1,
            "分类": 2, "category": 2,
            "标的": 3, "symbol": 3,
            "方向": 4, "side": 4,
            "数量": 5, "quantity_e8": 5, "quantity": 5,
            "价格": 6, "price_e8": 6, "price": 6,
            "金额": 7, "amount_e8": 7, "amount": 7,
            "操作类型": 12, "kind": 12,
            "对手方": 13, "counterparty": 13,
            "订单号": 14, "order_id": 14,
        }
        sort_col = request.args.get("sort_col") or "时间"
        sort_dir = (request.args.get("sort_dir") or "desc").lower()
        sort_column_idx = trades_sort_map.get(sort_col, 0)
        descending = (sort_dir != "asc")

        all_rows = []
        page_idx = 0
        while True:
            page_obj = svc.get_trades(
                scope,
                page=page_idx,
                size=1000,
                sort_column=sort_column_idx,
                descending=descending,
                filters=trade_filters,
            )
            all_rows.extend(page_obj.rows)
            if not page_obj.rows or len(all_rows) >= page_obj.total or len(page_obj.rows) < 1000:
                break
            page_idx += 1

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["时间", "券商", "分类", "标的", "方向", "数量", "价格", "金额", "标记", "持仓", "净投入", "成本", "操作类型", "对手方", "订单号", "来源"])
        for r in all_rows:
            vals = r.values if hasattr(r, "values") else ()
            writer.writerow([serialize_val(v) for v in vals])

        csv_data = output.getvalue().encode("utf-8-sig")
        return Response(
            csv_data,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename*=UTF-8''trades_export.csv"},
        )
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@api_v1.route('/charts/history',methods=['GET'])
@require_capability(CAP_VIEW_ASSETS)
def api_shared_history():
    """Same derived service as the native month/year page, scoped before SQL."""
    try:
        import calendar

        from portfolio.services.derived_queries import first_us_trade_day, load_history, trend
        from portfolio.services.web_today import desktop_quote_store, exact_json
        kind=request.args.get('kind','month');year=kind=='year';all_history=kind=='all'
        if kind not in ('month','year','all'):raise ValueError('走势范围必须是month、year或all。')
        period=request.args.get('period',date.today().strftime('%Y' if year else '%Y-%m'))
        if all_history:
            scope=get_user_query_scope(as_of=date.today(),person_id=request.args.get('person_id',type=int))
            scope=replace(scope,start_date=None,search=request.args.get("search", ""))
            scope=asset_filter_scope(get_analytics_service(), scope, broker_param="asset_broker", ticker_param="asset_ticker")
            first=first_us_trade_day(DATABASE_PATH,scope) or date(2025,1,1)
            last=date.today()
            if last<first:last=first
            period=f'{first.isoformat()} ~ {last.isoformat()}'
        elif year:
            first,last=date(int(period),1,1),date(int(period),12,31)
            scope=get_user_query_scope(as_of=max(first,min(last,date.today())),person_id=request.args.get('person_id',type=int))
            scope=replace(scope,start_date=None,search=request.args.get("search", ""))
            scope=asset_filter_scope(get_analytics_service(), scope, broker_param="asset_broker", ticker_param="asset_ticker")
        else:
            y,m=map(int,period.split('-'));first,last=date(y,m,1),date(y,m,calendar.monthrange(y,m)[1])
            scope=get_user_query_scope(as_of=max(first,min(last,date.today())),person_id=request.args.get('person_id',type=int))
            scope=replace(scope,start_date=None,search=request.args.get("search", ""))
            scope=asset_filter_scope(get_analytics_service(), scope, broker_param="asset_broker", ticker_param="asset_ticker")
        quotes=desktop_quote_store();quotes.source=DATABASE_PATH
        from portfolio.services.derived_store import DerivedStore
        if not DerivedStore(DATABASE_PATH).readiness()['ready']:
            rows,state=load_history(DATABASE_PATH,quotes,scope,first,last)
            return jsonify({'status':'ok','chart':{'title':period+' 历史走势','series':[],'note':state.get('message','尚无已发布历史数据，请查看任务状态。'),'boundaries':[]},
                            'cache':state,'channels':[],'tickers':[]})
        from portfolio.services.derived_queries import historical_analytics
        from portfolio.ui.monthly_realtime_page import get_period_opening_pnl
        analytics=historical_analytics(DATABASE_PATH,scope,first,last)
        channels=request.args.getlist('channel') or None
        ticker=request.args.get('ticker') or None
        rows,state=load_history(DATABASE_PATH,quotes,scope,first,last,aggregate=True,channels=channels,ticker=ticker)
        mode=request.args.get('mode','cumulative')
        if mode not in ('cumulative','intraday'):raise ValueError('未知走势模式。')
        zero_base_raw=request.args.get('zero_base','1').strip().lower()
        zero_base=zero_base_raw not in ('0','false','no')
        chart,state=trend(DATABASE_PATH,quotes,analytics,period,year=year,all_history=all_history,start_date=first if all_history else None,end_date=last if all_history else None,channels=channels,ticker=ticker,mode=mode,history_data=(rows,state))
        opening_pnl=Decimal(0) if all_history else get_period_opening_pnl(analytics,period,is_year=year,channels=channels,ticker=ticker)
        effective_base_pnl=Decimal(0) if (all_history or zero_base or mode!='cumulative') else opening_pnl
        series_payload=[
            {
                'name':s.name,
                'points':[(k,(Decimal(str(v))+effective_base_pnl) if (v is not None and mode=='cumulative') else v) for k,v in s.points]
            }
            for s in chart.series
        ]
        if state.get('baseline_state')=='REPORT_PENDING':
            from portfolio.services.derived_maintenance import schedule_changed
            schedule_changed(DATABASE_PATH)
        daily=analytics.reports['每日持仓收益'].rows
        return jsonify(exact_json({'status':'ok','chart':{'title':chart.title,'series':series_payload,
                     'note':chart.note,'boundaries':chart.vertical_lines,'x_ticks':chart.x_ticks,
                     'x_labels':chart.x_labels,'calendar_axis':chart.calendar_axis,'line_width':chart.line_width,'break_keys':chart.break_keys,
                     'zero_base':zero_base,'opening_pnl':opening_pnl},'cache':state,
                     'channels':sorted({r.values[1] for r in daily}),'tickers':sorted({r.values[3] for r in daily})}))
    except (ValueError,TypeError) as exc:return jsonify({'status':'error','message':str(exc)}),400
    except Exception:
        logger.exception('Shared historical trend failed')
        return jsonify({'status':'error','message':'历史派生数据读取失败，请检查初始化、缓存状态及服务器日志。'}),500


@api_v1.route('/system/derived',methods=['GET'])
@require_capability(CAP_MANAGE_USERS)
def api_derived_status():
    from portfolio.services.derived_store import DerivedStore
    return jsonify({'status':'ok','derived':DerivedStore(DATABASE_PATH).status()})


@api_v1.route('/system/derived-progress',methods=['GET'])
@require_capability(CAP_VIEW_ASSETS)
def api_derived_progress():
    # Only generic task counters/status; no owner names, IDs or asset values.
    from portfolio.domain.live_quotes import UTC, market_trade_day
    from portfolio.services.derived_maintenance import maintenance_status
    from portfolio.services.intraday_pipeline import pipeline_status
    from portfolio.services.web_today import desktop_quote_store
    status=maintenance_status(DATABASE_PATH)
    _,days,halves,_=desktop_quote_store().load(datetime.now(UTC))
    return jsonify({'status':'ok',**status,'market_day':market_trade_day(datetime.now(UTC),days,halves).isoformat(),
                    'intraday':pipeline_status(DATABASE_PATH)})

# Isolated read-only query center. Legacy /trades clients remain compatible.
from portfolio.web.trade_center_api import register as register_trade_center

register_trade_center(api_v1)
