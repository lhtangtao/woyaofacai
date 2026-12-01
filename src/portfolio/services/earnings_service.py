"""Read-only Longbridge earnings calendar with bounded daily memory caching."""
import calendar
import logging
import time
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from threading import RLock
from zoneinfo import ZoneInfo

from portfolio.domain.us_market_calendar import us_macro_calendar_entries_for_year
from portfolio.paths import quote_cache_path
from portfolio.services.earnings_links import default_target
from portfolio.services.live_quotes import credentials

logger = logging.getLogger(__name__)

# 全年自动注入财报日历的核心宏观焦点标的（美联储议息、非农、CPI、PPI、核心 PCE）
CORE_MACRO_TARGETS = (
    ('FED.MACRO', '美联储利率决议 (FOMC) [宏观焦点]'),
    ('NFP.MACRO', '美国非农就业报告 (NFP) [宏观焦点]'),
    ('CPI.MACRO', '美国 CPI 通胀数据 [宏观焦点]'),
    ('PPI.MACRO', '美国 PPI 生产者物价指数 [宏观焦点]'),
    ('PCE.MACRO', '美国核心 PCE 物价指数 [宏观焦点]'),
)


def followed_companies_path():
    """桌面端与 Web 端/盘后日报共享的「财报日历关注公司」持久化路径。"""
    return quote_cache_path().parent / 'earnings_followed.json'


def load_followed_companies() -> list[str]:
    """读取财报日历共享的关注公司代码列表（如 ['NVDA.US', 'AAPL.US']）。"""
    import json

    p = followed_companies_path()
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding='utf-8'))
        if isinstance(raw, list):
            out = []
            for s in raw:
                sym = str(s or '').strip().upper()
                if sym:
                    if '.' not in sym:
                        sym = f'{sym}.US'
                    if sym not in out:
                        out.append(sym)
            return out
    except Exception as exc:
        logger.debug('读取财报日历关注公司失败: %s', exc)
    return []


def save_followed_companies(symbols) -> list[str]:
    """持久化财报日历关注公司代码列表，供桌面端、Web 端与盘后日报共用。"""
    import json

    cleaned = []
    for s in symbols or ():
        sym = str(s or '').strip().upper()
        if sym:
            if '.' not in sym:
                sym = f'{sym}.US'
            if sym not in cleaned:
                cleaned.append(sym)
    cleaned.sort()
    p = followed_companies_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.tmp')
        tmp.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(p)
    except Exception as exc:
        logger.debug('保存财报日历关注公司失败: %s', exc)
    return cleaned

# 财报子进程超时（秒）：长桥接口超过该时间未返回则终止子进程，保留本机缓存
EARNINGS_SUBPROCESS_TIMEOUT = 25

SHANGHAI = ZoneInfo('Asia/Shanghai')
MARKET_ZONES = {'US': 'America/New_York', 'HK': 'Asia/Hong_Kong', 'SH': 'Asia/Shanghai', 'SZ': 'Asia/Shanghai'}


@dataclass(frozen=True)
class EarningsEvent:
    symbol: str
    name: str
    day: date
    time_label: str
    beijing: str
    content: str = ''
    confirmed_published: bool = False
    verification_source: str = ''
    session_change: float = None
    session_checked_at: datetime | None = None
    session_final: bool = False
    session_status: str = ''
    is_macro: bool = False
    rating: str = ''
    expectations: str = ''
    highlights: str = ''
    macro_ticker: str = ''


