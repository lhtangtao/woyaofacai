"""All historical owners, offline shared prices, transactional daily partitions."""
from bisect import bisect_right
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

from portfolio.db.connection import readonly_connection
from portfolio.db.repositories.analytics import load_snapshot
from portfolio.domain.live_quotes import NY, UTC
from portfolio.domain.models import QueryScope, Ledger
from portfolio.services.derived_codec import dumps
from portfolio.services.derived_store import ALGORITHM, REPORT_ALGORITHM, digest, exclusive, utcnow
from portfolio.services.intraday_history import rebuild_history


def historical_people(source):
    with readonly_connection(source) as c:
        return [r[0] for r in c.execute('''SELECT DISTINCT person_id FROM (
            SELECT person_id FROM person_operations UNION SELECT person_id FROM historical_baselines
            UNION SELECT person_id FROM cash_events UNION SELECT person_id FROM asset_adjustments)
            WHERE person_id IS NOT NULL ORDER BY person_id''')]


class PartitionWriter:
    def __init__(self, quotes,derived,scope,dependency,*,incremental=False):
        self.quotes,self.derived,self.scope,self.dependency=quotes,derived,scope,dependency
        self.saved=False
        self.incremental=incremental
    def __getattr__(self,name): return getattr(self.quotes,name)
    def checkpoint_key(self):
        return digest((self.scope.ledger,self.scope.person_ids,self.scope.as_of))
    def load_checkpoint(self,dependency):
        if not self.incremental:return None
        from portfolio.services.derived_continuity import intact
        person=self.scope.person_ids[0] if self.scope.person_ids else 0
        if not intact(self.derived,self.quotes,self.scope.ledger.value,person,str(self.scope.as_of),self.scope):return None
        return self.derived.get('intraday-state',self.checkpoint_key(),dependency)
    def save_historical_pnl(self,key,day,rows,source_version,warning='',*,input_revision=None,checkpoint=None,resume_after=None):
        ledger=self.scope.ledger.value;person=self.scope.person_ids[0] if self.scope.person_ids else 0
        records=[]
        for stamp,phase,items in rows:
            for v in items:
                records.append((ledger,person,v['account_id'],v['instrument_id'],day,stamp.astimezone(UTC).isoformat(),
                                v['channel'],v['ticker'],v['quantity'],v['market_value'],v['opening_value'],v['buy'],v['sell'],v['pnl'],
                                'MISSING_PRICE_OR_LEDGER' if v['pnl'] is None else v.get('status','OBSERVED')))
        state='PARTIAL' if warning or any(r[-2] is None for r in records) else 'HISTORICAL_OBSERVED'
        if not records and warning=='当前筛选没有当日期初持仓或成交。':state='NO_EXPOSURE'
        elif not records and not resume_after:
            state='PARTIAL'
            warning=warning or '尚无已完成的真实五分钟K线；等待补齐，不填零。'
        if (records or resume_after) and datetime.combine(date.fromisoformat(day),time(20),NY)>datetime.now(UTC):state='PROVISIONAL'
        revision=self.quotes.day_revision(day)
        if input_revision is not None and revision!=input_revision:
            raise ValueError('行情依赖在保存前变化，原有效分区保留。')
        with exclusive(self.derived.path), closing(self.derived.connect(write=True)) as c:
            c.execute('BEGIN IMMEDIATE')
            if resume_after:
                c.execute('DELETE FROM intraday_contributions WHERE ledger=? AND person_id=? AND day=? AND stamp>?',(ledger,person,day,resume_after.isoformat()))
            else:c.execute('DELETE FROM intraday_contributions WHERE ledger=? AND person_id=? AND day=?',(ledger,person,day))
            c.executemany('INSERT INTO intraday_contributions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',records)
            c.execute('INSERT OR REPLACE INTO partition_inputs VALUES (?,?,?,?)',(ledger,person,day,dumps(input_revision if input_revision is not None else revision)))
            published_at=utcnow()
            c.execute('INSERT OR REPLACE INTO partitions VALUES (?,?,?,?,?,?,?,?)',
                      (ledger,person,day,self.dependency,ALGORITHM,state,warning,published_at))
            from portfolio.services.derived_continuity import save_total
            save_total(c,ledger,person,day,published_at)
            if checkpoint:
                import hashlib,zlib
                checkpoint['warning']=warning
                checkpoint['coverage_stamps']=[r[0] for r in c.execute('SELECT DISTINCT stamp FROM intraday_contributions INDEXED BY ix_intraday_person_day WHERE ledger=? AND person_id=? AND day=? ORDER BY stamp',(ledger,person,day))]
                payload=zlib.compress(dumps(checkpoint).encode())
                c.execute('INSERT OR REPLACE INTO objects VALUES (?,?,?,?,?,?,?)',('intraday-state',self.checkpoint_key(),checkpoint['state_dependency'],ALGORITHM,payload,hashlib.sha256(payload).hexdigest(),utcnow()))
            elif not resume_after:
                c.execute("DELETE FROM objects WHERE kind='intraday-state' AND object_key=?",(self.checkpoint_key(),))
            mark_partition_publication(c)
            c.commit()
        self.saved=True
        self.status=state


