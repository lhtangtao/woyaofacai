"""Content dependencies; SQLite data_version only avoids repeated scans.

File timestamps and WAL size never determine financial cache validity.
"""
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
import sqlite3
from threading import RLock

from portfolio.db.connection import readonly_connection
from portfolio.db.repositories.analytics import load_snapshot
from portfolio.domain.models import Ledger
from portfolio.services.derived_store import ALGORITHM,digest,exclusive,utcnow
from portfolio.services.derived_codec import dumps

_AUDIT_ONLY_TABLES = frozenset({'raw_records', 'import_batches', 'person_operations_archive'})
_NON_FINANCIAL_COLUMNS = frozenset({'source_record_id'})
_NON_FINANCIAL_EVENT_META = frozenset({
    'cost_diff', 'source_record_id', 'import_batch_id',
    'source_path', 'source_sheet', 'source_row', 'source_kind',
    'source_locator', 'parse_status', 'checked_at',
})
_MANIFEST_SCHEMA_VERSION = 'financial_no_source_ref_v1'


def _legacy_financial_row(table, row):
    if table in ('broker_fee_records', 'person_trade_fees'):
        return {key: value for key, value in row.items() if key != 'checked_at'}
    return row


def financial_row(table, row):
    # Synchronization freshness and raw_records provenance pointers are audit
    # metadata, not economic events. Preserve every financial column, fee
    # amount, status, ownership link and provider evidence.
    excluded = _NON_FINANCIAL_COLUMNS | ({'checked_at'} if table in ('broker_fee_records', 'person_trade_fees') else set())
    return {key: value for key, value in row.items() if key not in excluded}


def _strip_dict_source_ref(item):
    if not isinstance(item, dict) or 'source_record_id' not in item:
        return item
    return {k: v for k, v in item.items() if k != 'source_record_id'}


_TRACKERS={}
_LOCK=RLock()


def source_identity(source, *, financial_only=False):
    path=Path(source).resolve()
    with _LOCK:
        record=_TRACKERS.get((str(path),financial_only))
        inode=(path.stat().st_dev,path.stat().st_ino)
        if record is not None and record[3]!=inode:
            record[0].close();record=None
        if record is None:
            c=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,check_same_thread=False)
            record=[c,None,None,inode];_TRACKERS[str(path),financial_only]=record
        c=record[0];version=c.execute('PRAGMA data_version').fetchone()[0]
        if version!=record[1]:
            c.execute('BEGIN')
            try:
                tables=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'history_%' ORDER BY name")]
                if financial_only:
                    tables=[t for t in tables if t not in _AUDIT_ONLY_TABLES]
                import hashlib
                h=hashlib.sha256()
                for table in tables:
                    h.update(table.encode())
                    quoted='"'+table.replace('"','""')+'"'
                    cursor=c.execute('SELECT * FROM '+quoted+' ORDER BY rowid')
                    columns=[v[0] for v in cursor.description]
                    for row in cursor:
                        values=financial_row(table,dict(zip(columns,row)))
                        h.update(repr(tuple(values.values())).encode())
                if c.execute("SELECT 1 FROM sqlite_master WHERE name='history_fact_revisions'").fetchone():
                    if financial_only:
                        for r in c.execute("SELECT * FROM history_prices WHERE price_type='DAILY_CLOSE' ORDER BY instrument_id,trade_date,stamp_utc"):h.update(repr(tuple(r)).encode())
                    else:
                        for r in c.execute('SELECT day,revision FROM history_fact_revisions ORDER BY day'):h.update(repr(tuple(r)).encode())
                record[1:3]=[version,h.hexdigest()]
            finally:c.rollback()
        return record[2]