def reconciled_events(events, *, year=None, month=None):
    """Verified announcements correct or fill provider events in this month only."""
    import json
    from importlib.resources import files
    verified = json.loads(files('portfolio').joinpath('resources/verified_earnings.json').read_text(encoding='utf-8'))
    events = list(events)
    periods = {(year, month)} if year is not None and month is not None else {(e.day.year, e.day.month) for e in events}
    for item in verified:
        day = date.fromisoformat(item['day'])
        if (day.year, day.month) not in periods:
            continue
        if not any(e.symbol == item['symbol'] and abs((e.day-day).days) <= 1 for e in events):
            phase = item.get('phase', '')
            label = {'Post': '盘后', 'Pre': '盘前', 'Intraday': '盘中'}.get(phase, phase or '时间未公布')
            if item.get('time'):
                label = f"{item['time']} 美东 · {label}"
            elif label and not label.endswith('（美东）'):
                label = f"{label}（美东）"
            events.append(EarningsEvent(
                symbol=item['symbol'],
                name=item.get('name', item['symbol']),
                day=day,
                time_label=label,
                beijing='—',
                content=item.get('highlights', '长桥日历未返回该日程，依据已核实的公司公告/宏观日程补充。'),
                confirmed_published=item.get('confirmed_published', False),
                verification_source=item.get('source', ''),
                is_macro=item.get('is_macro', False),
                rating=item.get('rating', ''),
                expectations=item.get('expectations', ''),
                highlights=item.get('highlights', ''),
                macro_ticker=item.get('macro_ticker', ''),
            ))
    # 自动补充全年高影响美股宏观日程（美联储议息 FOMC、非农 NFP、CPI、PPI、核心 PCE）；
    # 若 verified_earnings.json 同月已有精确核实的同名宏观事件，以核实表为准不重复叠加。
    for p_year, p_month in sorted(periods):
        for m_item in us_macro_calendar_entries_for_year(p_year):
            m_day = m_item['day']
            if m_day.month != p_month:
                continue
            m_sym = m_item['symbol']
            if any(e.symbol == m_sym and abs((e.day - m_day).days) <= 2 for e in events):
                continue
            phase = m_item.get('phase', 'Pre')
            phase_cn = {'Post': '盘后', 'Pre': '盘前', 'Intraday': '盘中'}.get(phase, phase)
            t_str = str(m_item.get('time') or '').strip()
            label = f"{t_str} 美东 · {phase_cn}" if t_str else f"{phase_cn}（美东）"
            bj_txt = '—'
            if t_str and ':' in t_str:
                try:
                    hh, mm = (int(x) for x in t_str.split(':', 1))
                    local = datetime.combine(m_day, datetime.min.time().replace(hour=hh, minute=mm), ZoneInfo('America/New_York'))
                    bj_txt = local.astimezone(SHANGHAI).strftime('%m-%d %H:%M 北京时间')
                except Exception:
                    bj_txt = '—'
            events.append(EarningsEvent(
                symbol=m_sym,
                name=m_item['name'],
                day=m_day,
                time_label=label,
                beijing=bj_txt,
                content=m_item.get('highlights', ''),
                confirmed_published=False,
                verification_source=m_item.get('source', ''),
                is_macro=True,
                rating=m_item.get('rating', 'A+'),
                expectations='',
                highlights=m_item.get('highlights', ''),
                macro_ticker=m_item.get('macro_ticker', 'QQQ.US'),
            ))
    result = {}
    for event in events:
        for item in verified:
            day = date.fromisoformat(item['day'])
            if event.symbol != item['symbol'] or abs((event.day - day).days) > 1:
                continue
            phase = {'Post': '盘后', 'Pre': '盘前', 'Intraday': '盘中'}.get(item['phase'], item.get('phase', '时间未公布'))
            label_phase = f"{item['time']} 美东 · {phase}" if item.get('time') else f"{phase}（美东）"
            old_phase = 'Post' if '盘后' in event.time_label else 'Pre' if '盘前' in event.time_label else 'Intraday' if '盘中' in event.time_label else None
            same_session = event.day == day and old_phase == item['phase']
            change = event.session_change if same_session else None
            # A phase is a window, not an exact release time or earnings-call time.
            hour = 16 if item['phase'] == 'Post' else (8 if item['phase'] == 'Pre' else 10)
            local = datetime.combine(day, datetime.min.time().replace(hour=hour), ZoneInfo('America/New_York'))
            beijing_day = local.astimezone(SHANGHAI).strftime('%m-%d')
            event = replace(
                event,
                day=day,
                time_label=label_phase,
                beijing=beijing_day+' 北京时间（具体时刻未公布）' if not item.get('time') else local.astimezone(SHANGHAI).strftime('%m-%d %H:%M 北京时间'),
                confirmed_published=event.confirmed_published or item.get('confirmed_published', False),
                verification_source=item.get('source', '') if item.get('confirmed_published') or not event.confirmed_published else event.verification_source,
                session_change=change,
                session_checked_at=event.session_checked_at if same_session else None,
                session_final=event.session_final if same_session else False,
                is_macro=item.get('is_macro', getattr(event, 'is_macro', False)),
                rating=item.get('rating', getattr(event, 'rating', '')),
                expectations=item.get('expectations', getattr(event, 'expectations', '')),
                highlights=item.get('highlights', getattr(event, 'highlights', '')),
                macro_ticker=item.get('macro_ticker', getattr(event, 'macro_ticker', '')),
            )
            break
        if event.beijing == '—' and (event.symbol.endswith('.US') or getattr(event, 'is_macro', False)) and any(p in event.time_label for p in ('盘前', '盘后', '盘中')):
            hour = 16 if '盘后' in event.time_label else 8 if '盘前' in event.time_label else 10
            local = datetime.combine(event.day, datetime.min.time().replace(hour=hour), ZoneInfo('America/New_York'))
            event = replace(event, beijing=local.astimezone(SHANGHAI).strftime('%m-%d')+' 北京时间')
        key = (event.symbol, event.day, event.time_label)
        previous = result.get(key)
        if previous is None or event.session_change is not None or previous.session_change is None:
            result[key] = event
    return tuple(sorted(result.values(), key=lambda e: (e.day, e.symbol)))


