"""Today's movement for currently held securities; no historical/source mutation."""
from decimal import Decimal, localcontext

from portfolio.domain.analytics import Report, ReportRow, ratio, strict_sum
from portfolio.domain.live_quotes import NY, SESSION_LABELS
from portfolio.engine.close_baseline import previous_trading_day, trusted_close, valid_opening, admissible_close
from portfolio.engine.holdings import MIN_OPEN_QUANTITY

_BROKER_CN_TO_CODE = {
    '长桥': 'LONGBRIDGE',
    '第一证券': 'FIRSTRADE',
    '嘉信': 'SCHWAB',
    'BBAE': 'BBAE',
}


def day_split_factor(analytics, day, account_id, instrument_id, broker_hint=''):
    """计算指定标的和账户在目标交易日生效的拆/并股累乘系数（新股数 / 旧股数）。

    例如 1 合 16 并股返回 Decimal(1) / Decimal(16)，1 拆 8 拆股返回 Decimal(8)。
    无当日生效公司行动时返回 Decimal(1)。
    """
    if not day or instrument_id is None:
        return Decimal(1)
    extras = getattr(analytics, 'extras', None) or {}
    actions = extras.get('corporate_actions') or ()
    if not actions:
        return Decimal(1)
    account_brokers = extras.get('account_brokers') or {}
    raw_broker = account_brokers.get(account_id) or str(broker_hint or '').strip()
    broker_code = _BROKER_CN_TO_CODE.get(raw_broker, raw_broker.upper())
    factor = Decimal(1)
    with localcontext() as ctx:
        ctx.prec = 50
        for action in actions:
            if action.get('record_state', 'ACTIVE') != 'ACTIVE':
                continue
            if action.get('effective_date') != day:
                continue
            if action.get('instrument_id') != instrument_id:
                continue
            scope = str(action.get('broker_scope') or 'ALL').upper()
            if scope != 'ALL' and broker_code and scope != broker_code:
                continue
            if scope != 'ALL' and not broker_code:
                continue
            num = action.get('ratio_numerator')
            den = action.get('ratio_denominator')
            if num and den:
                factor *= Decimal(num) / Decimal(den)
    return factor


