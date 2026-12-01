import psycopg
import pytest

from prd_sync.pg import PgSync, connect_source

from .conftest import FAST


def rows(conn, query):
    return conn.execute(query).fetchall()


def state(dst, name):
    r = dst.execute("SELECT mode, status, detail, last_ok_at, source_estimate FROM _prd_sync.tables WHERE name = %s",
                    (name,)).fetchone()
    return dict(zip(["mode", "status", "detail", "last_ok_at", "estimate"], r)) if r else None


@pytest.fixture
def orders(src, pg_schema):
    t = f"{pg_schema}.orders"
    src.execute(f"""CREATE TABLE {t} (id int PRIMARY KEY, name text, amount numeric(10,2),
                    updated_at timestamptz NOT NULL)""")
    src.execute(f"CREATE INDEX ON {t} (updated_at)")
    # ties on updated_at across batch boundaries (batch_rows=3)
    src.execute(f"""INSERT INTO {t} SELECT g, 'n' || g, g * 1.5, '2026-01-01'::timestamptz + (g / 4) * interval '1 h'
                    FROM generate_series(1, 20) g""")
    src.execute(f"ANALYZE {t}")
    return t


def test_incremental_copies_everything_through_ties_and_picks_up_changes(src, dst, pg_cfg, orders):
    sync = PgSync(pg_cfg(), FAST)
    assert sync.run().startswith("ok")
    assert rows(dst, f"SELECT count(*), sum(amount) FROM {orders}") == [(20, sum(g * 1.5 for g in range(1, 21)))]
    st = state(dst, orders)
    assert st["mode"] == "incremental" and st["status"] == "ok" and st["last_ok_at"] is not None

    src.execute(f"UPDATE {orders} SET name = 'changed', updated_at = '2026-02-01' WHERE id = 2")
    src.execute(f"INSERT INTO {orders} VALUES (21, 'new', 1, '2026-02-02')")
    assert sync.run().startswith("ok")
    assert rows(dst, f"SELECT name FROM {orders} WHERE id IN (2, 21) ORDER BY id") == [("changed",), ("new",)]
    assert rows(dst, f"SELECT count(*) FROM {orders}") == [(21,)]


def test_late_commit_inside_the_lookback_is_picked_up(src, dst, pg_cfg, orders):
    sync = PgSync(pg_cfg(), FAST)
    sync.run()
    # committed after the run with a timestamp 5 minutes before the stored position (lookback 10 min)
    src.execute(f"INSERT INTO {orders} VALUES (99, 'late', 1, '2026-01-01 04:55')")
    sync.run()
    assert rows(dst, f"SELECT name FROM {orders} WHERE id = 99") == [("late",)]


def test_reconcile_drops_deleted_rows_and_fetches_missed_ones(src, dst, pg_cfg, orders):
    sync = PgSync(pg_cfg(), FAST)
    sync.run()
    src.execute(f"DELETE FROM {orders} WHERE id IN (3, 7)")
    # far older than the lookback: only the reconcile can find it
    src.execute(f"INSERT INTO {orders} VALUES (50, 'old', 1, '2020-01-01')")
    dst.execute("UPDATE _prd_sync.tables SET last_reconcile_at = now() - interval '8 days' WHERE name = %s", (orders,))
    sync.run()
    ids = {r[0] for r in rows(dst, f"SELECT id FROM {orders}")}
    assert 3 not in ids and 7 not in ids and 50 in ids
    assert "2 deleted, 1 fetched" in state(dst, orders)["detail"]


def test_small_table_without_key_is_fully_replaced(src, dst, pg_cfg, pg_schema):
    t = f"{pg_schema}.codes"
    src.execute(f"CREATE TABLE {t} (code text, label text)")
    src.execute(f"INSERT INTO {t} VALUES ('a', 'A'), ('b', 'B')")
    src.execute(f"ANALYZE {t}")
    sync = PgSync(pg_cfg(), FAST)
    sync.run()
    src.execute(f"DELETE FROM {t} WHERE code = 'a'")
    src.execute(f"INSERT INTO {t} VALUES ('c', 'C')")
    sync.run()
    assert rows(dst, f"SELECT code FROM {t} ORDER BY 1") == [("b",), ("c",)]
    assert state(dst, t)["mode"] == "full"


def test_large_table_without_cursor_index_is_not_read(src, dst, pg_cfg, pg_schema):
    t = f"{pg_schema}.big"
    src.execute(f"CREATE TABLE {t} (id int PRIMARY KEY, updated_at timestamptz)")
    src.execute(f"INSERT INTO {t} SELECT g, now() FROM generate_series(1, 500) g")
    src.execute(f"ANALYZE {t}")
    PgSync(pg_cfg(), FAST).run()
    st = state(dst, t)
    assert st["status"] == "skipped" and "no indexed cursor column" in st["detail"]
    assert rows(dst, f"SELECT to_regclass('{t}')") == [(None,)]