def release_status(event, now=None):
    if getattr(event, 'is_macro', False):
        now = now or datetime.now(timezone.utc)
        ny = now.astimezone(ZoneInfo('America/New_York'))
        if ny.date() < event.day:
            return '待发布（宏观日程）'
        elif ny.date() == event.day:
            if '盘前' in event.time_label and (ny.hour < 8 or (ny.hour == 8 and ny.minute < 30)):
                return '待发布（盘前 08:30）'
            elif '14:00' in event.time_label and ny.hour < 14:
                return '待发布（盘中 14:00）'
            elif '10:00' in event.time_label and ny.hour < 10:
                return '待发布（盘初 10:00）'
            elif '13:00' in event.time_label and ny.hour < 13:
                return '待发布（盘中 13:00）'
            return '已发布（宏观数据）'
        return '已发布（历史宏观数据）'

    if event.confirmed_published:
        return '已发布（长桥实际财报确认）' if event.verification_source.startswith('longbridge:') else '已发布（公司公告确认）'
    if event.session_change is not None and event.session_final:
        return '已发布（行情时段已确认）'
    now = now or datetime.now(timezone.utc)
    market = event.symbol.rsplit('.', 1)[-1]
    local = now.astimezone(ZoneInfo(MARKET_ZONES.get(market, 'America/New_York')))
    if local.date() < event.day:
        return '待发布'
    if local.date() == event.day and '盘后' in event.time_label and local.hour < 16:
        return '待发布（盘后）'
    if local.date() == event.day and '盘前' in event.time_label and local.hour < 9:
        return '待发布（盘前）'
    return '发布状态待确认'


@dataclass(frozen=True)
class EarningsMonth:
    events: tuple
    fetched_at: datetime
    warning: str = ''
    coverage_events: tuple = ()
    coverage_warning: str = ''


def session_window(event):
    from datetime import time
    if getattr(event, 'is_macro', False):
        if '盘前' in event.time_label:
            start, end = time(4), time(9, 30)
        elif '盘后' in event.time_label:
            start, end = time(16), time(20)
        else:
            start, end = time(9, 30), time(16)
        zone = ZoneInfo('America/New_York')
        return datetime.combine(event.day, start, zone), datetime.combine(event.day, end, zone)

    if not event.symbol.endswith('.US'):
        return None
    if '盘前' in event.time_label:
        start, end = time(4), time(9, 30)
    elif '盘后' in event.time_label:
        start, end = time(16), time(20)
    else:
        return None
    zone = ZoneInfo('America/New_York')
    return datetime.combine(event.day, start, zone), datetime.combine(event.day, end, zone)


def session_refresh_due(event, now=None):
    now = now or datetime.now(timezone.utc)
    window = session_window(event)
    if not window or now < window[0]:
        return False
    if event.session_change is not None and event.session_final:
        return False
    # Live sessions update once a minute; missing historical data retries every 5 minutes.
    delay = 60 if now < window[1] else 300
    return event.session_checked_at is None or (now-event.session_checked_at).total_seconds() >= delay