def history_days(source,quotes,start,end):
    """Use saved calendar/actual price dates; incomplete metadata is not no data."""
    from portfolio.services.history_facts import calendar_covers,readonly
    _,days,_,_=quotes.load(datetime.now(UTC))
    days={d for d in days if start<=d<=end};warnings=[]
    complete=quotes.path.is_file() and calendar_covers(quotes.path,start,end)
    if not complete:
        warnings.append('交易所日历覆盖元数据不足，复用已保存日历及真实历史价格日期；缺失时段不填造值。')
        if quotes.path.is_file():
            with closing(readonly(quotes.path)) as c:
                for day, in c.execute('SELECT DISTINCT day FROM intraday_candles WHERE day BETWEEN ? AND ?',(str(start),str(end))):days.add(date.fromisoformat(day))
        with readonly_connection(source) as c:
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='history_prices'").fetchone():
                for day, in c.execute('SELECT DISTINCT trade_date FROM history_prices WHERE trade_date BETWEEN ? AND ?',(str(start),str(end))):days.add(date.fromisoformat(day))
            for day, in c.execute("SELECT DISTINCT m.trade_date FROM market_prices m JOIN instruments i ON (m.symbol=i.symbol OR m.symbol=i.symbol||'.US') WHERE i.market='US' AND m.price_type='DAILY_CLOSE' AND m.trade_date BETWEEN ? AND ?",(str(start),str(end))):days.add(date.fromisoformat(day))
    return sorted(days),warnings


def record_error(derived,quotes,ledger,person,day,dependency,error):
    """Hide only the failed partition; preserve its old rows for recovery."""
    # A source/cache read must not hold the derived write lock. Failure to read
    # a new revision must not abort the remaining independent dates.
    try:revision=dumps(quotes.day_revision(day))
    except Exception:revision=None
    with exclusive(derived.path),closing(derived.connect(write=True)) as c:
        c.execute('INSERT OR REPLACE INTO partitions VALUES (?,?,?,?,?,?,?,?)',
                  (ledger,person,day,dependency or 'ERROR',ALGORITHM,'ERROR',f'该日期计算失败（{type(error).__name__}）：{str(error)[:300]}；其他日期可继续查看。',utcnow()))
        if revision is not None:c.execute('INSERT OR REPLACE INTO partition_inputs VALUES (?,?,?,?)',(ledger,person,day,revision))
        c.commit()


def _reusable_reports(derived,ledger,person,end,quote_inputs):
    with closing(derived.connect()) as c:
        meta=dict(c.execute("SELECT key,value FROM metadata WHERE key LIKE ?",(f'report_%:{ledger}:{person}',)))
        checked=meta.get(f'report_checked:{ledger}:{person}')
        if not checked or meta.get(f'report_algorithm:{ledger}:{person}')!=REPORT_ALGORITHM or meta.get(f'report_through:{ledger}:{person}','')!=str(end):return False
        if json.loads(meta.get(f'report_quotes:{ledger}:{person}','{}'))!=quote_inputs:return False
        return not c.execute("SELECT 1 FROM invalidations WHERE detected_at>? AND table_name<>'history_prices' AND (person_id IS NULL OR person_id=?) AND (day IS NULL OR (day NOT LIKE '~%' AND day<=?)) LIMIT 1",(checked,person,str(end))).fetchone()


def historical_report_end(end,now):
    """Freeze historical reports before the unfinished US trading session."""
    local=now.astimezone(NY)
    completed=local.date() if local.time()>=time(20) else local.date()-timedelta(days=1)
    return min(end,completed)