def today_holdings(analytics, live, session):
    historical = session is None
    day = analytics.latest_profit_day if historical else (session.end if session.name == 'Overnight' else session.start).astimezone(NY).date().isoformat()
    phase = '收盘' if historical else SESSION_LABELS[session.name]
    expected_close = previous_trading_day(analytics, day) if day else None
    daily = {(r.metadata['account_id'], r.metadata['instrument_id']): r for r in analytics.reports['每日持仓收益'].rows if r.values[0] == day}
    stocks = {(r.metadata['account_id'], r.metadata['instrument_id']): r for r in analytics.reports.get('股票汇总', Report('', (), ())).rows}
    closes = {};close_kinds={}
    for row in analytics.reports.get('行情状态', Report('', (), ())).rows:
        if day and row.values[3] is not None and admissible_close(row.values[1],row.values[2],row.values[4],row.values[5],expected_close):
            key = row.metadata['instrument_id']
            if key not in closes or close_kinds[key]!='DAILY_CLOSE' and row.values[2]=='DAILY_CLOSE':
                closes[key] = (row.values[1], row.values[3])
                close_kinds[key]=row.values[2]
    last_close = max((v[0] for v in closes.values()), default=None)
    unit = '$' if analytics.scope.reporting_currency == 'USD' else '¥'
    with localcontext() as ctx:
        ctx.prec = 50
        result = []
        seen_keys = set()
        total_mv = strict_sum(r.values[5] for r in live.rows if r.values[3] is not None and r.values[3] >= MIN_OPEN_QUANTITY)
        for row in live.rows:
            v, meta = row.values, dict(row.metadata)
            if v[3] is not None and v[3] < MIN_OPEN_QUANTITY:
                continue
            key = (meta['account_id'], meta['instrument_id'])
            seen_keys.add(key)
            current = daily.get(key)
            previous, baseline_day = None, None
            pre_split_baseline = False
            if current and current.values[5] is not None and current.values[5] > 0 and current.values[15] is not None:
                previous = current.values[15] / current.values[5]
                baseline_day = '该交易日期初收盘基准'
                pre_split_baseline = True
            elif analytics.scope.reporting_currency == 'USD':
                close = closes.get(meta['instrument_id'])
                if close and close[0] == last_close:
                    baseline_day, previous = close
                    pre_split_baseline = bool(day and close[0] < day)
                elif not historical and trusted_close(meta, expected_close):
                    previous, baseline_day = meta.get('historical_price'), analytics.latest_profit_day
                    pre_split_baseline = bool(day and meta.get('valuation_date') and meta['valuation_date'] < day)
            usable = (meta.get('valuation_source') in ('DAILY_CLOSE', 'ESTIMATE_CLOSE') and meta.get('valuation_date') == day) if historical else meta.get('live_session') == phase
            if not historical and current and not valid_opening(current, expected_close):
                previous = None
            split_factor = day_split_factor(analytics, day, meta['account_id'], meta['instrument_id'], v[0])
            if previous is not None and pre_split_baseline and split_factor != Decimal(1):
                # 当日拆/并股生效时，将前一日未复权昨收价折算到当日股本口径（并股乘倍数、拆股除倍数）
                previous = previous / split_factor
                meta['split_factor'] = split_factor
            price = v[4] if usable else None
            profit = None
            today_cost_basis = None
            if usable and v[3] is not None:
                if current:
                    opening, bought, sold = current.values[15:18]
                    if opening is not None and bought is not None:
                        today_cost_basis = opening + bought
                    if historical:
                        profit = current.values[19] if current.values[8] == v[3] else None
                    elif valid_opening(current, expected_close) and price is not None and all(x is not None for x in (opening, bought, sold)):
                        profit = v[3] * price - opening - bought + sold
                elif not historical and previous is not None and price is not None:
                    profit = v[3] * (price - previous)
                    if previous > 0:
                        today_cost_basis = v[3] * previous
            is_today_new_buy = bool(
                current
                and (current.values[5] is None or current.values[5] == 0)
                and current.values[16] is not None
                and current.values[16] > 0
            )
            if is_today_new_buy:
                if profit is not None and today_cost_basis is not None and today_cost_basis > 0:
                    change = ratio(profit, today_cost_basis)
                else:
                    change = None
            elif price is not None and previous is not None:
                change = ratio(price - previous, previous)
            else:
                change = None
            meta.update(trading_day=day, previous_close_day=baseline_day, today_pnl=profit, current_asset=v[5],
                        today_cost_basis=today_cost_basis, is_today_new_buy=is_today_new_buy,
                        today_formula='实时市值－上一收盘市值－当日买入金额＋当日卖出金额；仅当前仍持有的标的，包含这些标的当日已发生的买卖现金流。',
                        completeness='COMPLETE' if profit is not None else 'INCOMPLETE')
            channel = {'LONGBRIDGE': '长桥', 'FIRSTRADE': '第一证券', 'SCHWAB': '嘉信'}.get(str(v[0]).upper(), v[0])
            stock = stocks.get(key)
            realized = stock.values[15] if stock else 0
            lifetime = v[10] + realized if v[10] is not None and realized is not None else None
            cost = v[6]
            recovery = (cost - price) / price if cost is not None and price is not None and price > 0 and cost > price else None
            prop_val = (v[5] / total_mv) if (total_mv and total_mv > 0 and v[5] is not None) else None
            result.append(ReportRow((channel, v[2], v[3], previous, price, change, profit,
                                     phase if usable else '等待报价', v[-2] if not historical else day or '—', v[6], lifetime, v[5], recovery, prop_val), meta))

        # 纳入当日已全清仓但当日发生卖出/平仓盈亏的标的（如当日卖光 NVD）
        for key, current in daily.items():
            if key in seen_keys:
                continue
            end_qty = current.values[8]
            if end_qty is not None and end_qty >= MIN_OPEN_QUANTITY:
                continue
            sold_qty = current.values[7]
            op_count = current.values[18]
            is_closed_today = (
                current.values[4] == '当日已清仓'
                or (sold_qty is not None and sold_qty > 0)
                or (op_count is not None and op_count > 0)
            )
            if not is_closed_today:
                continue
            opening, bought, sold = current.values[15:18]
            open_qty = current.values[5]
            previous, baseline_day = None, None
            pre_split_baseline = False
            if open_qty is not None and open_qty > 0 and opening is not None:
                previous = opening / open_qty
                baseline_day = '该交易日期初收盘基准'
                pre_split_baseline = True
            elif analytics.scope.reporting_currency == 'USD':
                close = closes.get(key[1])
                if close and close[0] == last_close:
                    baseline_day, previous = close
                    pre_split_baseline = bool(day and close[0] < day)
            if not historical and open_qty is not None and open_qty > 0 and not valid_opening(current, expected_close):
                previous = None
            closed_split_factor = day_split_factor(analytics, day, key[0], key[1], current.values[1])
            if previous is not None and pre_split_baseline and closed_split_factor != Decimal(1):
                previous = previous / closed_split_factor

            stock = stocks.get(key)
            sell_price = (sold / sold_qty) if (sold_qty is not None and sold_qty > 0 and sold is not None) else (
                stock.values[5] if stock and len(stock.values) > 5 else None
            )
            profit = None
            if historical:
                profit = current.values[19]
            elif all(x is not None for x in (opening, bought, sold)):
                if (open_qty is None or open_qty == 0) or valid_opening(current, expected_close):
                    profit = Decimal(0) - opening - bought + sold

            today_cost_basis = (opening + bought) if (opening is not None and bought is not None) else None
            is_closed_new_buy = bool(
                (open_qty is None or open_qty == 0)
                and bought is not None
                and bought > 0
            )
            if is_closed_new_buy and profit is not None and today_cost_basis is not None and today_cost_basis > 0:
                change = ratio(profit, today_cost_basis)
            elif sell_price is not None and previous is not None and previous > 0:
                change = ratio(sell_price - previous, previous)
            elif bought is not None and bought > 0 and sold is not None and (open_qty is None or open_qty == 0):
                change = ratio(sold - bought, bought)
            else:
                change = None

            channel = {'LONGBRIDGE': '长桥', 'FIRSTRADE': '第一证券', 'SCHWAB': '嘉信'}.get(str(current.values[1]).upper(), current.values[1])
            lifetime = stock.values[15] if stock and len(stock.values) > 15 else profit
            c_meta = dict(current.metadata)
            c_meta.update(
                account_id=key[0],
                instrument_id=key[1],
                trading_day=day,
                previous_close_day=baseline_day,
                today_pnl=profit,
                current_asset=Decimal(0),
                today_cost_basis=today_cost_basis,
                closed_today=True,
                today_formula='当日已全清仓收益 = 0 － 上一收盘市值 － 当日买入金额 ＋ 当日卖出金额。',
                completeness='COMPLETE' if profit is not None else 'INCOMPLETE',
            )
            result.append(ReportRow(
                (channel, current.values[3], Decimal(0), previous, sell_price, change, profit,
                 '当日已清仓', day or '—', None, lifetime, Decimal(0), None, None),
                c_meta,
            ))

    note = f'交易日：{day or "无数据"} · {phase}{"历史收盘数据" if historical else "实时估值，每10秒刷新"}。包含当前仍持有及当日已全清仓标的；今日涨跌幅按当日持仓口径计算（昨日持仓按昨收基准，今日新建仓按当日买入均价/成本基准，含当日买卖现金流）；缺少报价/基准显示—；当前市值沿用实时/参考估值，参考价口径见行情状态。'
    if any(r.metadata.get('valuation_source') == 'ESTIMATE_CLOSE' for r in live.rows):
        note += ' 含本机历史估值，非正式收盘数据。'
    if historical:
        selected = analytics.scope.as_of.isoformat()
        note = f'所选日期：{selected} · 有效收盘日：{day or "无数据"}。' + ('所选日无收盘收益记录，展示最近有效收盘数据。' if selected != day else '') + note
    return Report('今日盈亏', ('渠道', 'Ticker', '持仓数量', f'昨收价({unit})', f'最新价({unit})', '今日涨跌幅', f'今日盈亏({unit})', '行情时段', '报价时间', f'成本价({unit})', f'累计盈亏({unit})', f'当前市值({unit})', '回本涨幅', '占比'), tuple(result), note)


