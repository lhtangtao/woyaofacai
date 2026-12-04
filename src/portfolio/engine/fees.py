"""全账本交易手续费扣减规则（纯 Decimal 计算，避免对已含费净额渠道重复扣费）。"""
from __future__ import annotations

from decimal import Decimal

from portfolio.domain.analytics import ZERO
from portfolio.domain.models import from_e8

BBAE_FEE_START_DATE = "2026-07-01"
BBAE_DEFAULT_FEE = Decimal("1")


def event_deductible_fee(event, broker_code: str) -> Decimal:
    """计算单笔事件在成本与盈亏重放中需额外扣减的手续费（非负 Decimal）。

    规则：
    - 仅市场成交（MARKET_TRADE）扣费，划转与账面结算不扣费。
    - 长桥（LONGBRIDGE）：扣减账本已核实手续费 fees_e8（缺失时暂按 0）。
    - BBAE：2026-07-01 之前免费（0）；2026-07-01（含）起优先扣减 fees_e8，缺失时按 1 美元/笔兜底。
    - 第一证券（FIRSTRADE）：美股免佣，几分钱监管费忽略不计（0）。
    - 嘉信（SCHWAB）：源流水 amount_e8 已为净额，不再重复扣减（0）。
    """
    if getattr(event, "kind", None) != "MARKET_TRADE":
        return ZERO

    broker = str(broker_code or "").strip().upper()
    meta = event.metadata if isinstance(getattr(event, "metadata", None), dict) else {}
    fees_e8 = meta.get("fees_e8")
    raw_fee = abs(from_e8(fees_e8)) if fees_e8 is not None else None

    if broker == "LONGBRIDGE":
        return raw_fee if raw_fee is not None else ZERO

    if broker == "BBAE":
        day = str(getattr(event, "day", "") or meta.get("business_date") or "")[:10]
        if day and day < BBAE_FEE_START_DATE:
            return ZERO
        return raw_fee if raw_fee is not None else BBAE_DEFAULT_FEE

    # FIRSTRADE（免佣忽略零星规费）与 SCHWAB（源流水已扣减规费）不额外扣费
    return ZERO


def event_cash_amount(event, broker_code: str) -> Decimal | None:
    """返回计入手续费后的事件现金流金额：买入加费、卖出减费，用于成本与盈亏重放。"""
    amt = getattr(event, "amount", None)
    if amt is None:
        return None
    fee = event_deductible_fee(event, broker_code)
    if fee == ZERO:
        return amt
    return (amt + fee) if event.incoming else (amt - fee)