def test_unanalyzed_table_is_judged_by_its_size_on_disk(src, dst, pg_cfg, pg_schema):
    small, big = f"{pg_schema}.fresh", f"{pg_schema}.fresh_big"
    src.execute(f"CREATE TABLE {small} (v int)")
    src.execute(f"INSERT INTO {small} VALUES (1), (2)")
    src.execute(f"CREATE TABLE {big} (v text)")
    src.execute(f"INSERT INTO {big} SELECT repeat('x', 1000) FROM generate_series(1, 3000)")  # > 1 MiB
    assert src.execute(f"SELECT reltuples FROM pg_class WHERE oid = '{big}'::regclass").fetchone()[0] < 0
    PgSync(pg_cfg(), FAST).run()
    assert state(dst, small)["mode"] == "full" and rows(dst, f"SELECT count(*) FROM {small}") == [(2,)]
    assert state(dst, big)["status"] == "skipped"


def test_excluded_columns_never_leave_the_source(src, dst, pg_cfg, orders):
    PgSync(pg_cfg(exclude_columns={f"{orders}.name"}), FAST).run()
    cols = {r[0] for r in rows(dst, f"""SELECT column_name FROM information_schema.columns
                                       WHERE table_schema || '.' || table_name = '{orders}'""")}
    assert "name" not in cols and {"id", "amount", "updated_at"} <= cols


def test_column_change_rebuilds_the_local_table(src, dst, pg_cfg, orders):
    sync = PgSync(pg_cfg(), FAST)
    sync.run()
    src.execute(f"ALTER TABLE {orders} ADD COLUMN note text DEFAULT 'x'")
    sync.run()
    assert rows(dst, f"SELECT count(*), min(note) FROM {orders}") == [(20, "x")]


def test_enum_and_extension_types_arrive_as_text(src, dst, pg_cfg, pg_schema):
    src.execute(f"CREATE TYPE {pg_schema}.mood AS ENUM ('ok', 'bad')")
    t = f"{pg_schema}.feel"
    src.execute(f"CREATE TABLE {t} (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), m {pg_schema}.mood, "
                "tags text[], doc jsonb, updated_at timestamptz NOT NULL DEFAULT now())")
    src.execute(f"CREATE INDEX ON {t} (updated_at)")
    src.execute(f"""INSERT INTO {t} (m, tags, doc) VALUES ('ok', '{{a,b}}', '{{"k": 1}}'), ('bad', NULL, NULL)""")
    src.execute(f"ANALYZE {t}")
    PgSync(pg_cfg(), FAST).run()
    assert sorted(rows(dst, f"SELECT m, tags, doc FROM {t}"), key=str) == \
        sorted([("ok", ["a", "b"], {"k": 1}), ("bad", None, None)], key=str)
    assert rows(dst, f"SELECT data_type FROM information_schema.columns WHERE table_schema = '{pg_schema}' "
                     "AND table_name = 'feel' AND column_name = 'm'") == [("text",)]


def test_text_primary_keys_page_bytewise(src, dst, pg_cfg, pg_schema):
    t = f"{pg_schema}.words"
    src.execute(f"CREATE TABLE {t} (k text PRIMARY KEY, updated_at timestamptz NOT NULL DEFAULT '2026-01-01')")
    src.execute(f"CREATE INDEX ON {t} (updated_at)")
    src.execute(f"INSERT INTO {t} (k) VALUES ('a'), ('B'), ('b'), ('Z'), ('_x'), ('é'), ('10'), ('9')")
    src.execute(f"ANALYZE {t}")
    PgSync(pg_cfg(), FAST).run()
    assert rows(dst, f"SELECT count(*) FROM {t}") == [(8,)]


def test_source_session_is_read_only_and_time_limited(pg_cfg):
    with connect_source(pg_cfg().source_dsn, FAST) as c:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            c.execute("CREATE TABLE should_not_exist (x int)")
        with pytest.raises(psycopg.errors.QueryCanceled):
            c.execute("SELECT pg_sleep(6)")
        assert c.execute("SELECT current_setting('application_name')").fetchone()[0] == "ftg-prd-sync"