def align_with_intraday_history(report, history):
    """方案A：当未连接实时行情时，若目标交易日已落库五分钟分时走势，将持仓报表对齐至最新五分钟估值点。"""
    if not history or not report or not report.rows:
        return report
    valid_points = [
        (stamp, phase, rows)
        for stamp, phase, rows in history
        if any(r.get('pnl') is not None for r in rows)
    ]
    if not valid_points:
        return report
    latest_stamp, latest_phase, latest_rows = valid_points[-1]
    from collections import defaultdict
    from zoneinfo import ZoneInfo
    zone = ZoneInfo('Asia/Shanghai')
    time_str = latest_stamp.astimezone(zone).strftime('%H:%M')
    acc_inst = defaultdict(lambda: {'pnl': Decimal(0), 'qty': Decimal(0), 'mv': None, 'candle_price': None})
    for r in latest_rows:
        key = (r.get('account_id'), r.get('instrument_id'))
        if r.get('pnl') is not None:
            acc_inst[key]['pnl'] += Decimal(r['pnl'])
        if r.get('quantity') is not None:
            acc_inst[key]['qty'] += Decimal(r['quantity'])
        if r.get('market_value') is not None:
            acc_inst[key]['mv'] = (acc_inst[key]['mv'] or Decimal(0)) + Decimal(r['market_value'])
        if r.get('candle_price') is not None:
            acc_inst[key]['candle_price'] = Decimal(r['candle_price'])
        elif r.get('price') is not None:
            acc_inst[key]['candle_price'] = Decimal(r['price'])

    with localcontext() as ctx:
        ctx.prec = 50
        new_rows = []
        for row in report.rows:
            v, meta = list(row.values), dict(row.metadata)
            if meta.get('closed_today'):
                new_rows.append(ReportRow(tuple(v), meta))
                continue
            key = (meta.get('account_id'), meta.get('instrument_id'))
            pt = acc_inst.get(key)
            if pt is not None:
                qty = pt['qty'] if pt['qty'] > 0 else v[2]
                mv = pt['mv']
                pnl = pt['pnl']
                price = pt['candle_price']
                if price is None and mv is not None and qty and qty > 0:
                    price = mv / qty
                if price is None and v[3] is not None and qty and qty > 0:
                    price = v[3] + pnl / qty
                prev = v[3]
                basis = meta.get('today_cost_basis')
                if meta.get('is_today_new_buy') and pnl is not None and basis is not None and basis > 0:
                    chg = ratio(pnl, basis)
                else:
                    chg = ratio(price - prev, prev) if (price is not None and prev is not None) else None
                if mv is None and price is not None and qty is not None:
                    mv = qty * price
                old_mv = v[11]
                diff_mv = (mv - old_mv) if (mv is not None and old_mv is not None) else Decimal(0)
                new_lifetime = (v[10] + diff_mv) if v[10] is not None else None
                recovery = (v[9] - price) / price if v[9] is not None and price is not None and price > 0 and v[9] > price else None

                v[2] = qty
                if price is not None:
                    v[4] = price
                v[5] = chg
                v[6] = pnl
                v[7] = '五分钟分时'
                v[8] = time_str
                v[10] = new_lifetime
                v[11] = mv
                v[12] = recovery
                meta.update(today_pnl=pnl, current_asset=mv, valuation_time=time_str)
            new_rows.append(ReportRow(tuple(v), meta))

        total_mv = strict_sum(r.values[11] for r in new_rows if isinstance(r.values[11], Decimal))
        for i, row in enumerate(new_rows):
            v, meta = list(row.values), dict(row.metadata)
            mv = v[11]
            prop_val = (mv / total_mv) if (total_mv and total_mv > 0 and mv is not None) else None
            v[13] = prop_val
            new_rows[i] = ReportRow(tuple(v), meta)

        day_str = next((r.metadata.get('trading_day') for r in new_rows if r.metadata.get('trading_day')), '')
        note = f'估值日：{day_str or "当日"} · 五分钟分时估值（截至 {time_str} 北京时间）。已与下方分时走势图严格对齐最新点。'
        return Report(report.name, report.columns, tuple(new_rows), note)


