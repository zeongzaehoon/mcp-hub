import time

import pytest

from prd_sync.ch import ChSync, ChTable
from prd_sync.throttle import RunAborted

from .conftest import FAST


def state(ch, prefix, name):
    r = ch.query(f"SELECT mode, status, detail, last_ok_at, wm, pending_hi FROM `{prefix}_prd_sync`.tables FINAL"
                 " WHERE name = {n:String}", parameters={"n": name}).result_rows
    return dict(zip(["mode", "status", "detail", "last_ok_at", "wm", "pending_hi"], r[0])) if r else None


@pytest.fixture
def events(ch, ch_names):
    src_db, prefix = ch_names
    ch.command(f"""CREATE TABLE {src_db}.events (ts DateTime64(3, 'UTC'), company LowCardinality(String),
                   v Decimal(18, 4), tags Array(Nullable(String)), m Map(String, UInt64), ip IPv4,
                   e Enum8('x' = 1, 'y' = 2), secret String)
                   ENGINE = MergeTree ORDER BY (ts, company)""")
    ch.command(f"""INSERT INTO {src_db}.events SELECT toDateTime64('2026-01-01 00:00:00', 3, 'UTC') + number * 60,
                   ['a', 'b'][number % 2 + 1], number / 3, ['t', NULL], map('k', number), '10.0.0.1',
                   ['x', 'y'][number % 2 + 1], 'pii' FROM numbers(50)""")
    return src_db, prefix


def test_incremental_windows_copy_every_row_and_type(ch, ch_cfg, events):
    src_db, prefix = events
    sync = ChSync(ch_cfg(), FAST)
    assert sync.run().startswith("ok")
    q = "SELECT count(), sum(v), arraySort(groupArray(e)), sum(m['k']), any(tags), any(ip) FROM {}.events"
    assert ch.query(q.format(f"`{prefix}{src_db}`")).result_rows == ch.query(q.format(src_db)).result_rows
    st = state(ch, prefix, f"{src_db}.events")
    assert st["mode"] == "incremental" and st["status"] == "ok" and st["pending_hi"] is None

    # new events carry current timestamps; a back-dated insert (older than the position) is not picked up
    ch.command(f"INSERT INTO {src_db}.events SELECT now64(3), 'c', 1, [], map(), '10.0.0.2', 'x', 'p' FROM numbers(7)")
    ch.command(f"INSERT INTO {src_db}.events SELECT '2026-01-01 00:00:30', 'old', 1, [], map(), '10.0.0.2', 'x', 'p'")
    time.sleep(0.01)
    sync.run()
    assert ch.query(f"SELECT countIf(company = 'c'), countIf(company = 'old') FROM `{prefix}{src_db}`.events"
                    ).result_rows == [(7, 0)]


def test_lag_keeps_the_newest_rows_for_the_next_run(ch, ch_cfg, events):
    src_db, prefix = events
    ch.command(f"INSERT INTO {src_db}.events SELECT now64(3) - 30, 'n', 1, [], map(), '10.0.0.3', 'x', 'p'")
    ChSync(ch_cfg(lag_minutes=5), FAST).run()
    assert ch.query(f"SELECT count() FROM `{prefix}{src_db}`.events WHERE company = 'n'").result_rows == [(0,)]
    assert ch.query(f"SELECT count() FROM `{prefix}{src_db}`.events").result_rows == [(50,)]


def test_excluded_column_is_not_copied(ch, ch_cfg, events):
    src_db, prefix = events
    ChSync(ch_cfg(exclude_columns={f"{src_db}.events.secret"}), FAST).run()
    cols = {r[0] for r in ch.query(f"SELECT name FROM system.columns WHERE database = '{prefix}{src_db}'"
                                   " AND table = 'events'").result_rows}
    assert "secret" not in cols and "ts" in cols


def test_unfinished_window_is_cleared_before_it_is_copied_again(ch, ch_cfg, events, monkeypatch):
    src_db, prefix = events
    sync = ChSync(ch_cfg(), FAST)
    real = ChSync._copy
    calls = {"n": 0}

    def crash_after_insert(self, *a, **kw):
        n = real(self, *a, **kw)
        calls["n"] += 1
        if calls["n"] == 2:
            raise RunAborted("container stopped")  # data inserted, window not committed
        return n

    monkeypatch.setattr(ChSync, "_copy", crash_after_insert)
    with pytest.raises(RunAborted):
        sync.run()
    assert state(ch, prefix, f"{src_db}.events")["pending_hi"] is not None
    monkeypatch.setattr(ChSync, "_copy", real)
    sync.run()
    assert ch.query(f"SELECT count(), uniqExact(ts) FROM `{prefix}{src_db}`.events").result_rows == [(50, 50)]