def _active_exposure_days(snapshot, days):
    """一次性轻量预扫描：返回该人员/账本在 days 中存在美股期初持仓(>=0.5股)或当日美股事件的活跃日期集合。"""
    from portfolio.engine.replay import replay
    if not days:
        return set()
    us_instruments = {iid for iid, inst in snapshot.instruments.items() if inst.get('market') == 'US'}
    if not us_instruments:
        return set()
    active = {e.day for e in snapshot.events if e.instrument_id in us_instruments}
    capture_days = sorted({(d - timedelta(days=1)).isoformat() for d in days})
    _, _, daily_states = replay(snapshot, capture_days=capture_days)
    for d in days:
        day_str = d.isoformat()
        if day_str in active:
            continue
        prev_state = daily_states.get((d - timedelta(days=1)).isoformat())
        if prev_state and any(
            k[2] in us_instruments and pos.quantity >= Decimal('0.5')
            for k, pos in prev_state.items()
        ):
            active.add(day_str)
    return active


def _prepare_indexed_snapshot(snapshot, days):
    """按日期预排序快照表，使逐日切片从 O(N) 列表扫描降为 O(log N) 二分切片。"""
    events = sorted(snapshot.events, key=lambda e: e.day)
    actions = sorted(snapshot.actions, key=lambda a: a['effective_date'])
    baselines = sorted(snapshot.baselines, key=lambda b: b['baseline_date'])
    prices = sorted(snapshot.prices, key=lambda p: p.day)
    return {
        'events': events,
        'ev_days': [e.day for e in events],
        'actions': actions,
        'act_days': [a['effective_date'] for a in actions],
        'baselines': baselines,
        'base_days': [b['baseline_date'] for b in baselines],
        'prices': prices,
        'price_days': [p.day for p in prices],
        'active_days': _active_exposure_days(snapshot, days),
    }


def _slice_snapshot(snapshot, indexed, sub_scope, day):
    ev_end = bisect_right(indexed['ev_days'], day)
    act_end = bisect_right(indexed['act_days'], day)
    base_end = bisect_right(indexed['base_days'], day)
    price_end = bisect_right(indexed['price_days'], day)
    return replace(
        snapshot,
        scope=sub_scope,
        events=indexed['events'][:ev_end],
        actions=indexed['actions'][:act_end],
        baselines=indexed['baselines'][:base_end],
        prices=indexed['prices'][:price_end],
        issues=[],
    )


def _save_no_exposure_batch(derived, day, revision, entries):
    """在单次排他锁与单个 SQLite 事务中批量写入当日所有空仓（NO_EXPOSURE）分区。"""
    if not entries:
        return
    from portfolio.services.derived_continuity import save_total
    warning = '当前筛选没有当日期初持仓或成交。'
    rev_json = dumps(revision)
    published_at = utcnow()
    with exclusive(derived.path), closing(derived.connect(write=True)) as c:
        c.execute('BEGIN IMMEDIATE')
        for ledger_val, person, sub_scope, dep in entries:
            c.execute(
                'DELETE FROM intraday_contributions WHERE ledger=? AND person_id=? AND day=?',
                (ledger_val, person, day),
            )
            c.execute('INSERT OR REPLACE INTO partition_inputs VALUES (?,?,?,?)', (ledger_val, person, day, rev_json))
            c.execute(
                'INSERT OR REPLACE INTO partitions VALUES (?,?,?,?,?,?,?,?)',
                (ledger_val, person, day, dep, ALGORITHM, 'NO_EXPOSURE', warning, published_at),
            )
            save_total(c, ledger_val, person, day, published_at)
            ckey = digest((sub_scope.ledger, sub_scope.person_ids, sub_scope.as_of))
            c.execute("DELETE FROM objects WHERE kind='intraday-state' AND object_key=?", (ckey,))
        mark_partition_publication(c)
        c.commit()