def partition_dependency(source,quotes,scope,day,*,snapshot=None,candle_cache=None,half_day_cache=None):
    if snapshot is None:
        with readonly_connection(source) as c:snapshot=load_snapshot(c,replace(scope,as_of=date.fromisoformat(day)))
        quotes.supplement(snapshot)
    ids={e.instrument_id for e in snapshot.events}
    ids.update(b['instrument_id'] for b in snapshot.baselines if b.get('instrument_id') is not None)
    bars=[]
    for i in sorted(ids):
        instrument=snapshot.instruments[i]
        if instrument['market']=='US':
            sym=instrument['symbol']+'.US'
            if candle_cache is not None and (sym,day) in candle_cache:
                rows=candle_cache[(sym,day)]
            else:
                rows,_=quotes.intraday_candles(sym,day)
                if candle_cache is not None:
                    candle_cache[(sym,day)]=rows
            bars.append((i,rows))
    if half_day_cache is not None and day in half_day_cache:
        half=half_day_cache[day]
    else:
        with closing(quotes.connect()) as c:
            half=c.execute('SELECT half_day FROM us_calendar WHERE day=?',(day,)).fetchone()
        if half_day_cache is not None:
            half_day_cache[day]=half
    # Include exact event metadata/fees and baselines; never drop pre-2026 costs.
    # Strip pure audit pointers (source_id / source_record_id) so re-importing
    # an unchanged workbook never invalidates historical five-minute partitions.
    prices=[replace(p,source_id=None) for p in snapshot.prices if p.kind in ('DAILY_CLOSE','ESTIMATE_CLOSE') and p.day<day]
    clean_events=[
        replace(e,source_id=None,metadata={k:v for k,v in e.metadata.items() if k not in _NON_FINANCIAL_EVENT_META})
        for e in snapshot.events
    ]
    clean_actions=[_strip_dict_source_ref(a) for a in snapshot.actions]
    clean_baselines=[_strip_dict_source_ref(b) for b in snapshot.baselines]
    clean_accounts={k:_strip_dict_source_ref(v) for k,v in snapshot.accounts.items()}
    clean_instruments={k:_strip_dict_source_ref(v) for k,v in snapshot.instruments.items()}
    raw_broker_trades=[r for r in snapshot.extras.get('broker_trades',[]) if r['business_date']<=day]
    if scope.ledger == Ledger.PERSON:
        # 人员账本仅依赖本人事件所关联的券商成交及同订单号成交（用于粒度冲突校验），
        # 其他人员的新增或修改成交绝不应污染当前人员的分区依赖哈希。
        linked_trade_ids={e.metadata.get('broker_trade_id') for e in snapshot.events if e.metadata.get('broker_trade_id') is not None}
        linked_orders={
            (r['account_id'], r['broker_order_id'])
            for r in raw_broker_trades
            if r['id'] in linked_trade_ids and r.get('broker_order_id')
        }
        raw_broker_trades=[
            r for r in raw_broker_trades
            if r['id'] in linked_trade_ids
            or (r.get('broker_order_id') and (r['account_id'], r['broker_order_id']) in linked_orders)
        ]
    clean_broker_trades=[_strip_dict_source_ref(r) for r in raw_broker_trades]
    return digest((scope.ledger,scope.person_ids,
                   clean_events,clean_actions,clean_baselines,
                   clean_accounts,clean_instruments,prices,bars,tuple(half) if half else None,
                   clean_broker_trades,
                   tuple(d for d in snapshot.extras.get('trading_days',()) if str(d)<=day)))