def test_small_table_without_cursor_is_swapped_in_whole(ch, ch_cfg, ch_names):
    src_db, prefix = ch_names
    ch.command(f"CREATE TABLE {src_db}.dim (k String, v UInt8) ENGINE = ReplacingMergeTree ORDER BY k")
    ch.command(f"INSERT INTO {src_db}.dim VALUES ('a', 1), ('b', 2)")
    sync = ChSync(ch_cfg(), FAST)
    sync.run()
    ch.command(f"TRUNCATE TABLE {src_db}.dim")
    ch.command(f"INSERT INTO {src_db}.dim VALUES ('c', 3)")
    sync.run()
    assert ch.query(f"SELECT k FROM `{prefix}{src_db}`.dim").result_rows == [("c",)]
    assert state(ch, prefix, f"{src_db}.dim")["mode"] == "full"


def test_large_table_without_usable_cursor_is_not_read(ch, ch_cfg, ch_names):
    src_db, prefix = ch_names
    # ts exists but is not in the sorting or partition key: a time filter would scan everything
    ch.command(f"CREATE TABLE {src_db}.big (id UInt64, ts DateTime) ENGINE = MergeTree ORDER BY id")
    ch.command(f"INSERT INTO {src_db}.big SELECT number, now() FROM numbers(500)")
    ChSync(ch_cfg(), FAST).run()
    st = state(ch, prefix, f"{src_db}.big")
    assert st["status"] == "skipped"
    assert ch.query(f"EXISTS TABLE `{prefix}{src_db}`.big").result_rows == [(0,)]


def test_date_cursor_copies_complete_days_only(ch, ch_cfg, ch_names):
    src_db, prefix = ch_names
    ch.command(f"CREATE TABLE {src_db}.daily (d Date, id UInt64) ENGINE = MergeTree ORDER BY (d, id)")
    ch.command(f"INSERT INTO {src_db}.daily SELECT toDate('2026-01-01') + number % 40, number FROM numbers(200)")
    ch.command(f"INSERT INTO {src_db}.daily VALUES (today(), 999)")  # today is incomplete: waits for tomorrow
    ChSync(ch_cfg(full_copy_max_rows=10), FAST).run()
    assert ch.query(f"SELECT count() FROM `{prefix}{src_db}`.daily").result_rows == [(200,)]
    assert state(ch, prefix, f"{src_db}.daily")["mode"] == "incremental"


def test_partition_only_cursor_is_not_used(ch, ch_cfg, ch_names):
    src_db, prefix = ch_names
    # a time range would read whole monthly partitions per window
    ch.command(f"CREATE TABLE {src_db}.bymonth (id UInt64, d Date) ENGINE = MergeTree PARTITION BY toYYYYMM(d)"
               " ORDER BY id")
    ch.command(f"INSERT INTO {src_db}.bymonth SELECT number, toDate('2026-01-01') + number % 40 FROM numbers(200)")
    ChSync(ch_cfg(full_copy_max_rows=10), FAST).run()
    assert state(ch, prefix, f"{src_db}.bymonth")["status"] == "skipped"


def test_a_passing_skip_keeps_the_local_copy(ch, ch_cfg, events):
    src_db, prefix = events
    ChSync(ch_cfg(), FAST).run()
    uuid_before = ch.query(f"SELECT uuid FROM system.tables WHERE database = '{prefix}{src_db}' AND name = 'events'"
                           ).result_rows
    ChSync(ch_cfg(cursor_columns=["nope"], full_copy_max_rows=10), FAST).run()   # e.g. a config edit: skipped
    assert state(ch, prefix, f"{src_db}.events")["status"] == "skipped"
    ChSync(ch_cfg(), FAST).run()
    assert ch.query(f"SELECT uuid FROM system.tables WHERE database = '{prefix}{src_db}' AND name = 'events'"
                    ).result_rows == uuid_before
    assert state(ch, prefix, f"{src_db}.events")["status"] == "ok"


def test_large_local_copy_is_not_rebuilt_without_asking(ch, ch_cfg, events):
    from prd_sync.ch import forget
    src_db, prefix = events
    limits = FAST.__class__(**{**FAST.__dict__, "rebuild_max_rows": 10})
    ChSync(ch_cfg(), limits).run()
    ch.command(f"ALTER TABLE {src_db}.events ADD COLUMN note String")
    ChSync(ch_cfg(), limits).run()
    assert state(ch, prefix, f"{src_db}.events")["status"] == "blocked"
    forget(ch, prefix, f"{src_db}.events")
    ChSync(ch_cfg(), limits).run()
    assert state(ch, prefix, f"{src_db}.events")["status"] == "ok"
    assert ch.query(f"SELECT count() FROM system.columns WHERE database = '{prefix}{src_db}' AND table = 'events'"
                    " AND name = 'note'").result_rows == [(1,)]