def build_all(source,derived,quotes,*,start=date(2025,1,1),end=None,force=False,progress=print,on_progress=None,retry_errors=True,on_reports=None,on_partition=None,on_day_partitions=None):
    from portfolio.services.analytics_service import AnalyticsService
    from portfolio.services.derived_dependencies import partition_dependency
    import logging
    from portfolio.services.derived_store import SourceChangedError
    end=end or datetime.now(NY).date();now=datetime.now(UTC)
    report_end=historical_report_end(end,now)
    days,calendar_warnings=history_days(source,quotes,start,end)
    days=[d for d in days if datetime.combine(d-timedelta(days=1),time(20),NY)<now]
    recent=sorted(days,reverse=True)[:2]
    days=recent+[d for d in sorted(days) if d not in recent]
    if not days:raise ValueError('本地没有可计算的已发生历史日期；缺失行情未伪造。')
    targets=[(Ledger.PERSON,(p,)) for p in historical_people(source)]+[(Ledger.BROKER,None)]
    total=len(targets)*(len(days)+1);done=errors=partial=report_errors=skipped=no_exposure_fast=0
    def notify(state,message):
        if on_progress:on_progress(dict(state=state,message=message,completed_units=done,total_units=total,errors=errors,partial=partial,report_errors=report_errors))
    service=AnalyticsService(source,quote_store=quotes,derived_store=derived)
    financial={'每日持仓收益','每月持仓收益','月度净投入明细','完整交易净投入','每月微操收益','微操配对证据','当前持仓','清仓收益','股票汇总','人员资产','账户资产','交易回放'}
    trading_days_tuple=tuple(x.isoformat() for x in days)
    with derived.active():
        prepared=[]
        for ledger,persons in targets:
            scope=QueryScope(end,ledger=ledger,person_ids=persons,include_disabled=True,start_date=None)
            person=persons[0] if persons else 0
            notify('CALCULATING_REPORTS','正在计算全部历史权益人员的持仓与财务报表。')
            try:
                with closing(quotes.read_connection()) as q:
                    quote_inputs=dict(q.execute('SELECT day,revision FROM quote_close_revisions WHERE day<=?',(str(report_end),)))
                if force or not _reusable_reports(derived,ledger.value,person,report_end,quote_inputs):
                    result=service.calculate(replace(scope,as_of=report_end),use_cache=False)
                    with exclusive(derived.path),closing(derived.connect(write=True)) as c:
                        c.execute('BEGIN IMMEDIATE')
                        c.execute('DELETE FROM report_details WHERE ledger=? AND person_id=?',(ledger.value,person))
                        records=[]
                        for name,report in result.reports.items():
                            if name not in financial:continue
                            for index,row in enumerate(report.rows):
                                period=str(row.metadata.get('valuation_date') or row.metadata.get('month') or (row.values[0] if name in {'每日持仓收益','每月持仓收益','月度净投入明细','完整交易净投入','每月微操收益','微操配对证据','交易回放'} and row.values else end.isoformat()))[:10]
                                records.append((ledger.value,person,name,period,row.metadata.get('account_id') or 0,row.metadata.get('instrument_id') or 0,index,dumps(row)))
                        c.executemany('INSERT INTO report_details VALUES (?,?,?,?,?,?,?,?)',records)
                        c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(f'report_checked:{ledger.value}:{person}',utcnow()))
                        c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(f'report_algorithm:{ledger.value}:{person}',REPORT_ALGORITHM))
                        c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(f'report_through:{ledger.value}:{person}',str(report_end)))
                        c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(f'report_quotes:{ledger.value}:{person}',json.dumps(quote_inputs)))
                        c.commit()
                if on_reports:on_reports(ledger.value,person,quote_inputs)
            except SourceChangedError:raise
            except Exception:
                report_errors+=1
                logging.getLogger(__name__).exception('Historical report unit failed; continue independent dates')
            done+=1
            try:
                with readonly_connection(source) as c:snapshot=load_snapshot(c,scope)
                quotes.supplement(snapshot,readonly=True)
                indexed=_prepare_indexed_snapshot(snapshot,days)
            except Exception as exc:
                for d in days:
                    record_error(derived,quotes,ledger.value,person,d.isoformat(),'',exc)
                    errors+=1;done+=1
                    notify('CALCULATING_HISTORY','部分账本输入无法读取，已隔离失败分区，继续其他历史人员。')
                continue
            prepared.append((ledger,person,scope,snapshot,indexed))
        # 从最近交易日倒序补算，保证今日/本周/本月曲线最先就绪；同日共享 K 线缓存并批量落库发布
        half_day_cache={}
        excluded=('INVALID','PROVISIONAL')+ (('ERROR',) if retry_errors else ())
        for d in reversed(days):
            day=d.isoformat()
            notify('CALCULATING_HISTORY',f'正在处理历史五分钟数据：{day}。')
            candle_cache={}
            with closing(derived.connect()) as c:
                existing_map={
                    (r[0],r[1]):(r[2],r[3],r[4])
                    for r in c.execute('SELECT ledger,person_id,dependency,algorithm,status FROM partitions WHERE day=?',(day,))
                }
            no_exposure_batch=[]
            day_changed_owners=[]
            for ledger,person,scope,snapshot,indexed in prepared:
                dep=''
                try:
                    sub_scope=replace(scope,as_of=d)
                    sub=_slice_snapshot(snapshot,indexed,sub_scope,day)
                    dep=partition_dependency(source,quotes,sub_scope,day,snapshot=sub,candle_cache=candle_cache,half_day_cache=half_day_cache)
                    existing=existing_map.get((ledger.value,person))
                    if not force and existing and existing[0]==dep and existing[1]==ALGORITHM and existing[2] not in excluded:
                        skipped+=1
                        if existing[2]=='ERROR':errors+=1
                        elif existing[2]=='PARTIAL':partial+=1
                    elif day not in indexed['active_days']:
                        # 无期初美股持仓且当日无美股事件：严格必为 NO_EXPOSURE，合并批量写入
                        no_exposure_batch.append((ledger.value,person,sub_scope,dep))
                        day_changed_owners.append((ledger.value,person))
                        no_exposure_fast+=1
                    else:
                        writer=PartitionWriter(quotes,derived,sub_scope,dep)
                        warning=rebuild_history(source,SimpleNamespace(scope=sub_scope,trading_days=trading_days_tuple),None,writer,day,now,prepared_snapshot=sub)
                        if not writer.saved:writer.save_historical_pnl('',day,[], '',warning)
                        if writer.status=='PARTIAL':partial+=1
                        day_changed_owners.append((ledger.value,person))
                        progress(f'{ledger.value} person={person} {day}: {warning or "saved"}')
                        if on_partition and not on_day_partitions:
                            on_partition(ledger.value,person,day)
                except SourceChangedError:raise
                except Exception as exc:
                    record_error(derived,quotes,ledger.value,person,day,dep,exc)
                    day_changed_owners.append((ledger.value,person))
                    if on_partition and not on_day_partitions:
                        on_partition(ledger.value,person,day)
                    errors+=1
                    logging.getLogger(__name__).exception('Historical date partition failed; continue remaining dates')
                done+=1
            if no_exposure_batch:
                day_rev=quotes.day_revision(day)
                _save_no_exposure_batch(derived,day,day_rev,no_exposure_batch)
                if on_partition and not on_day_partitions:
                    for lv,p,_,_ in no_exposure_batch:
                        on_partition(lv,p,day)
            if on_day_partitions and day_changed_owners:
                on_day_partitions(day,day_changed_owners)
            notify('CALCULATING_HISTORY',f'已处理 {done}/{total} 个计算单元；失败 {errors}，缺失/提示 {partial}。')
    return {'people':len(targets)-1,'days':len(days),'errors':errors,'partial':partial,'report_errors':report_errors,
            'skipped':skipped,'no_exposure_fast':no_exposure_fast,'calendar_warnings':calendar_warnings}