def parse_event(info, market):
    import re
    symbol = str(getattr(info, 'symbol', '')).upper()
    if not symbol:
        return None
    if '.' not in symbol:
        symbol += '.'+market
    raw_date = str(getattr(info, 'date', ''))
    match = re.search(r'(\d{4})[.-](\d{2})[.-](\d{2})', raw_date)
    if not match:
        return None
    try:
        day = date(*map(int, match.groups()))
    except ValueError:
        return None
    phase = str(getattr(info, 'date_type', '')).strip()
    label = {'Pre': '盘前', 'Post': '盘后', 'Intraday': '盘中', 'BMO': '盘前', 'AMC': '盘后'}.get(phase, phase or '时间未公布')
    # Generic event timestamps can be date placeholders. Only an explicit
    # financial_market_time clock is treated as an announced release time.
    clock = str(getattr(info, 'financial_market_time', '')).strip()
    exact = re.fullmatch(r'([01]\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?', clock)
    beijing = '—'
    if exact:
        local = datetime.combine(day, datetime.strptime(clock[:5], '%H:%M').time(), ZoneInfo(MARKET_ZONES[market]))
        label = clock[:5]+' '+('美东' if market == 'US' else '当地')+(' · '+label if phase else '')
        beijing = local.astimezone(SHANGHAI).strftime('%m-%d %H:%M')+' 北京时间'
    elif clock:
        label += ' · '+clock
    from decimal import Decimal, InvalidOperation
    disclosed = False
    for value in getattr(info, 'data_kv', ()):
        if getattr(value, 'value_type', '') not in ('actual_eps', 'actual_revenue'):
            continue
        try:
            disclosed |= Decimal(str(value.value_raw)).is_finite()
        except (InvalidOperation, TypeError, ValueError):
            pass
    return EarningsEvent(symbol, str(getattr(info, 'counter_name', '')) or symbol, day, label, beijing,
                         str(getattr(info, 'content', '')), disclosed, 'longbridge:actual' if disclosed else '')


def holding_targets(analytics, instruments, overrides, include_verified=True, *, followed=()):
    """Deduplicate current securities across channels; never infer ETF issuers."""
    result = {}
    if analytics and '当前持仓' in getattr(analytics, 'reports', {}):
        for row in analytics.reports['当前持仓'].rows:
            if row.values[3] is not None and row.values[3] <= 0:
                continue
            info = instruments.get(row.metadata['instrument_id'], {})
            market = info.get('market', 'US')
            symbol = str(info.get('symbol') or row.values[2]).upper()+'.'+market
            automatic = default_target(symbol, info.get('category', row.values[1]), str(info.get('name') or ''))
            target = overrides.get(symbol, automatic)
            result[symbol] = (target, str(info.get('name') or row.values[2]))
    if include_verified:
        for m_sym, m_label in CORE_MACRO_TARGETS:
            if m_sym not in result and not any(v[0] == m_sym for v in result.values()):
                result[m_sym] = (m_sym, m_label)
        import json
        from importlib.resources import files
        try:
            verified = json.loads(files('portfolio').joinpath('resources/verified_earnings.json').read_text(encoding='utf-8'))
            for item in verified:
                sym = item['symbol']
                if sym not in result and not any(v[0] == sym for v in result.values()):
                    label = item.get('name', sym)
                    if item.get('is_macro'):
                        result[sym] = (sym, f"{label} [宏观焦点]")
                    else:
                        result[sym] = (sym, f"{label} [重点盯盘]")
        except Exception:
            pass
    for symbol in followed:
        if not any(target == symbol for target, _ in result.values()):
            result[f'关注：{symbol}'] = (symbol, symbol)
    return result


