"""历史曲线派生缓存提速与防雪崩回归测试（P0 + P1）。"""
import shutil
import sqlite3
from contextlib import closing
from datetime import date

import pandas as pd

from portfolio.domain.models import Ledger, QueryScope
from portfolio.services.derived_builder import (
    build_all,
    prune_invalidations,
    publish_day_partitions,
)
from portfolio.services.derived_dependencies import (
    _MANIFEST_SCHEMA_VERSION,
    _legacy_financial_row,
    check_changes,
    partition_dependency,
    source_identity,
)
from portfolio.services.derived_store import ALGORITHM, DerivedStore, digest, utcnow
from portfolio.services.intraday_history import source_version
from portfolio.services.quote_store import QuoteStore
from portfolio.sync.database_sync import _apply_trades


def _copy_demo(demo_path, tmp_path, name="ledger.sqlite3"):
    dst = tmp_path / name
    shutil.copy2(demo_path, dst)
    return dst


def _seed_partition(derived, ledger, person, day, status="HISTORICAL_OBSERVED"):
    with closing(derived.connect(write=True)) as c:
        c.execute(
            "INSERT OR REPLACE INTO partitions VALUES (?,?,?,?,?,?,?,?)",
            (ledger, person, day, "dep-init", ALGORITHM, status, "", utcnow()),
        )
        c.commit()