def test_a_table_that_keeps_timing_out_does_not_block_the_next(src, dst, pg_cfg, orders, pg_schema, monkeypatch):
    other = f"{pg_schema}.zz_after"
    src.execute(f"CREATE TABLE {other} (id int PRIMARY KEY, updated_at timestamptz NOT NULL DEFAULT now())")
    src.execute(f"CREATE INDEX ON {other} (updated_at)")
    src.execute(f"INSERT INTO {other} (id) VALUES (1), (2)")
    src.execute(f"ANALYZE {other}")
    sync = PgSync(pg_cfg(), FAST)
    real = PgSync._copy
    calls = {"n": 0}

    def flaky(self, s, d, query, params):
        if "orders" in query.as_string(s):
            calls["n"] += 1
            if calls["n"] >= 3:
                raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
        return real(self, s, d, query, params)

    monkeypatch.setattr(PgSync, "_copy", flaky)
    assert sync.run().startswith("partial")
    assert "gave up for this run" in state(dst, orders)["detail"]
    assert rows(dst, f"SELECT count(*) FROM {other}") == [(2,)]       # the table after it still synced
    copied = rows(dst, f"SELECT count(*) FROM {orders}")[0][0]
    assert 0 < copied < 20 and state(dst, orders)["last_ok_at"] is None  # kept, not marked complete
    monkeypatch.setattr(PgSync, "_copy", real)
    assert sync.run().startswith("ok")
    assert rows(dst, f"SELECT count(*) FROM {orders}") == [(20,)]


def test_bulk_update_group_larger_than_a_batch(src, dst, pg_cfg, orders):
    sync = PgSync(pg_cfg(), FAST)
    sync.run()
    # one transaction stamps 15 rows with the same updated_at (batch is 3 rows)
    src.execute(f"UPDATE {orders} SET name = 'bulk', updated_at = '2026-03-01' WHERE id <= 15")
    src.execute(f"INSERT INTO {orders} VALUES (30, 'after', 1, '2026-03-02')")
    assert sync.run().startswith("ok")
    assert rows(dst, f"SELECT count(*) FILTER (WHERE name = 'bulk'), count(*) FROM {orders}") == [(15, 21)]


def test_a_group_larger_than_one_statement_is_read_in_key_pages(src, dst, pg_cfg, orders):
    sync = PgSync(pg_cfg(full_copy_max_rows=10), FAST)
    sync.run()
    # e.g. a migration stamping every row: 20 rows share one value, more than a single statement may read
    src.execute(f"UPDATE {orders} SET name = 'migrated', updated_at = '2026-03-01'")
    assert sync.run().startswith("ok"), state(dst, orders)
    assert rows(dst, f"SELECT count(*) FILTER (WHERE name = 'migrated') FROM {orders}") == [(20,)]
    # and the run after that moves on past the group
    src.execute(f"INSERT INTO {orders} VALUES (77, 'later', 1, '2026-03-02')")
    sync.run()
    assert rows(dst, f"SELECT name FROM {orders} WHERE id = 77") == [("later",)]


def test_a_passing_skip_keeps_the_local_copy(src, dst, pg_cfg, orders, pg_schema):
    sync = PgSync(pg_cfg(), FAST)
    sync.run()
    oid = rows(dst, f"SELECT '{orders}'::regclass::oid")[0][0]
    idx = rows(src, f"SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = '{orders}'::regclass"
                    " AND NOT indisprimary")[0][0]
    src.execute(f"DROP INDEX {idx}")              # e.g. REINDEX / CREATE INDEX CONCURRENTLY in progress
    src.execute(f"INSERT INTO {orders} SELECT g, 'x', 1, now() + g * interval '1 ms' FROM generate_series(100, 400) g")
    src.execute(f"ANALYZE {orders}")
    sync.run()
    assert state(dst, orders)["status"] == "skipped"
    src.execute(f"CREATE INDEX ON {orders} (updated_at)")
    sync.run()
    assert rows(dst, f"SELECT '{orders}'::regclass::oid")[0][0] == oid   # not dropped and re-read
    assert state(dst, orders)["status"] == "ok", state(dst, orders)


def test_precision_timestamps_are_cursors(src, dst, pg_cfg, pg_schema):
    t = f"{pg_schema}.rails"
    src.execute(f"CREATE TABLE {t} (id bigint PRIMARY KEY, updated_at timestamp(6) without time zone NOT NULL)")
    src.execute(f"CREATE INDEX ON {t} (updated_at)")
    src.execute(f"INSERT INTO {t} SELECT g, '2026-01-01'::timestamp + g * interval '1 ms' FROM generate_series(1, 9) g")
    src.execute(f"ANALYZE {t}")
    PgSync(pg_cfg(full_copy_max_rows=1), FAST).run()
    assert state(dst, t)["mode"] == "incremental"
    assert rows(dst, f"SELECT count(*) FROM {t}") == [(9,)]


def test_large_local_copy_is_not_rebuilt_without_asking(src, dst, pg_cfg, orders, pg_target_dsn):
    from prd_sync.pg import forget
    sync = PgSync(pg_cfg(), FAST.__class__(**{**FAST.__dict__, "rebuild_max_rows": 5}))
    sync.run()
    dst.execute(f"ANALYZE {orders}")
    src.execute(f"ALTER TABLE {orders} ADD COLUMN note text")
    sync.run()
    st = state(dst, orders)
    assert st["status"] == "blocked" and "sync-rebuild" in st["detail"]
    assert rows(dst, f"SELECT count(*) FROM {orders}") == [(20,)]   # old copy kept
    forget(dst, orders)
    sync.run()
    assert state(dst, orders)["status"] == "ok", state(dst, orders)
    assert rows(dst, f"SELECT count(*) FROM information_schema.columns WHERE table_schema || '.' || table_name"
                     f" = '{orders}' AND column_name = 'note'") == [(1,)]