def today_summary(rows):
    with localcontext() as ctx:
        ctx.prec = 50
        profit = strict_sum(r.values[6] for r in rows)
        value = strict_sum(
            Decimal(0)
            if r.values[2] == 0
            else (r.values[2] * r.values[4] if r.values[2] is not None and r.values[4] is not None else None)
            for r in rows
        )
        rates = {}
        for row in rows:
            rates.setdefault(row.values[1], row.values[5])
        up = sum(v is not None and v > 0 for v in rates.values())
        down = sum(v is not None and v < 0 for v in rates.values())
        flat = sum(v is not None and v == 0 for v in rates.values())
        unknown = sum(v is None for v in rates.values())
        return profit, ratio(profit, value - profit if value is not None and profit is not None else None), up, down, flat, unknown


def intraday_scope_parts(items):
    """Describe the saved point's scope; never turn missing P&L into zero."""
    if not items:return {'current_holdings':None,'closed_today':None,'other':None}
    groups={'current_holdings':[],'closed_today':[],'other':[]}
    with localcontext() as ctx:
        ctx.prec=50
        for item in items:
            quantity=Decimal(item['quantity']) if item.get('quantity') is not None else None
            key='current_holdings' if quantity is not None and quantity>=MIN_OPEN_QUANTITY else 'closed_today' if quantity==0 else 'other'
            groups[key].append(Decimal(item['pnl']) if item['pnl'] is not None else None)
        return {key:strict_sum(values) for key,values in groups.items()}