def test_source_record_id_and_raw_records_churn_never_invalidates_history(demo_path, tmp_path):
    """P0 核心：重导 Excel 仅刷新 raw_records 与 source_record_id，绝不触发历史分区失效。"""
    db = _copy_demo(demo_path, tmp_path)
    derived = DerivedStore(db, tmp_path / "derived.sqlite3")
    derived.initialize()
    quotes = QuoteStore(tmp_path / "quotes.sqlite3", source=db)
    with closing(quotes.connect()):
        pass

    # 初次建立 manifest 与两个历史分区
    check_changes(db, derived)
    with closing(derived.connect()) as c:
        inv_before = c.execute("SELECT count(*) FROM invalidations").fetchone()[0]
    _seed_partition(derived, "PERSON", 1, "2026-01-05")
    _seed_partition(derived, "PERSON", 1, "2026-01-08")

    fin_id_before = source_identity(db, financial_only=True)
    dep_before = partition_dependency(
        db, quotes, QueryScope(date(2026, 1, 5), ledger=Ledger.PERSON, person_ids=(1,)), "2026-01-05"
    )

    # 模拟重新导入整份 Excel：新增 import_batch + raw_records，并改写全部历史行的 source_record_id
    with sqlite3.connect(db) as c:
        c.execute(
            """
            INSERT INTO import_batches(
                batch_key, source_kind, source_scope, source_path, content_sha256,
                parser_version, status, imported_at_utc, record_count, input_role
            ) VALUES ('REIMPORT:1','EXCEL','TRADE_FLOW:LONGBRIDGE','交易流水.xlsx','sha-new','v1','SUCCESS','2026-12-02T07:00:00Z',10,'LIVE_SOURCE')
            """
        )
        batch_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute(
            """
            INSERT INTO raw_records(
                import_batch_id, source_locator, payload_json, payload_sha256,
                parse_status, source_sheet, source_row, record_kind
            ) VALUES (?,'loc:new','{"ok":1}','psha-new','ACCEPTED','longbridge',2,'DATA')
            """,
            (batch_id,),
        )
        new_raw_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("UPDATE broker_trades SET source_record_id=?", (new_raw_id,))
        c.execute("UPDATE person_operations SET source_record_id=?", (new_raw_id,))
        c.commit()

    # 1. 财务指纹与分区依赖哈希必须完全不变
    assert source_identity(db, financial_only=True) == fin_id_before
    dep_after = partition_dependency(
        db, quotes, QueryScope(date(2026, 1, 5), ledger=Ledger.PERSON, person_ids=(1,)), "2026-01-05"
    )
    assert dep_after == dep_before

    # 2. check_changes 必须 0 变动、0 失效
    res = check_changes(db, derived)
    assert res["changed"] == 0
    assert res["financial_changed"] is False
    with closing(derived.connect()) as c:
        statuses = dict(c.execute("SELECT day, status FROM partitions WHERE ledger='PERSON' AND person_id=1").fetchall())
        inv_cnt = c.execute("SELECT count(*) FROM invalidations").fetchone()[0]
    assert statuses == {"2026-01-05": "HISTORICAL_OBSERVED", "2026-01-08": "HISTORICAL_OBSERVED"}
    assert inv_cnt == inv_before

    # 3. 真正修改一笔关联到人员 1 的成交数量，必须精准失效 >= 2026-01-08
    with sqlite3.connect(db) as c:
        row_id = c.execute(
            "SELECT broker_trade_id FROM person_operations WHERE person_id=1 AND broker_trade_id IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
        c.execute(
            "UPDATE broker_trades SET business_date='2026-01-08', quantity_e8=quantity_e8+100000000 WHERE id=?",
            (row_id,),
        )
        c.commit()

    assert source_identity(db, financial_only=True) != fin_id_before
    res2 = check_changes(db, derived)
    assert res2["financial_changed"] is True
    assert res2["changed"] > 0
    with closing(derived.connect()) as c:
        statuses2 = dict(c.execute("SELECT day, status FROM partitions WHERE ledger='PERSON' AND person_id=1").fetchall())
    assert statuses2["2026-01-08"] == "INVALID"


def test_legacy_manifest_migration_zero_false_invalidation(demo_path, tmp_path):
    """P0 平滑升级：旧版派生库含旧格式 source_manifest + raw_records 时，首次检查 0 误失效并自动升级。"""
    db = _copy_demo(demo_path, tmp_path)
    derived = DerivedStore(db, tmp_path / "derived.sqlite3")
    derived.initialize()
    _seed_partition(derived, "PERSON", 1, "2026-01-05")

    # 人工模拟老版 source_manifest（用含 source_record_id 的旧哈希 + 塞入历史 raw_records 条目，且不写 manifest_schema_version）
    with sqlite3.connect(db) as src, closing(derived.connect(write=True)) as dst:
        src.row_factory = sqlite3.Row
        existing_tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        old_rows = []
        for name in (
            "broker_trades", "person_operations", "historical_baselines", "corporate_actions",
            "asset_adjustments", "cash_events", "market_prices", "fx_rates",
            "persons", "broker_accounts", "instruments", "instrument_aliases",
            "broker_fee_records", "person_trade_fees",
        ):
            if name not in existing_tables:
                continue
            pks = [r["name"] for r in sorted(src.execute(f"PRAGMA table_info({name})"), key=lambda r: r["pk"]) if r["pk"]]
            for r in src.execute(f"SELECT * FROM {name}"):
                d = dict(r)
                day = next((d.get(k) for k in ("business_date", "baseline_date", "effective_date", "effective_from", "trade_date", "rate_date") if d.get(k)), None)
                if name == "market_prices" and not day:
                    day = (str(d.get("period_key"))[:7] + "-01") if d.get("price_type") == "MONTH_CLOSE" else "~LIVE"
                rkey = str(d[pks[0]])
                old_rows.append((name, rkey, digest(_legacy_financial_row(name, d)), day, d.get("person_id"), d.get("account_id"), d.get("instrument_id")))
        old_rows.append(("raw_records", "999999", "deadbeef", "2025-01-16", None, None, None))
        dst.executemany("INSERT INTO source_manifest VALUES (?,?,?,?,?,?,?)", old_rows)
        dst.execute("INSERT OR REPLACE INTO metadata VALUES ('checked_source','old-identity')")
        dst.commit()

    # 首次升级检查：0 误失效，且自动清理 raw_records 并打上新版 schema 标记
    res = check_changes(db, derived)
    assert res["changed"] == 0
    assert res["financial_changed"] is False
    with closing(derived.connect()) as c:
        assert c.execute("SELECT status FROM partitions WHERE day='2026-01-05'").fetchone()[0] == "HISTORICAL_OBSERVED"
        assert c.execute("SELECT count(*) FROM source_manifest WHERE table_name='raw_records'").fetchone()[0] == 0
        assert c.execute("SELECT value FROM metadata WHERE key='manifest_schema_version'").fetchone()[0] == _MANIFEST_SCHEMA_VERSION


def test_apply_trades_preserves_source_record_id_for_unchanged_rows(demo_path, tmp_path):
    """P0 同步层：_apply_trades 在业务字段完全未变时不刷写老成交的 source_record_id。"""
    db = _copy_demo(demo_path, tmp_path)
    with sqlite3.connect(db) as c:
        c.row_factory = sqlite3.Row
        acc_id = c.execute("SELECT id FROM broker_accounts LIMIT 1").fetchone()["id"]
        c.execute("UPDATE broker_accounts SET broker_code='LONGBRIDGE' WHERE id=?", (acc_id,))
        c.execute(
            "UPDATE broker_trades SET amount_basis='LEGACY', broker_order_id='ORD-STABLE-1', assignment_text='' "
            "WHERE id=(SELECT id FROM broker_trades WHERE account_id=? AND record_state='ACTIVE' AND accounting_role='ACCOUNT_LEDGER' ORDER BY id LIMIT 1)",
            (acc_id,),
        )
        existing = c.execute(
            """
            SELECT bt.id, bt.source_record_id, bt.book_time, bt.side, bt.quantity_e8, bt.price_e8,
                   bt.calculation_amount_e8, bt.broker_order_id, bt.assignment_text, i.symbol
            FROM broker_trades bt JOIN instruments i ON i.id=bt.instrument_id
            WHERE bt.account_id=? AND bt.record_state='ACTIVE' AND bt.accounting_role='ACCOUNT_LEDGER'
            ORDER BY bt.id LIMIT 1
            """,
            (acc_id,),
        ).fetchone()
        assert existing is not None
        orig_raw_id = existing["source_record_id"]

        # 插入一条新的 raw_records 作为新批次指针
        batch_id = c.execute("SELECT id FROM import_batches LIMIT 1").fetchone()["id"]
        c.execute(
            """
            INSERT INTO raw_records(
                import_batch_id, source_locator, payload_json, payload_sha256,
                parse_status, source_sheet, source_row, record_kind
            ) VALUES (?,'loc:sync-test','{"v":2}','sha-sync-test','ACCEPTED','longbridge',99,'DATA')
            """,
            (batch_id,),
        )
        new_raw_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]

        df = pd.DataFrame(
            [
                {
                    "交易时间": existing["book_time"],
                    "Ticker": existing["symbol"],
                    "方向": "买入" if existing["side"] == "BUY" else "卖出",
                    "成交数量": existing["quantity_e8"] / 1e8,
                    "成交均价": existing["price_e8"] / 1e8,
                    "成交金额": existing["calculation_amount_e8"] / 1e8,
                    "订单ID": existing["broker_order_id"] or "",
                    "谁": existing["assignment_text"] or "",
                    "__source_row": 2,
                }
            ]
        )
        changed = _apply_trades(
            c, "LONGBRIDGE", df, source_ids={2: new_raw_id}, reverse_missing=False, authoritative_source=True
        )
        assert changed == 0
        after_raw_id = c.execute("SELECT source_record_id FROM broker_trades WHERE id=?", (existing["id"],)).fetchone()[0]
        assert after_raw_id == orig_raw_id