def rebuild_scope_day(source,analytics,credentials,quotes,day,now,cancel=None):
    """Canonical owner partitions; one shared quote fetch, no filter-key copies."""
    from portfolio.services.derived_store import DerivedStore
    from portfolio.services.derived_dependencies import partition_dependency
    from portfolio.services.derived_queries import allowed_people
    from portfolio.services.intraday_history import _rebuild
    from decimal import localcontext
    derived=DerivedStore(source)
    people=allowed_people(source,analytics.scope)
    warnings=[]
    with exclusive(str(derived.path)+'.build',wait=False),derived.active(),localcontext() as ctx:
        ctx.prec=50
        for person in people:
            scope=replace(analytics.scope,as_of=date.fromisoformat(day),person_ids=(person,) if person else None,
                          include_disabled=True,account_ids=None,instrument_ids=None,category=None,search='',start_date=None,reporting_currency='USD')
            from portfolio.services.intraday_history import source_version
            expected_source=source_version(source)
            with readonly_connection(source,cancel=cancel) as c:snapshot=load_snapshot(c,scope,cancel=cancel)
            quotes.supplement(snapshot)
            # Downloading missing shared prices happens inside the original
            # calculator; fingerprint AFTER it has stored the new completed bars.
            class PendingWriter(PartitionWriter):
                def save_historical_pnl(self,key,day,rows,version,warning='',*,input_revision=None,checkpoint=None,resume_after=None):
                    if source_version(source)!=expected_source:raise ValueError('原始账本变化，未保存本次日内分区。')
                    self.dependency=partition_dependency(source,quotes,scope,day)
                    super().save_historical_pnl(key,day,rows,version,warning,input_revision=input_revision,checkpoint=checkpoint,resume_after=resume_after)
            writer=PendingWriter(quotes,derived,scope,'')
            message=_rebuild(source,SimpleNamespace(scope=scope,trading_days=analytics.trading_days),credentials,writer,day,now,cancel,snapshot)
            if not writer.saved:
                writer.dependency=partition_dependency(source,quotes,scope,day)
                writer.save_historical_pnl('',day,[],'',message)
            if message:warnings.append(message)
    return '；'.join(dict.fromkeys(warnings))