def channel_summary(rows):
    """Exact channel totals; reference valuations stay available without live quotes."""
    with localcontext() as ctx:
        ctx.prec = 50
        groups = {}
        for row in rows:
            groups.setdefault(row.values[0], []).append(row)
        return tuple((channel, strict_sum(r.values[6] for r in group),
                      strict_sum(r.metadata.get('current_asset') for r in group))
                     for channel, group in sorted(groups.items()))


def today_summary_row(rows, columns, channel=None):
    """Shared display total for the filtered holdings, never a synthetic trade."""
    with localcontext() as ctx:
        ctx.prec = 50
        values = [None] * len(columns)
        values[0] = f'{channel} 汇总' if channel else '全部渠道汇总'
        values[6], values[5] = today_summary(rows)[:2]
        values[10] = strict_sum(row.values[10] for row in rows)
        values[11] = strict_sum(row.values[11] for row in rows)
        return ReportRow(tuple(values), {'display_summary': True})


def lifetime_summary(analytics, live):
    """All trades through the selected date, including fully closed securities."""
    with localcontext() as ctx:
        ctx.prec = 50
        groups = {}
        for row in live.rows:
            channel = {'LONGBRIDGE': '长桥', 'FIRSTRADE': '第一证券', 'SCHWAB': '嘉信'}.get(str(row.values[0]).upper(), row.values[0])
            groups.setdefault(channel, [[], []])[1].append(row.values[10])
        for row in analytics.reports.get('清仓收益', Report('', (), ())).rows:
            channel = {'LONGBRIDGE': '长桥', 'FIRSTRADE': '第一证券', 'SCHWAB': '嘉信'}.get(str(row.values[0]).upper(), row.values[0])
            groups.setdefault(channel, [[], []])[0].append(row.values[7])
        result = {}
        for channel, (closed, opened) in groups.items():
            realized, floating = strict_sum(closed), strict_sum(opened)
            result[channel] = (realized, floating, realized + floating if realized is not None and floating is not None else None)
        return result