def test_build_all_fast_no_exposure_batch_and_publish_day_partitions(demo_path, tmp_path):
    """P1 核心：空仓日期快速批量写入 NO_EXPOSURE 并按日单事务批量发布，二次运行 100% 跳过。"""
    db = _copy_demo(demo_path, tmp_path)
    quotes = QuoteStore(tmp_path / "quotes.sqlite3", source=db)
    # 写入 2026-01-02 ~ 2026-01-06 交易日历（2026-01-02 人员 2 尚无任何持仓与成交）
    with closing(quotes.connect()) as qc:
        for d in ("2026-01-02", "2026-01-05", "2026-01-06"):
            qc.execute("INSERT OR REPLACE INTO us_calendar VALUES (?,0)", (d,))
        qc.commit()

    staging = DerivedStore(db, tmp_path / "staging.sqlite3")
    published = DerivedStore(db, tmp_path / "published.sqlite3")
    staging.initialize()
    published.initialize()

    expected_src = source_version(db)
    released_calls = []

    def on_day(day, owners):
        cnt = publish_day_partitions(staging, published, quotes, day, owners, expected_src)
        released_calls.append((day, len(owners), cnt))

    res = build_all(
        db,
        staging,
        quotes,
        start=date(2026, 1, 2),
        end=date(2026, 1, 6),
        force=False,
        progress=lambda _msg: None,
        on_day_partitions=on_day,
    )
    assert res["errors"] == 0
    assert res["no_exposure_fast"] > 0
    assert len(released_calls) == res["days"]  # 按交易日批量发布，而非按人逐个发布
    assert all(cnt == owners_n for _, owners_n, cnt in released_calls)
    # 必须严格从最新交易日倒序处理，确保昨日/今日分区第一时间就绪而不被甩到队列末尾
    release_days = [day for day, _, _ in released_calls]
    assert release_days == sorted(release_days, reverse=True)

    with closing(published.connect()) as c:
        no_exp = c.execute("SELECT count(*) FROM partitions WHERE status='NO_EXPOSURE'").fetchone()[0]
        totals = c.execute("SELECT count(*) FROM objects WHERE kind='owner-day-pnl'").fetchone()[0]
    assert no_exp == res["no_exposure_fast"]
    assert totals >= no_exp

    # 二次增量运行：所有分区 100% 命中跳过，不再重复计算
    released_calls.clear()
    res2 = build_all(
        db,
        staging,
        quotes,
        start=date(2026, 1, 2),
        end=date(2026, 1, 6),
        force=False,
        progress=lambda _msg: None,
        on_day_partitions=on_day,
    )
    assert res2["skipped"] == res["days"] * (res["people"] + 1)
    assert res2["no_exposure_fast"] == 0
    assert released_calls == []