def validate_generation(derived,expected_people):
    """Exact monthly/daily accounting checks; NULLs stay explicitly incomplete."""
    from collections import defaultdict
    from decimal import Decimal,localcontext
    from portfolio.services.derived_codec import loads
    from portfolio.domain.analytics import strict_sum
    checks=0;unknown=0
    with closing(derived.connect()) as c,localcontext() as ctx:
        ctx.prec=50
        present={r[0] for r in c.execute("SELECT DISTINCT person_id FROM partitions WHERE ledger='PERSON'")}
        if not set(expected_people)<=present:raise ValueError('有历史人员未完成预计算，本代不得发布。')
        for ledger,person in c.execute('SELECT DISTINCT ledger,person_id FROM report_details'):
            daily=defaultdict(list)
            for account,instrument,payload in c.execute("SELECT account_id,instrument_id,payload FROM report_details WHERE ledger=? AND person_id=? AND report='每日持仓收益'",(ledger,person)):
                row=loads(payload);daily[row.values[0][:7],account,instrument].append(row.values[19])
            for account,instrument,payload in c.execute("SELECT account_id,instrument_id,payload FROM report_details WHERE ledger=? AND person_id=? AND report='每月持仓收益'",(ledger,person)):
                row=loads(payload);expected=strict_sum(daily[row.values[0],account,instrument]);actual=row.values[20]
                if expected is None or actual is None:unknown+=1;continue
                if abs(expected-actual)>Decimal('0.00000001'):raise ValueError('每日/月度收益核对不一致；本代未发布。')
                checks+=1
        for payload,checksum in c.execute('SELECT payload,checksum FROM objects'):
            import hashlib
            if hashlib.sha256(payload).hexdigest()!=checksum:raise ValueError('计算对象校验失败；本代未发布。')
    return {'daily_monthly_checks':checks,'incomplete_comparisons':unknown,'historical_people':len(expected_people)}


def mark_partition_publication(connection):
    """A commit-visible revision for read-only clients, even before a full run ends."""
    import uuid
    connection.execute("INSERT OR REPLACE INTO metadata VALUES ('partition_generation',?)",(uuid.uuid4().hex,))
    connection.execute("INSERT OR REPLACE INTO metadata VALUES ('partition_algorithm',?)",(ALGORITHM,))


def publish_reports(staging,published,ledger,person,expected_source,quotes=None,quote_inputs=None):
    from portfolio.services.intraday_history import source_version
    if source_version(published.source)!=expected_source:return False
    if quotes is not None and quote_inputs is not None:
        with closing(quotes.read_connection()) as q:current=dict(q.execute('SELECT day,revision FROM quote_close_revisions'))
        if any(current.get(day)!=revision for day,revision in quote_inputs.items()):return False
    with closing(staging.connect()) as c:
        rows=c.execute('SELECT * FROM report_details WHERE ledger=? AND person_id=?',(ledger,person)).fetchall()
        end_row=c.execute('SELECT value FROM metadata WHERE key=?',(f'report_through:{ledger}:{person}',)).fetchone()
        staging_end=end_row[0] if end_row else ''
    with exclusive(published.path),closing(published.connect(write=True)) as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('DELETE FROM report_details WHERE ledger=? AND person_id=?',(ledger,person))
        c.executemany('INSERT INTO report_details VALUES (?,?,?,?,?,?,?,?)',rows)
        c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(f'report_checked:{ledger}:{person}',utcnow()))
        c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(f'report_algorithm:{ledger}:{person}',REPORT_ALGORITHM))
        c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(f'report_through:{ledger}:{person}',str(staging_end)))
        c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',(f'report_quotes:{ledger}:{person}',json.dumps(quote_inputs or {})))
        c.commit()
    return True