def test_a_table_that_keeps_timing_out_does_not_block_the_next(ch, ch_cfg, events, monkeypatch):
    from clickhouse_connect.driver.exceptions import DatabaseError
    src_db, prefix = events
    ch.command(f"CREATE TABLE {src_db}.zz (k String) ENGINE = MergeTree ORDER BY k")
    ch.command(f"INSERT INTO {src_db}.zz VALUES ('a')")
    real = ChSync._copy

    def slow(self, s, d, t, *a, **kw):
        if t.name == "events":
            raise DatabaseError("Code: 159. TIMEOUT_EXCEEDED")
        return real(self, s, d, t, *a, **kw)

    monkeypatch.setattr(ChSync, "_copy", slow)
    assert ChSync(ch_cfg(), FAST).run().startswith("partial")
    assert "gave up for this run" in state(ch, prefix, f"{src_db}.events")["detail"]
    assert ch.query(f"SELECT count() FROM `{prefix}{src_db}`.zz").result_rows == [(1,)]


def test_other_engines_are_skipped(ch, ch_cfg, events):
    src_db, prefix = events
    ch.command(f"CREATE VIEW {src_db}.v AS SELECT 1")
    ChSync(ch_cfg(), FAST).run()
    assert state(ch, prefix, f"{src_db}.v")["status"] == "skipped"


def test_source_queries_are_throttled_and_labelled(ch, ch_cfg, events):
    src_db, _ = events
    ChSync(ch_cfg(), FAST).run()
    ch.command("SYSTEM FLUSH LOGS")
    time.sleep(0.5)
    r = ch.query(f"""SELECT count(), uniqExact(Settings['max_threads']), any(Settings['max_threads']),
                            any(Settings['max_execution_time'])
                     FROM system.query_log WHERE log_comment = 'ftg-prd-sync' AND type = 'QueryFinish'
                       AND query LIKE '%{src_db}.events%' AND event_time > now() - 120""").result_rows[0]
    assert r[0] > 0 and r[1] == 1 and r[2] == "1" and r[3] == "5"


def test_replicated_engine_definition_is_made_local():
    t = ChTable("db", "t", "ReplicatedReplacingMergeTree",
                "ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/db/t', '{replica}', ver) "
                "PARTITION BY toYYYYMM(ts) ORDER BY (k, ts) TTL ts + toIntervalDay(30) TO DISK 's3' "
                "SETTINGS storage_policy = 'tiered', index_granularity = 8192", "k, ts", "toYYYYMM(ts)", 1, 1)
    assert t.local_engine() == "ReplacingMergeTree(ver) PARTITION BY toYYYYMM(ts) ORDER BY (k, ts)"
    t.engine_full = "SharedMergeTree('/clickhouse/tables/{uuid}/{shard}', '{replica}') ORDER BY k SETTINGS x = 1"
    assert t.local_engine() == "MergeTree() ORDER BY k"
    t.engine_full = "ReplicatedMergeTree() ORDER BY k"   # paths from the server's default_replica_path
    assert t.local_engine() == "MergeTree() ORDER BY k"


def test_run_bookkeeping_returns_an_aware_start(ch_cfg):
    from datetime import UTC, datetime
    sync = ChSync(ch_cfg(), FAST)
    assert sync.last_started() is None
    sync.mark(started=True, status="running")
    started = sync.last_started()
    assert started.tzinfo is not None and (datetime.now(UTC) - started).total_seconds() < 60
    sync.mark(started=False, status="ok")
    assert sync.last_started() == started


def test_next_run_is_recorded_for_readers(ch_cfg):
    from datetime import timedelta

    from prd_sync.ch import connect
    sync = ChSync(ch_cfg(), FAST)
    sync.mark(started=True, status="running", interval=timedelta(hours=4))
    sync.mark(started=False, status="ok")
    dst = connect(ch_cfg().target_dsn, timeout_s=30)
    try:
        started, nxt = dst.query("SELECT toUnixTimestamp64Micro(started_at), toUnixTimestamp64Micro(next_at)"
                                 f" FROM {sync.state_db}.runs FINAL WHERE engine = 'ch'").result_rows[0]
    finally:
        dst.close()
    assert nxt - started == 4 * 3600 * 1_000_000