def test_prune_invalidations_trims_stale_rows_and_keeps_recent(demo_path, tmp_path):
    """P1 日志瘦身：裁剪早于 report_checked 的过期 invalidations，保留近期记录与新变更。"""
    db = _copy_demo(demo_path, tmp_path)
    derived = DerivedStore(db, tmp_path / "derived.sqlite3")
    derived.initialize()

    with closing(derived.connect(write=True)) as c:
        c.execute("INSERT OR REPLACE INTO metadata VALUES ('report_checked:PERSON:1','2026-12-01T10:00:00+00:00')")
        c.execute("INSERT OR REPLACE INTO metadata VALUES ('report_checked:BROKER:0','2026-12-01T11:00:00+00:00')")
        old_rows = [
            (f"2026-11-{(i % 28) + 1:02d}T00:00:{i % 60:02d}+00:00", "broker_trades", "2026-01-05", None, 1, 1, "SOURCE_CHANGED")
            for i in range(500)
        ]
        new_rows = [
            (f"2026-12-02T0{i}:00:00+00:00", "broker_trades", "2026-12-02", None, 1, 1, "SOURCE_CHANGED")
            for i in range(5)
        ]
        c.executemany(
            "INSERT INTO invalidations(detected_at,table_name,day,person_id,account_id,instrument_id,reason) VALUES (?,?,?,?,?,?,?)",
            old_rows + new_rows,
        )
        c.commit()

    deleted = prune_invalidations(derived, keep_recent=50)
    assert deleted == 455
    with closing(derived.connect()) as c:
        total_left = c.execute("SELECT count(*) FROM invalidations").fetchone()[0]
        new_left = c.execute("SELECT count(*) FROM invalidations WHERE detected_at >= '2026-12-01T10:00:00+00:00'").fetchone()[0]
    assert total_left == 50
    assert new_left == 5