def test_bulky_small_table_is_not_copied_whole(src, dst, pg_cfg, pg_schema):
    t = f"{pg_schema}.blobs"
    src.execute(f"CREATE TABLE {t} (id int, body text)")
    src.execute(f"ALTER TABLE {t} ALTER body SET STORAGE EXTERNAL")  # no compression: the size is real
    src.execute(f"INSERT INTO {t} SELECT g, repeat(md5(g::text), 200) FROM generate_series(1, 50) g")
    src.execute(f"ANALYZE {t}")
    PgSync(pg_cfg(full_copy_max_bytes=100_000), FAST).run()
    assert state(dst, t)["status"] == "skipped", (state(dst, t), rows(src, f"SELECT pg_total_relation_size('{t}')"))


def test_busy_source_skips_the_run(dst, pg_cfg, orders):
    sync = PgSync(pg_cfg(), FAST)
    sync._busy = lambda _src: "5 active queries"
    assert sync.run() == "skipped: source busy (5 active queries)"
    assert state(dst, orders) is None


def test_a_quiet_table_does_not_reread_its_last_group(src, dst, pg_cfg, orders):
    sync = PgSync(pg_cfg(), FAST)
    sync.run()
    src.execute(f"UPDATE {orders} SET updated_at = '2026-03-01'")
    sync.run()
    sync.run()   # nothing changed since: neither the group nor anything else is read again
    assert state(dst, orders)["detail"] == "0 rows this run"


def test_a_future_dated_row_does_not_freeze_the_position(src, dst, pg_cfg, orders):
    sync = PgSync(pg_cfg(), FAST)
    src.execute(f"INSERT INTO {orders} VALUES (90, 'future', 1, 'infinity')")
    sync.run()
    src.execute(f"UPDATE {orders} SET name = 'seen', updated_at = '2026-05-01' WHERE id = 1")
    sync.run()
    assert rows(dst, f"SELECT name FROM {orders} WHERE id = 1") == [("seen",)]
    cur = dst.execute("SELECT cursor_value FROM _prd_sync.tables WHERE name = %s", (orders,)).fetchone()[0]
    assert cur.startswith("2026-05-01")


def test_load_start_and_next_run_are_recorded_for_readers(src, dst, pg_cfg, orders):
    from datetime import timedelta
    sync = PgSync(pg_cfg(), FAST)
    sync.mark(started=True, status="running", interval=timedelta(hours=4))
    sync.run()
    sync.mark(started=False, status="ok")
    started, nxt = dst.execute("SELECT started_at, next_at FROM _prd_sync.runs WHERE engine = 'pg'").fetchone()
    assert nxt - started == timedelta(hours=4)
    loaded = dst.execute("SELECT load_started_at FROM _prd_sync.tables WHERE name = %s", (orders,)).fetchone()[0]
    assert loaded is not None
    src.execute(f"UPDATE {orders} SET updated_at = now() WHERE id = 1")
    sync.run()   # incremental: the load start stays
    assert dst.execute("SELECT load_started_at FROM _prd_sync.tables WHERE name = %s", (orders,)).fetchone()[0] == loaded


def test_mcp_reader_can_read_copies_and_state_but_not_write(src, dst, pg_cfg, orders, pg_target_dsn):
    from prd_sync.pg import ensure_reader, ensure_state
    PgSync(pg_cfg(), FAST).run()
    ensure_state(dst)
    ensure_reader(dst, "dummy-reader-pw")
    host = pg_target_dsn.split("@", 1)[1]
    with psycopg.connect(f"postgresql://mcp_reader:dummy-reader-pw@{host}", autocommit=True) as r:
        assert r.execute(f"SELECT count(*) FROM {orders}").fetchone()[0] == 20
        assert r.execute("SELECT count(*) FROM _prd_sync.tables").fetchone()[0] >= 1
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            r.execute(f"DELETE FROM {orders}")
    # a schema created later is readable too (default privileges)
    dst.execute("CREATE SCHEMA later_schema")
    dst.execute("CREATE TABLE later_schema.t (id int)")
    try:
        with psycopg.connect(f"postgresql://mcp_reader:dummy-reader-pw@{host}", autocommit=True) as r:
            assert r.execute("SELECT count(*) FROM later_schema.t").fetchone()[0] == 0
    finally:
        dst.execute("DROP SCHEMA later_schema CASCADE")