def publish_partition(staging,published,quotes,ledger,person,day,expected_source):
    """Validate and release one complete date, preserving newer live rows."""
    from portfolio.services.intraday_history import source_version
    if source_version(published.source)!=expected_source:return False
    args=(ledger,person,day)
    with closing(staging.connect()) as c:
        partition=c.execute('SELECT * FROM partitions WHERE ledger=? AND person_id=? AND day=?',args).fetchone()
        inputs=c.execute('SELECT * FROM partition_inputs WHERE ledger=? AND person_id=? AND day=?',args).fetchone()
        if not partition or partition[4]!=ALGORITHM or partition[5]=='INVALID' or not inputs:return False
        if inputs[3]!=dumps(quotes.day_revision(day)):return False
        rows=c.execute('SELECT * FROM intraday_contributions WHERE ledger=? AND person_id=? AND day=? ORDER BY stamp',args).fetchall()
        scope=QueryScope(date.fromisoformat(day),ledger=Ledger(ledger),person_ids=(person,) if person else None,include_disabled=True)
        key=digest((scope.ledger,scope.person_ids,scope.as_of))
        checkpoint=c.execute("SELECT * FROM objects WHERE kind='intraday-state' AND object_key=? AND algorithm=?",(key,ALGORITHM)).fetchone()
    with exclusive(published.path),closing(published.connect(write=True)) as c:
        c.execute('BEGIN IMMEDIATE')
        previous=c.execute('SELECT updated_at FROM partitions WHERE ledger=? AND person_id=? AND day=?',args).fetchone()
        if partition[5]=='ERROR':
            # A stale staging failure cannot conceal a newer successful live
            # result, or a healthy result for exactly the same quote inputs.
            healthy=c.execute('SELECT p.algorithm,p.status,i.quote_revision FROM partitions p LEFT JOIN partition_inputs i USING(ledger,person_id,day) WHERE p.ledger=? AND p.person_id=? AND p.day=?',args).fetchone()
            if (previous and previous[0]>=partition[7]) or (healthy and healthy[0]==ALGORITHM and healthy[1] not in ('INVALID','ERROR') and healthy[2]==inputs[3]):return False
            c.execute('INSERT OR REPLACE INTO partitions VALUES (?,?,?,?,?,?,?,?)',partition)
            c.execute('INSERT OR REPLACE INTO partition_inputs VALUES (?,?,?,?)',inputs)
            mark_partition_publication(c);c.commit()
            return True
        latest=c.execute('SELECT max(stamp) FROM intraday_contributions WHERE ledger=? AND person_id=? AND day=?',args).fetchone()[0]
        incoming=max((r[5] for r in rows),default=None)
        if (previous and previous[0]>=partition[7]) or (latest and incoming and latest>incoming):return False
        c.execute('DELETE FROM intraday_contributions WHERE ledger=? AND person_id=? AND day=?',args)
        c.executemany('INSERT INTO intraday_contributions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',rows)
        c.execute('INSERT OR REPLACE INTO partitions VALUES (?,?,?,?,?,?,?,?)',partition)
        c.execute('INSERT OR REPLACE INTO partition_inputs VALUES (?,?,?,?)',inputs)
        if checkpoint:c.execute('INSERT OR REPLACE INTO objects VALUES (?,?,?,?,?,?,?)',checkpoint)
        from portfolio.services.derived_continuity import save_total
        save_total(c,ledger,person,day,partition[7])
        mark_partition_publication(c);c.commit()
    return True