def test_editing_person1_trade_does_not_invalidate_other_persons(demo_path, tmp_path):
    """人员级精准隔离：新增/修改人员 1（个人）的成交与 broker_trades，绝不失效人员 2（他人）的分区、报表与依赖哈希。"""
    from portfolio.services.derived_builder import _reusable_reports
    from portfolio.services.derived_store import REPORT_ALGORITHM

    db = _copy_demo(demo_path, tmp_path)
    derived = DerivedStore(db, tmp_path / "derived.sqlite3")
    derived.initialize()
    quotes = QuoteStore(tmp_path / "quotes.sqlite3", source=db)
    with closing(quotes.connect()):
        pass

    check_changes(db, derived)
    # 分别为 人员 1、人员 2、券商总账(0) 预置有效分区与可复用报表元信息
    _seed_partition(derived, "PERSON", 1, "2026-01-05")
    _seed_partition(derived, "PERSON", 1, "2026-01-08")
    _seed_partition(derived, "PERSON", 2, "2026-01-05")
    _seed_partition(derived, "PERSON", 2, "2026-01-08")
    _seed_partition(derived, "BROKER", 0, "2026-01-08")
    checked_ts = utcnow()
    with closing(derived.connect(write=True)) as c:
        for lg, pid in (("PERSON", 1), ("PERSON", 2), ("BROKER", 0)):
            c.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (f"report_checked:{lg}:{pid}", checked_ts))
            c.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (f"report_algorithm:{lg}:{pid}", REPORT_ALGORITHM))
            c.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (f"report_through:{lg}:{pid}", "2026-01-10"))
            c.execute("INSERT OR REPLACE INTO metadata VALUES (?,?)", (f"report_quotes:{lg}:{pid}", "{}"))
        c.commit()

    p2_dep_before = partition_dependency(
        db, quotes, QueryScope(date(2026, 1, 8), ledger=Ledger.PERSON, person_ids=(2,)), "2026-01-08"
    )

    # 模拟新增一笔 2026-01-08 仅属于人员 1（个人）的券商成交 + 对应 person_operations
    with sqlite3.connect(db) as c:
        acc_id = c.execute("SELECT id FROM broker_accounts LIMIT 1").fetchone()[0]
        inst_id = c.execute("SELECT id FROM instruments LIMIT 1").fetchone()[0]
        raw_id = c.execute("SELECT id FROM raw_records LIMIT 1").fetchone()[0]
        c.execute(
            """
            INSERT INTO broker_trades(
                trade_key, account_id, instrument_id, broker_order_id, record_granularity,
                side, business_date, book_time, quantity_e8, price_e8, calculation_amount_e8,
                amount_basis, currency, record_state, accounting_role, assignment_text, source_record_id
            ) VALUES ('TK-P1-ONLY', ?, ?, 'ORD-P1-NEW', 'ORDER_TOTAL', 'BUY', '2026-01-08', '2026-01-08 10:00:00',
                      100000000, 10000000000, 10000000000, 'LEGACY', 'USD', 'ACTIVE', 'ACCOUNT_LEDGER', '', ?)
            """,
            (acc_id, inst_id, raw_id),
        )
        new_bt_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        next_seq = c.execute("SELECT coalesce(max(sequence_no),0)+1 FROM person_operations").fetchone()[0]
        c.execute(
            """
            INSERT INTO person_operations(
                operation_key, person_id, account_id, instrument_id, broker_trade_id,
                operation_kind, side, business_date, book_time, sequence_no,
                quantity_e8, price_e8, amount_e8, amount_basis, currency,
                link_status, source_record_id
            ) VALUES ('OP-P1-ONLY', 1, ?, ?, ?, 'MARKET_TRADE', 'BUY', '2026-01-08', '2026-01-08 10:00:00', ?,
                      100000000, 10000000000, 10000000000, 'LEGACY', 'USD', 'LINKED', ?)
            """,
            (acc_id, inst_id, new_bt_id, next_seq, raw_id),
        )
        c.commit()

    res = check_changes(db, derived)
    assert res["financial_changed"] is True

    with closing(derived.connect()) as c:
        part_map = {
            (r[0], r[1], r[2]): r[3]
            for r in c.execute("SELECT ledger, person_id, day, status FROM partitions")
        }
    # 人员 1 的 2026-01-08 及券商总账 2026-01-08 精准失效；人员 1 的更早日期 2026-01-05 保持有效
    assert part_map[("PERSON", 1, "2026-01-08")] == "INVALID"
    assert part_map[("BROKER", 0, "2026-01-08")] == "INVALID"
    assert part_map[("PERSON", 1, "2026-01-05")] == "HISTORICAL_OBSERVED"

    # 关键断言：人员 2（他人/巴小）的所有分区、报表复用状态与分区依赖哈希 100% 不受影响！
    assert part_map[("PERSON", 2, "2026-01-05")] == "HISTORICAL_OBSERVED"
    assert part_map[("PERSON", 2, "2026-01-08")] == "HISTORICAL_OBSERVED"
    assert _reusable_reports(derived, "PERSON", 2, "2026-01-10", {}) is True
    assert _reusable_reports(derived, "PERSON", 1, "2026-01-10", {}) is False
    assert _reusable_reports(derived, "BROKER", 0, "2026-01-10", {}) is False

    p2_dep_after = partition_dependency(
        db, quotes, QueryScope(date(2026, 1, 8), ledger=Ledger.PERSON, person_ids=(2,)), "2026-01-08"
    )
    assert p2_dep_after == p2_dep_before