def lifetime_total(totals, channel=None):
    with localcontext() as ctx:
        ctx.prec = 50
        return strict_sum(v[2] for key, v in totals.items() if channel is None or key == channel) if totals else None


def merge_today_rows_by_ticker(rows):
    """不分券商渠道，按股票代码（Ticker）归类合并今日盈亏明细行（纯 Decimal 计算）。"""
    if not rows:
        return ()

    grouped = {}
    for row in rows:
        tk = str(row.values[1] or "").strip().upper()
        if not tk:
            continue
        grouped.setdefault(tk, []).append(row)

    with localcontext() as ctx:
        ctx.prec = 50
        merged = []
        for tk, group in grouped.items():
            if len(group) == 1:
                merged.append(group[0])
                continue

            channels = list(
                dict.fromkeys(
                    str(r.values[0] or "").strip()
                    for r in group
                    if str(r.values[0] or "").strip()
                )
            )
            channel_disp = " / ".join(channels) if channels else "—"

            qty_sum = strict_sum(r.values[2] for r in group)
            previous = next((r.values[3] for r in group if r.values[3] is not None), None)

            open_rows = [r for r in group if r.values[2] is not None and r.values[2] > 0]
            price = next((r.values[4] for r in open_rows if r.values[4] is not None), None)
            if price is None:
                price = next((r.values[4] for r in group if r.values[4] is not None), None)

            profit = strict_sum(r.values[6] for r in group)
            basis_vals = [r.metadata.get("today_cost_basis") for r in group if r.metadata.get("today_cost_basis") is not None]
            basis_sum = sum(basis_vals, Decimal(0)) if basis_vals and len(basis_vals) == len(group) else None
            all_new_buy = all(bool(r.metadata.get("is_today_new_buy")) for r in group)
            if all_new_buy and profit is not None and basis_sum is not None and basis_sum > 0:
                change = ratio(profit, basis_sum)
            elif price is not None and previous is not None and previous > 0:
                change = ratio(price - previous, previous)
            else:
                change = next((r.values[5] for r in group if r.values[5] is not None), None)

            session_label = next(
                (r.values[7] for r in open_rows if r.values[7] and r.values[7] != "当日已清仓"),
                None,
            )
            if session_label is None:
                session_label = next((r.values[7] for r in group if r.values[7]), "当日已清仓")

            quote_time = next(
                (r.values[8] for r in group if r.values[8] and r.values[8] != "—"),
                "—",
            )

            # 加权平均成本价：仅对持有中行加权，若任意持有中行缺失成本价则返回 None
            cost = None
            if open_rows and all(r.values[9] is not None for r in open_rows):
                open_qty = strict_sum(r.values[2] for r in open_rows)
                if open_qty is not None and open_qty > 0:
                    total_cost_amt = sum((r.values[2] * r.values[9] for r in open_rows), Decimal(0))
                    cost = ratio(total_cost_amt, open_qty)

            lifetime = strict_sum(r.values[10] for r in group)
            mv = strict_sum(r.values[11] for r in group)
            recovery = (
                (cost - price) / price
                if cost is not None and price is not None and price > 0 and cost > price
                else None
            )
            prop_val = strict_sum(r.values[13] for r in group)

            first_meta = dict(group[0].metadata)
            first_meta.update(
                today_pnl=profit,
                current_asset=mv,
                today_cost_basis=basis_sum,
                closed_today=(qty_sum == 0 if qty_sum is not None else False),
                merged_by_stock=True,
                merged_channels=tuple(channels),
            )
            merged.append(
                ReportRow(
                    (
                        channel_disp,
                        tk,
                        qty_sum,
                        previous,
                        price,
                        change,
                        profit,
                        session_label,
                        quote_time,
                        cost,
                        lifetime,
                        mv,
                        recovery,
                        prop_val,
                    ),
                    first_meta,
                )
            )
        return tuple(merged)