def _fetch_day(context, category, market, day, first, last, cancel):
    offset, seen = 0, set()
    found = []
    warnings = set()
    for _ in range(20):
        if cancel and cancel.is_set():
            raise ValueError('财报查询已取消。')
        response = context.finance_calendar(category, day.isoformat(), day.isoformat(), market, count=200, offset=offset)
        groups = response.list
        raw = [info for group in groups for info in group.infos]
        keys = {(getattr(i, 'id', ''), getattr(i, 'symbol', ''), getattr(i, 'date', '')) for i in raw}
        fresh = keys - seen
        if raw and not fresh:
            warnings.add('接口分页重复，部分财报可能未返回')
            break
        seen.update(keys)
        for info in raw:
            event = parse_event(info, market)
            if event and first <= event.day <= last:
                found.append(event)
        count = sum(getattr(group, 'count', len(group.infos)) for group in groups)
        offset += len(raw)
        if not raw or offset >= count:
            break
    else:
        warnings.add('财报数据超过分页上限，结果可能不完整')
    return found, warnings


def event_to_dict(event):
    """EarningsEvent → 可 JSON 序列化的 dict（用于子进程回传）。"""
    data = asdict(event)
    data['day'] = event.day.isoformat()
    data['session_checked_at'] = event.session_checked_at.isoformat() if event.session_checked_at else None
    return data


def event_from_dict(data):
    """子进程回传的 dict → EarningsEvent。"""
    data = dict(data)
    data['day'] = date.fromisoformat(data['day'])
    if data.get('session_checked_at'):
        data['session_checked_at'] = datetime.fromisoformat(data['session_checked_at'])
    return EarningsEvent(**data)


