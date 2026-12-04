"""全账本盈亏扣除交易手续费（长桥 / BBAE 7月起 / 第一证券免佣 / 嘉信净额防重扣）单元测试。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from portfolio.domain.analytics import Event, Price, Snapshot
from portfolio.domain.models import Ledger, QueryScope
from portfolio.engine.fees import event_cash_amount, event_deductible_fee
from portfolio.engine.holdings import position_reports
from portfolio.engine.performance import performance
from portfolio.engine.replay import replay
from portfolio.engine.scalping import scalping


def _make_event(
    eid: int,
    account_id: int,
    day: str,
    side: str,
    qty: str,
    price: str,
    fees_e8: int | None,
    *,
    kind: str = "MARKET_TRADE",
) -> Event:
    q = Decimal(qty)
    p = Decimal(price)
    amt = q * p
    return Event(
        id=eid,
        source_id=1000 + eid,
        person_id=1,
        account_id=account_id,
        instrument_id=10,
        day=day,
        time=f"{day} 10:00:00",
        sequence=eid,
        side=side,
        quantity=q,
        amount=amt,
        price=p,
        kind=kind,
        metadata={"fees_e8": fees_e8, "business_date": day},
    )


def test_event_deductible_fee_and_cash_amount_rules():
    """验证各券商扣费规则：长桥实扣、BBAE 7月前免费/7月起1元、第一证券0、嘉信净额0、划转0。"""
    # 1. 长桥：按 fees_e8 扣减；缺失 fees_e8 暂按 0
    lb_buy = _make_event(1, 1, "2026-12-01", "BUY", "10", "100", 200_000_000)
    lb_sell_nofee = _make_event(2, 1, "2026-12-03", "SELL", "10", "110", None)
    assert event_deductible_fee(lb_buy, "LONGBRIDGE") == Decimal("2")
    assert event_cash_amount(lb_buy, "LONGBRIDGE") == Decimal("1002")
    assert event_deductible_fee(lb_sell_nofee, "LONGBRIDGE") == Decimal("0")
    assert event_cash_amount(lb_sell_nofee, "LONGBRIDGE") == Decimal("1100")

    # 2. BBAE：2026-07-01 之前 0；2026-07-01 起优先 fees_e8，缺失兜底 1
    bbae_june = _make_event(3, 2, "2026-06-30", "BUY", "10", "50", None)
    bbae_july_exact = _make_event(4, 2, "2026-07-01", "BUY", "10", "50", 100_000_000)
    bbae_july_fallback = _make_event(5, 2, "2026-07-02", "SELL", "10", "60", None)
    assert event_deductible_fee(bbae_june, "BBAE") == Decimal("0")
    assert event_cash_amount(bbae_june, "BBAE") == Decimal("500")
    assert event_deductible_fee(bbae_july_exact, "BBAE") == Decimal("1")
    assert event_cash_amount(bbae_july_exact, "BBAE") == Decimal("501")
    assert event_deductible_fee(bbae_july_fallback, "BBAE") == Decimal("1")
    assert event_cash_amount(bbae_july_fallback, "BBAE") == Decimal("599")

    # 3. 第一证券（免佣忽略零星规费）与 嘉信（amount 已扣规费，不重扣）
    ft_sell = _make_event(6, 3, "2026-10-01", "SELL", "10", "50", 2_000_000)
    sw_sell = _make_event(7, 4, "2026-10-01", "SELL", "10", "50", 4_000_000)
    assert event_deductible_fee(ft_sell, "FIRSTRADE") == Decimal("0")
    assert event_deductible_fee(sw_sell, "SCHWAB") == Decimal("0")

    # 4. 划转不扣费
    transfer = _make_event(8, 1, "2026-10-01", "BUY", "10", "50", 100_000_000, kind="OWNER_TRANSFER")
    assert event_deductible_fee(transfer, "LONGBRIDGE") == Decimal("0")


def test_replay_holdings_performance_end_to_end_fee_closure():
    """端到端闭环：持仓成本、浮动盈亏、清仓收益、每日/每月收益均严格扣除手续费且无 DQ018。"""
    scope = QueryScope(as_of=date(2026, 12, 2), ledger=Ledger.PERSON, person_ids=(1,))
    accounts = {1: {"id": 1, "broker_code": "LONGBRIDGE"}}
    persons = {1: {"id": 1, "name": "个人", "enabled": 1}}
    instruments = {10: {"id": 10, "symbol": "AAPL", "category": "正股", "market": "US"}}

    buy_ev = _make_event(1, 1, "2026-12-01", "BUY", "10", "100", 200_000_000)  # 成交1000，费2 -> 成本1002
    sell_ev = _make_event(2, 1, "2026-12-02", "SELL", "10", "110", 200_000_000)  # 成交1100，费2 -> 净回款1098

    prices = [
        Price(10, "2026-12-01", Decimal("110"), "DAILY_CLOSE", "OFFICIAL", 101, None, "RAW"),
        Price(10, "2026-12-02", Decimal("110"), "DAILY_CLOSE", "OFFICIAL", 102, None, "RAW"),
    ]

    # 1. 仅买入当天（2026-12-01）持有中：市值 1100，净投入/成本 1002，浮盈 98（未扣费为 100）
    snap_open = Snapshot(
        scope=QueryScope(as_of=date(2026, 12, 1), ledger=Ledger.PERSON, person_ids=(1,)),
        events=[buy_ev],
        actions=[],
        baselines=[],
        prices=prices[:1],
        accounts=accounts,
        persons=persons,
        instruments=instruments,
        extras={"trading_days": ("2026-12-01",)},
        issues=[],
    )
    pos_open, _, _ = replay(snap_open)
    rep_open = position_reports(snap_open, pos_open)
    row_hold = rep_open["当前持仓"].rows[0]
    assert row_hold.values[5] == Decimal("1100")    # 持仓市值
    assert row_hold.values[6] == Decimal("100.2")   # 持仓成本价 = 1002 / 10
    assert row_hold.values[9] == Decimal("1002")    # 累计净投入
    assert row_hold.values[10] == Decimal("98")     # 持仓盈亏 = 1100 - 1002

    # 2. 次日全清仓（2026-12-02）：清仓收益 = 1098 - 1002 = 96
    snap_closed = Snapshot(
        scope=scope,
        events=[buy_ev, sell_ev],
        actions=[],
        baselines=[],
        prices=prices,
        accounts=accounts,
        persons=persons,
        instruments=instruments,
        extras={"trading_days": ("2026-12-01", "2026-12-02")},
        issues=[],
    )
    _, _, perf_reports, _ = performance(snap_closed)
    pos_closed, _, _ = replay(snap_closed)
    rep_closed = position_reports(snap_closed, pos_closed)
    assert rep_closed["清仓收益"].rows[0].values[7] == Decimal("96")

    # 每日与每月持仓收益严格闭合为 98 + (-2) = 96，且无 DQ018 差异
    daily_rows = perf_reports["每日持仓收益"].rows
    assert [r.values[19] for r in daily_rows] == [Decimal("98"), Decimal("-2")]
    assert perf_reports["每月持仓收益"].rows[0].values[20] == Decimal("96")
    assert not any(iss.code == "DQ018" for iss in snap_closed.issues)

    # 3. 验证每月微操收益保持独立扣费，不会因 replay/performance 扣费而重复扣费
    micro_report, pair_report, _, _ = scalping(snap_closed)
    assert pair_report.rows[0].values[8] == Decimal("2")
    assert micro_report.rows[0].values[11] == Decimal("98")