def check_changes(source,derived):
    """Record additions/edits/deletions, invalidate before any recomputation.

    Scope uncertainty intentionally expands to the full subsequent period.
    Fine grained engine object hashes still reuse unaffected atomic units.
    """
    if not derived.available:return {'state':'NOT_INITIALIZED','changed':0}
    with closing(derived.connect()) as c:
        version=c.execute("SELECT value FROM metadata WHERE key='checked_algorithm'").fetchone()
    if not version or version[0]!=ALGORITHM:
        with exclusive(derived.path),closing(derived.connect(write=True)) as c:
            c.execute("INSERT OR REPLACE INTO metadata VALUES ('checked_algorithm',?)",(ALGORITHM,));c.commit()
    identity=source_identity(source)
    with closing(derived.connect()) as c:
        previous=c.execute("SELECT value FROM metadata WHERE key='checked_source'").fetchone()
        manifest_ver=c.execute("SELECT value FROM metadata WHERE key='manifest_schema_version'").fetchone()
        if previous and previous[0]==identity and manifest_ver and manifest_ver[0]==_MANIFEST_SCHEMA_VERSION:
            return {'state':'UNCHANGED','changed':0}
        old={(r[0],r[1]):tuple(r[2:]) for r in c.execute('SELECT * FROM source_manifest')}
    migrating_manifest = bool(old) and (not manifest_ver or manifest_ver[0] != _MANIFEST_SCHEMA_VERSION)
    current={}
    legacy_current={} if migrating_manifest else None
    names=('broker_trades','person_operations','historical_baselines','corporate_actions','asset_adjustments','cash_events','market_prices','fx_rates','persons','broker_accounts','instruments','instrument_aliases','broker_fee_records','person_trade_fees')
    with readonly_connection(source) as c:
        existing={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        trade_refs={};operation_refs={}
        trade_orders={}
        trade_to_persons={}
        order_to_persons={}
        fee_trade_refs={}
        for name in names:
            if name not in existing:continue
            primary_key=tuple(r['name'] for r in sorted(c.execute('PRAGMA table_info('+name+')'),key=lambda r:r['pk']) if r['pk'])
            if not primary_key:
                raise ValueError(f'缓存依赖表 {name} 缺少稳定主键，已停止检查；原始数据未改动。')
            for r in c.execute('SELECT * FROM '+name):
                row=dict(r)
                day=next((row.get(k) for k in ('business_date','baseline_date','effective_date','effective_from','trade_date','rate_date') if row.get(k)),None)
                if name=='market_prices' and not day:
                    day=(str(row.get('period_key'))[:7]+'-01') if row.get('price_type')=='MONTH_CLOSE' else '~LIVE'
                detail=(day,row.get('person_id'),row.get('account_id'),row.get('instrument_id'))
                if name=='broker_trades':
                    trade_refs[row['id']]=detail
                    if row.get('broker_order_id'):
                        trade_orders[row['id']]=(row.get('account_id'),row['broker_order_id'])
                if name=='person_operations':
                    operation_refs[row['id']]=detail
                    pid=row.get('person_id')
                    btid=row.get('broker_trade_id')
                    if pid is not None and btid is not None:
                        trade_to_persons.setdefault(btid,set()).add(pid)
                if name in ('broker_fee_records','person_trade_fees'):
                    detail=operation_refs.get(row.get('person_operation_id') or row.get('operation_id')) or trade_refs.get(row.get('broker_trade_id')) or detail
                # Fee tables use broker_trade_id/operation_id rather than id.
                # Preserve existing single-column identities and encode every
                # component of a composite key; never merge rows by a fallback.
                row_key=str(row[primary_key[0]]) if len(primary_key)==1 else dumps(tuple((column,row[column]) for column in primary_key))
                if name=='broker_fee_records' and row.get('broker_trade_id') is not None:
                    fee_trade_refs[row_key]=row['broker_trade_id']
                current[name,row_key]=(digest(financial_row(name,row)),*detail)
                if legacy_current is not None:
                    legacy_current[name,row_key]=(digest(_legacy_financial_row(name,row)),*detail)
        for btid, order_key in trade_orders.items():
            pids = trade_to_persons.get(btid)
            if pids:
                order_to_persons.setdefault(order_key, set()).update(pids)
        if 'history_fact_revisions' in existing:
            for r in c.execute('SELECT day,revision FROM history_fact_revisions'):
                val=(digest(tuple(r)),r['day'],None,None,None)
                current['history_prices',r['day']]=val
                if legacy_current is not None:legacy_current['history_prices',r['day']]=val
            # Close corrections affect cross-day cumulative baselines, while a
            # new 5-minute price only affects its own contribution partition.
            from collections import defaultdict
            closes=defaultdict(list)
            for r in c.execute("SELECT instrument_id,trade_date,stamp_utc,price,confirmation,adjustment,provider FROM history_prices WHERE price_type='DAILY_CLOSE' ORDER BY instrument_id,trade_date,stamp_utc,provider"):
                closes[r['trade_date']].append(tuple(r))
            for day,values in closes.items():
                val=(digest(values),day,None,None,None)
                current['history_closes',day]=val
                if legacy_current is not None:legacy_current['history_closes',day]=val
    # 兼容旧派生缓存库平滑升级：迁移 manifest 格式时先用旧行哈希比对，避免升级后首次检查误触发全量失效
    compare_target = legacy_current if legacy_current is not None else current
    old_had_raw = any(k[0] == 'raw_records' for k in old)
    changes=[]
    for key in old.keys()|compare_target.keys():
        if key[0] == 'raw_records':continue
        if old.get(key)==compare_target.get(key):continue
        for value in (old.get(key),compare_target.get(key)):
            if value:changes.append((key[0],key[1],*value[1:],'SOURCE_CHANGED'))
    with exclusive(derived.path), closing(derived.connect(write=True)) as c:
        c.execute('BEGIN IMMEDIATE')
        for table,row_key,day,person,account,instrument,reason in changes:
            # 1. broker_trades / broker_fee_records：按人员精确隔离，绝不牵连无关人员
            if table in ('broker_trades', 'broker_fee_records'):
                btid = None
                if table == 'broker_trades':
                    try:
                        btid = int(row_key)
                    except (TypeError, ValueError):
                        btid = None
                else:
                    btid = fee_trade_refs.get(row_key)
                affected = set(trade_to_persons.get(btid, ())) if btid is not None else set()
                if btid in trade_orders:
                    affected.update(order_to_persons.get(trade_orders[btid], ()))
                # 券商总账本（person_id=0）受影响
                c.execute('INSERT INTO invalidations(detected_at,table_name,day,person_id,account_id,instrument_id,reason) VALUES (?,?,?,?,?,?,?)',(utcnow(),table,day,0,account,instrument,reason))
                if not (day and day.startswith('~')):
                    if day:
                        c.execute("UPDATE partitions SET status='INVALID' WHERE ledger='BROKER' AND day>=?",(day,))
                    else:
                        c.execute("UPDATE partitions SET status='INVALID' WHERE ledger='BROKER'")
                # 仅对实际关联到该成交/同订单的人员生效，其他人员（如巴小等）0 受影响
                for pid in sorted(affected):
                    c.execute('INSERT INTO invalidations(detected_at,table_name,day,person_id,account_id,instrument_id,reason) VALUES (?,?,?,?,?,?,?)',(utcnow(),table,day,pid,account,instrument,reason))
                    if not (day and day.startswith('~')):
                        if day:
                            c.execute("UPDATE partitions SET status='INVALID' WHERE ledger='PERSON' AND person_id=? AND day>=?",(pid,day))
                        else:
                            c.execute("UPDATE partitions SET status='INVALID' WHERE ledger='PERSON' AND person_id=?",(pid,))
                continue
            # 2. cash_events / asset_adjustments：不参与股票五分钟收益分区，且无 person_id 时仅标记券商总账本(0)
            if table in ('cash_events', 'asset_adjustments'):
                target_pid = person if person is not None else 0
                c.execute('INSERT INTO invalidations(detected_at,table_name,day,person_id,account_id,instrument_id,reason) VALUES (?,?,?,?,?,?,?)',(utcnow(),table,day,target_pid,account,instrument,reason))
                continue
            # 3. person_operations / person_trade_fees：按 person_id 精确隔离
            c.execute('INSERT INTO invalidations(detected_at,table_name,day,person_id,account_id,instrument_id,reason) VALUES (?,?,?,?,?,?,?)',(utcnow(),table,day,person,account,instrument,reason))
            # Broker/order/price metadata can affect ownership reconciliation.
            # Widen when ownership mapping is not provable.
            if day and day.startswith('~'):continue
            if table=='history_prices' and day:
                # Five-minute changes are validated against partition_inputs
                # and the exact checkpoint price prefix by the shared reader.
                # An append leaves old points valid; a correction hides them.
                # A close correction is separately tracked as history_closes.
                continue
            elif table in ('person_operations', 'person_trade_fees') and person is not None and day:
                c.execute("UPDATE partitions SET status='INVALID' WHERE ledger='PERSON' AND person_id=? AND day>=?",(person,day))
            elif table in ('person_operations', 'person_trade_fees') and person is not None:
                c.execute("UPDATE partitions SET status='INVALID' WHERE ledger='PERSON' AND person_id=?",(person,))
            elif day:c.execute("UPDATE partitions SET status='INVALID' WHERE day>=?",(day,))
            else:c.execute("UPDATE partitions SET status='INVALID'")
        if changes or old_had_raw or migrating_manifest or not old:
            c.execute('DELETE FROM source_manifest')
            c.executemany('INSERT INTO source_manifest VALUES (?,?,?,?,?,?,?)',[(t,k,*v) for (t,k),v in current.items()])
        c.execute("INSERT OR REPLACE INTO metadata VALUES ('manifest_schema_version',?)",(_MANIFEST_SCHEMA_VERSION,))
        c.execute("INSERT OR REPLACE INTO metadata VALUES ('checked_source',?)",(identity,));c.commit()
    financial_changed=any(table!='history_prices' and not (day and day.startswith('~'))
                          for table,_rk,day,person,account,instrument,reason in changes)
    return {'state':'CHANGED' if changes else 'UNCHANGED','changed':len(changes),'financial_changed':financial_changed}