def fetch_calendar_month_inprocess(path, year, month, markets, cancel=None):
    """在当前进程内按天并发查询长桥财报日历。

    注意：长桥 SDK 阻塞时不释放 GIL，只应在子进程（earnings_worker）中调用，
    桌面端/Web 主进程请使用 fetch_calendar_month_subprocess。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from longbridge.openapi import CalendarCategory, CalendarContext, Config
    key_value, secret, token = credentials(path)
    context = CalendarContext(Config.from_apikey(key_value, secret, token, enable_print_quote_packages=False))
    category = CalendarCategory.Report
    first, last = date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    valid_markets = [m for m in markets if m in MARKET_ZONES]
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    tasks = [(market, day) for market in valid_markets for day in days]
    found, warnings = [], set()
    if tasks:
        with ThreadPoolExecutor(max_workers=min(8, len(tasks))) as executor:
            futures = [executor.submit(_fetch_day, context, category, m, d, first, last, cancel) for m, d in tasks]
            for future in as_completed(futures):
                day_events, day_warnings = future.result()
                found.extend(day_events)
                warnings.update(day_warnings)
    return found, warnings


def fetch_calendar_month_subprocess(path, year, month, markets, cancel=None, timeout=EARNINGS_SUBPROCESS_TIMEOUT):
    """在独立子进程中查询某月财报日历，避免长桥 SDK 持有 GIL 冻结主进程界面。

    超时或取消时终止子进程并抛出 ValueError，由调用方保留本机缓存。
    """
    import json
    import subprocess
    import sys

    start = time.monotonic()
    request = json.dumps({'path': str(path), 'year': year, 'month': month, 'markets': list(markets)})
    logger.info('[财报子进程] 开始查询 %04d-%02d 市场=%s', year, month, ','.join(markets))
    proc = subprocess.Popen([sys.executable, '-m', 'portfolio.services.earnings_worker'],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = start + timeout
    input_data = request.encode('utf-8')
    while True:
        try:
            stdout, _ = proc.communicate(input=input_data, timeout=0.3)
            break
        except subprocess.TimeoutExpired:
            input_data = None  # communicate 已开始发送请求，继续读取两个管道。
            if cancel is not None and cancel.is_set():
                proc.kill()
                proc.communicate()
                logger.info('[财报子进程] %04d-%02d 查询已取消，耗时 %.1fs', year, month, time.monotonic() - start)
                raise ValueError('财报查询已取消。')
            if time.monotonic() > deadline:
                proc.kill()
                proc.communicate()
                logger.warning('[财报子进程] %04d-%02d 查询超时（>%ss），已终止子进程，保留本机缓存', year, month, timeout)
                raise ValueError(f'财报查询超时（超过{timeout}秒），已保留本机缓存。')
    elapsed = time.monotonic() - start
    try:
        payload = json.loads(stdout) if stdout.strip() else {}
    except ValueError:
        payload = {}
    if proc.returncode != 0 or 'error' in payload or 'events' not in payload:
        worker_error = str(payload.get('error', '')).lower()
        detail = ('无法连接长桥财报接口（Connect）' if 'client error (connect)' in worker_error
                  else f'长桥财报接口未返回有效结果（子进程退出码 {proc.returncode}）')
        logger.warning('[财报子进程] %04d-%02d 查询失败，耗时 %.1fs：%s', year, month, elapsed, detail)
        raise ValueError('财报查询失败：' + detail)
    events = [event_from_dict(item) for item in payload['events']]
    logger.info('[财报子进程] %04d-%02d 查询完成，耗时 %.1fs，返回 %d 项', year, month, elapsed, len(events))
    return events, set(payload.get('warnings') or ())


def fetch_session_change(quote_context, symbol, day, phase, is_macro=False, macro_ticker=''):
    from portfolio.services.live_quotes import _SDK_VALUES_LOCK
    with _SDK_VALUES_LOCK:
        return _fetch_session_change(quote_context, symbol, day, phase, is_macro=is_macro, macro_ticker=macro_ticker)


def _fetch_session_change(quote_context, symbol, day, phase, is_macro=False, macro_ticker=''):
    """Retrieve pre-market, post-market, or intraday change for an earnings release day or macro event.

    If released post-market, change is (post_close - intraday_close) / intraday_close.
    If released pre-market, change is (pre_close - prev_close) / prev_close.
    If released intraday, change is (intraday_close - prev_close) / prev_close.
    For macro events, tracked against QQQ.US or specified benchmark.
    """
    target_sym = (macro_ticker or 'QQQ.US') if is_macro else symbol
    if not quote_context or phase not in ('Pre', 'Post', 'Intraday'):
        return None
    try:
        from zoneinfo import ZoneInfo

        from longbridge.openapi import AdjustType, Period, TradeSessions
        NY = ZoneInfo('America/New_York')

        # Fast path: check current quote snapshot
        if hasattr(quote_context, 'quote'):
            quotes = quote_context.quote([target_sym])
            if quotes:
                q = quotes[0]
                if phase == 'Post' and getattr(q, 'post_market_quote', None):
                    pm = q.post_market_quote
                    if pm.timestamp.astimezone(NY).date() == day and pm.prev_close and pm.prev_close > 0 and pm.last_done:
                        return float((pm.last_done - pm.prev_close) / pm.prev_close)
                elif phase == 'Pre' and getattr(q, 'pre_market_quote', None):
                    pm = q.pre_market_quote
                    if pm.timestamp.astimezone(NY).date() == day and pm.prev_close and pm.prev_close > 0 and pm.last_done:
                        return float((pm.last_done - pm.prev_close) / pm.prev_close)
                elif phase == 'Intraday':
                    if getattr(q, 'prev_close', None) and q.prev_close > 0 and getattr(q, 'last_done', None):
                        return float((q.last_done - q.prev_close) / q.prev_close)

        # Historical / candle path
        if hasattr(quote_context, 'history_candlesticks_by_date'):
            start = day - timedelta(days=5 if phase == 'Pre' else 0)
            end = day + timedelta(days=1)
            candles = quote_context.history_candlesticks_by_date(
                target_sym, Period.Min_5, AdjustType.NoAdjust, start, end, TradeSessions.All
            )
            if phase == 'Post':
                intraday = [c for c in candles if c.timestamp.astimezone(NY).date() == day and 'Intraday' in str(c.trade_session)]
                post = [c for c in candles if c.timestamp.astimezone(NY).date() == day and 'Post' in str(c.trade_session)]
                if intraday and post and intraday[-1].close > 0:
                    return float((post[-1].close - intraday[-1].close) / intraday[-1].close)
            elif phase == 'Pre':
                pre = [c for c in candles if c.timestamp.astimezone(NY).date() == day and 'Pre' in str(c.trade_session)]
                prev_intraday = [c for c in candles if c.timestamp.astimezone(NY).date() < day and 'Intraday' in str(c.trade_session)]
                if pre and prev_intraday and prev_intraday[-1].close > 0:
                    return float((pre[-1].close - prev_intraday[-1].close) / prev_intraday[-1].close)
            elif phase == 'Intraday':
                today_c = [c for c in candles if c.timestamp.astimezone(NY).date() == day and 'Intraday' in str(c.trade_session)]
                prev_c = [c for c in candles if c.timestamp.astimezone(NY).date() < day and 'Intraday' in str(c.trade_session)]
                if today_c and prev_c and prev_c[-1].close > 0:
                    return float((today_c[-1].close - prev_c[-1].close) / prev_c[-1].close)
    except Exception:
        pass
    return None


class EarningsService:
    def __init__(self, factory=None, store=None, quote_factory=None):
        self.factory = factory
        self.store = store
        self.quote_factory = quote_factory
        self.cache, self.lock = {}, RLock()

    def cache_key(self, path, year, month, markets):
        return f"{path}|{year}-{month:02d}|{','.join(sorted(markets))}"

    def get_cached(self, path, year, month, markets, max_age_seconds=3600):
        key = (str(path), year, month, tuple(sorted(markets)))
        now = datetime.now(timezone.utc)
        with self.lock:
            cached = self.cache.get(key)
            if cached and (max_age_seconds is None or (now - cached.fetched_at).total_seconds() < max_age_seconds):
                return cached
        if self.store:
            db_key = self.cache_key(path, year, month, markets)
            stored = self.store.load_earnings(db_key, max_age_seconds=max_age_seconds)
            if stored:
                with self.lock:
                    if len(self.cache) >= 12:
                        self.cache.pop(next(iter(self.cache)))
                    self.cache[key] = stored
                return stored
        return None

    def get_portfolio_cached(self, path, year, month, markets, targets):
        """Render persisted months immediately, even when network refresh is due."""
        months, timestamps, warnings = [], [], set()
        for offset in range(3):
            index = year*12+month-1+offset
            y, m = index//12, index%12+1
            cached = self.get_cached(path, y, m, markets, max_age_seconds=None)
            candidates = [cached] if cached else [
                self.get_cached(path, y, m, (market,), max_age_seconds=None)
                for market in markets if len(markets) > 1
            ]
            available = [item for item in candidates if item is not None]
            timestamps.extend(item.fetched_at for item in available)
            warnings.update(item.warning for item in available if item.warning)
            events = reconciled_events(
                (event for item in available for event in item.events if event.symbol in targets),
                year=y, month=m,
            )
            months.append(tuple(event for event in events if event.symbol in targets))
        events = tuple(event for month_events in months for event in month_events)
        if not timestamps and not events:
            return None
        return EarningsMonth(
            months[0], min(timestamps, default=datetime.now(timezone.utc)),
            '；'.join(sorted(warnings)) or ('仅显示已核实日程' if not timestamps else ''),
            coverage_events=events,
        )

    def _get_quote_context(self, path):
        if self.quote_factory:
            return self.quote_factory(path)
        try:
            from portfolio.paths import CREDENTIALS_PATH
            from portfolio.services.live_quotes import create_context
            effective_path = path or CREDENTIALS_PATH
            return create_context(effective_path)
        except Exception:
            return None

    def _update_cache(self, key, path, year, month, markets, result):
        with self.lock:
            if len(self.cache) >= 12:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = result
        if self.store:
            try:
                self.store.save_earnings(self.cache_key(path, year, month, markets), result)
            except Exception:
                pass

    def _with_session_changes(self, events, path, targets, cancel=None, *, year=None, month=None):
        # Correct dates and merge duplicate provider events before querying prices.
        # An old percentage from a corrected date must never be reused.
        updated = list(reconciled_events(events, year=year, month=month))
        quote_ctx = None
        for idx, event in enumerate(updated):
            if cancel and cancel.is_set():
                raise ValueError('财报查询已取消。')
            if event.symbol not in (targets or ()) or not session_refresh_due(event):
                continue
            if release_status(event).startswith('待发布'):
                continue
            phase = 'Pre' if '盘前' in event.time_label else 'Post' if '盘后' in event.time_label else 'Intraday' if '盘中' in event.time_label else None
            if phase:
                if quote_ctx is None:
                    quote_ctx = self._get_quote_context(path)
                change = fetch_session_change(
                    quote_ctx,
                    event.symbol,
                    event.day,
                    phase,
                    is_macro=getattr(event, 'is_macro', False),
                    macro_ticker=getattr(event, 'macro_ticker', '')
                )
                now = datetime.now(timezone.utc)
                window = session_window(event)
                updated[idx] = replace(
                    event,
                    session_change=change,
                    session_checked_at=now,
                    session_final=change is not None and bool(window and now >= window[1]),
                    session_status='时段已结束' if change is not None and window and now >= window[1] else '时段内持续更新' if change is not None else '对应时段行情暂缺，5分钟后重试'
                )
        return tuple(updated)

    def fetch_portfolio(self, path, year, month, markets, *, targets, cancel=None, force=False):
        """Every company is checked over three months; a missing one stays visible."""
        results, warnings = [], []
        for offset in range(3):
            index = year*12+month-1+offset
            y, m = index//12, index%12+1
            try:
                results.append(self.fetch(path, y, m, markets, cancel=cancel, force=force, targets=targets))
            except Exception:
                if offset == 0 or (cancel and cancel.is_set()):
                    raise
                cached = self.get_cached(path, y, m, markets, max_age_seconds=None)
                if cached is not None:
                    results.append(cached)
                warnings.append(f'{y}-{m:02d}查询失败，' + ('保留本机缓存' if cached is not None else '覆盖不完整'))
        events = tuple(e for result in results for e in result.events if e.symbol in targets)
        missing = sorted(set(targets)-{e.symbol for e in events})
        if missing:
            warnings.append('未获取财报日程，需补查：'+'、'.join(missing))
        return replace(results[0], coverage_events=events, coverage_warning='；'.join(warnings))

    def fetch(self, path, year, month, markets, *, cancel=None, force=False, targets=None):
        key = (str(path), year, month, tuple(sorted(markets)))
        now = datetime.now(timezone.utc)
        persisted = self.get_cached(path, year, month, markets, max_age_seconds=None)
        if not force:
            cached = self.get_cached(path, year, month, markets)
            if cached:
                updated_events = self._with_session_changes(cached.events, path, targets, cancel, year=year, month=month)
                if updated_events != cached.events:
                    result = EarningsMonth(updated_events, cached.fetched_at, cached.warning)
                    self._update_cache(key, path, year, month, markets, result)
                    return result
                return cached
        context = category = None
        if self.factory:
            context, category = self.factory(path)
        found, warnings = {}, set()
        first, last = date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
        valid_markets = [m for m in markets if m in MARKET_ZONES]
        for m in markets:
            if m not in MARKET_ZONES:
                warnings.add(f'{m}市场暂不支持')

        if self.factory:
            for market in valid_markets:
                day = first
                while day <= last:
                    day_events, day_warnings = _fetch_day(context, category, market, day, first, last, cancel)
                    for e in day_events:
                        found[(e.symbol, e.day, e.time_label)] = e
                    warnings.update(day_warnings)
                    day += timedelta(days=1)
        elif valid_markets:
            # 真实长桥 SDK 调用放在子进程：SDK 阻塞时不释放 GIL，进程内调用会冻结整个界面
            day_events, day_warnings = fetch_calendar_month_subprocess(path, year, month, valid_markets, cancel=cancel)
            for e in day_events:
                found[(e.symbol, e.day, e.time_label)] = e
            warnings.update(day_warnings)

        incoming = reconciled_events(found.values(), year=year, month=month)
        finals = {(e.symbol, e.day, e.time_label): e for e in persisted.events
                  if e.session_final and e.session_change is not None} if persisted else {}
        merged = []
        for event in incoming:
            previous = finals.get((event.symbol, event.day, event.time_label))
            if previous:
                event = replace(event, session_change=previous.session_change,
                                session_checked_at=previous.session_checked_at, session_final=True,
                                session_status=previous.session_status,
                                confirmed_published=event.confirmed_published or previous.confirmed_published,
                                verification_source=event.verification_source or previous.verification_source)
            merged.append(event)
        incoming_symbols = {event.symbol for event in incoming}
        merged.extend(event for event in finals.values()
                      if event.confirmed_published and event.symbol not in incoming_symbols
                      and event.day.year == year and event.day.month == month)
        events = self._with_session_changes(merged, path, targets, cancel, year=year, month=month)
        result = EarningsMonth(events, now, '；'.join(sorted(warnings)))
        self._update_cache(key, path, year, month, markets, result)
        return result