def publish_day_partitions(staging, published, quotes, day, owners, expected_source):
    """在单次排他锁与单个 SQLite 事务中批量发布同一交易日的所有已校验分区，减少串行锁与 fsync 次数。"""
    from portfolio.services.intraday_history import source_version
    if not owners or source_version(published.source) != expected_source:
        return 0
    current_rev = dumps(quotes.day_revision(day))
    day_date = date.fromisoformat(day)
    staged = []
    with closing(staging.connect()) as c:
        for ledger, person in owners:
            args = (ledger, person, day)
            partition = c.execute('SELECT * FROM partitions WHERE ledger=? AND person_id=? AND day=?', args).fetchone()
            inputs = c.execute('SELECT * FROM partition_inputs WHERE ledger=? AND person_id=? AND day=?', args).fetchone()
            if not partition or partition[4] != ALGORITHM or partition[5] == 'INVALID' or not inputs:
                continue
            if inputs[3] != current_rev:
                continue
            rows = (
                []
                if partition[5] in ('ERROR', 'NO_EXPOSURE')
                else c.execute('SELECT * FROM intraday_contributions WHERE ledger=? AND person_id=? AND day=? ORDER BY stamp', args).fetchall()
            )
            scope = QueryScope(day_date, ledger=Ledger(ledger), person_ids=(person,) if person else None, include_disabled=True)
            ckey = digest((scope.ledger, scope.person_ids, scope.as_of))
            checkpoint = (
                None
                if partition[5] in ('ERROR', 'NO_EXPOSURE')
                else c.execute("SELECT * FROM objects WHERE kind='intraday-state' AND object_key=? AND algorithm=?", (ckey, ALGORITHM)).fetchone()
            )
            staged.append((ledger, person, partition, inputs, rows, checkpoint, ckey))
    if not staged:
        return 0
    from portfolio.services.derived_continuity import save_total
    released = 0
    with exclusive(published.path), closing(published.connect(write=True)) as c:
        c.execute('BEGIN IMMEDIATE')
        for ledger, person, partition, inputs, rows, checkpoint, ckey in staged:
            args = (ledger, person, day)
            previous = c.execute('SELECT updated_at FROM partitions WHERE ledger=? AND person_id=? AND day=?', args).fetchone()
            if partition[5] == 'ERROR':
                healthy = c.execute(
                    'SELECT p.algorithm,p.status,i.quote_revision FROM partitions p LEFT JOIN partition_inputs i USING(ledger,person_id,day) WHERE p.ledger=? AND p.person_id=? AND p.day=?',
                    args,
                ).fetchone()
                if (previous and previous[0] >= partition[7]) or (
                    healthy and healthy[0] == ALGORITHM and healthy[1] not in ('INVALID', 'ERROR') and healthy[2] == inputs[3]
                ):
                    continue
                c.execute('INSERT OR REPLACE INTO partitions VALUES (?,?,?,?,?,?,?,?)', partition)
                c.execute('INSERT OR REPLACE INTO partition_inputs VALUES (?,?,?,?)', inputs)
                released += 1
                continue
            latest = c.execute('SELECT max(stamp) FROM intraday_contributions WHERE ledger=? AND person_id=? AND day=?', args).fetchone()[0]
            incoming = max((r[5] for r in rows), default=None)
            if (previous and previous[0] >= partition[7]) or (latest and incoming and latest > incoming):
                continue
            c.execute('DELETE FROM intraday_contributions WHERE ledger=? AND person_id=? AND day=?', args)
            if rows:
                c.executemany('INSERT INTO intraday_contributions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
            c.execute('INSERT OR REPLACE INTO partitions VALUES (?,?,?,?,?,?,?,?)', partition)
            c.execute('INSERT OR REPLACE INTO partition_inputs VALUES (?,?,?,?)', inputs)
            if checkpoint:
                c.execute('INSERT OR REPLACE INTO objects VALUES (?,?,?,?,?,?,?)', checkpoint)
            else:
                c.execute("DELETE FROM objects WHERE kind='intraday-state' AND object_key=?", (ckey,))
            save_total(c, ledger, person, day, partition[7])
            released += 1
        if released:
            mark_partition_publication(c)
        c.commit()
    return released


def prune_invalidations(derived, *, keep_recent: int = 200) -> int:
    """安全裁剪派生缓存库中早于最近全员检查时间的过期 invalidations 记录（保留最近若干条便于排障）。"""
    if not derived.available:
        return 0
    with exclusive(derived.path), closing(derived.connect(write=True)) as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute("SELECT min(value) FROM metadata WHERE key LIKE 'report_checked:%'").fetchone()
        cutoff = row[0] if row and row[0] else None
        if not cutoff:
            c.rollback()
            return 0
        cur = c.execute(
            'DELETE FROM invalidations WHERE detected_at < ? AND id NOT IN (SELECT id FROM invalidations ORDER BY id DESC LIMIT ?)',
            (cutoff, max(0, int(keep_recent))),
        )
        deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        c.commit()
        return deleted
