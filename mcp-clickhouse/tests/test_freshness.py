"""prd-sync bookkeeping read by mcp-clickhouse, against the sample ClickHouse (`make up`); skipped when it is down.
Prefixed throwaway databases play the local copy; the state tables mirror prd-sync/prd_sync/ch.py ensure_state()."""

import os
import uuid

import clickhouse_connect
import pytest
from fastmcp.exceptions import ToolError

from mcp_clickhouse import freshness

CH = dict(host="localhost", port=int(os.environ.get("TEST_CH_PORT", "58123")), username="default",
          password=os.environ.get("TEST_CH_PASSWORD", "ch-dev-password"))
SETTINGS = {"readonly": 1}


@pytest.fixture
async def copy():
    """(client, local database) with `<prefix>shop` holding three tables and `<prefix>_prd_sync` the state."""
    try:
        admin = await clickhouse_connect.get_async_client(**CH)
    except Exception:  # noqa: BLE001
        pytest.skip("sample clickhouse not running (make up)")
    p = f"ft{uuid.uuid4().hex[:6]}_"
    db, sdb = f"{p}shop", f"{p}_prd_sync"
    for d in (db, sdb):
        await admin.command(f"CREATE DATABASE {d}")
    for t in ("done", "loading", "local_only"):
        await admin.command(f"CREATE TABLE {db}.{t} (id UInt32) ENGINE = MergeTree ORDER BY id")
    await admin.command(f"""CREATE TABLE {sdb}.tables (name String, mode String, signature String, wm Nullable(Int64),
        pending_hi Nullable(Int64), rows_synced UInt64, last_rows UInt64, status String, detail String,
        last_run_at DateTime64(6, 'UTC'), last_ok_at Nullable(DateTime64(6, 'UTC')), source_estimate Nullable(UInt64),
        updated DateTime64(6, 'UTC'), load_started_at Nullable(DateTime64(6, 'UTC')))
        ENGINE = ReplacingMergeTree(updated) ORDER BY name""")
    await admin.command(f"""CREATE TABLE {sdb}.runs (engine String, started_at DateTime64(6, 'UTC'),
        finished_at Nullable(DateTime64(6, 'UTC')), status String, detail String, updated DateTime64(6, 'UTC'),
        next_at Nullable(DateTime64(6, 'UTC'))) ENGINE = ReplacingMergeTree(updated) ORDER BY engine""")
    await admin.command(f"""INSERT INTO {sdb}.tables (name, mode, status, detail, rows_synced, last_run_at, last_ok_at,
        source_estimate, load_started_at, updated) VALUES
        ('shop.done', 'incremental', 'ok', 'secret detail', 10, now64(6), now64(6) - 3600, 10, now64(6) - 86400, now64(6)),
        ('shop.loading', 'incremental', 'running', 'secret detail', 300, now64(6), NULL, 1200, now64(6) - 600, now64(6))""")
    await admin.command(f"INSERT INTO {sdb}.runs VALUES ('ch', now64(6) - 1200, NULL, 'running', '', now64(6), now64(6) + 13200)")
    client = await clickhouse_connect.get_async_client(**CH)
    try:
        yield client, db
    finally:
        await client.close()
        for d in (db, sdb):
            await admin.command(f"DROP DATABASE IF EXISTS {d} SYNC")
        await admin.close()


async def test_a_plain_database_is_left_alone(copy):
    client, _ = copy
    assert await freshness.check(client, "default", ("anything",), SETTINGS) is None
    assert await freshness.describe(client, "default", ("anything",), SETTINGS) is None


async def test_complete_tables_carry_their_age_under_the_local_name(copy):
    client, db = copy
    note = await freshness.check(client, db, ("done", "local_only"), SETTINGS)
    assert list(note["as_of"]) == [f"{db}.done"] and note["next_refresh"]
    assert await freshness.check(client, db, ("local_only",), SETTINGS) is None


async def test_loading_table_is_refused_with_progress_and_eta(copy):
    client, db = copy
    with pytest.raises(ToolError) as e:
        await freshness.check(client, db, ("done", "loading"), SETTINGS)
    msg = str(e.value)
    assert msg.startswith(f"not ready: table {db}.loading is still being copied") and "25%" in msg
    assert "Expected complete around" in msg and "secret detail" not in msg


async def test_listing_reports_each_requested_table(copy):
    client, db = copy
    out = await freshness.describe(client, db, ("done", "loading", "local_only"), SETTINGS)
    assert out[f"{db}.done"].startswith("complete, as of") and out[f"{db}.loading"].startswith("loading (25%")
    assert f"{db}.local_only" not in out


async def test_unreadable_bookkeeping_refuses_instead_of_serving(copy, monkeypatch):
    client, db = copy
    real = client.query

    async def broken(q, *a, **kw):
        if "_prd_sync" in q and "system.tables" not in q:
            return await real("SELECT * FROM no_such_db_for_test.t", *a, **kw)
        return await real(q, *a, **kw)
    monkeypatch.setattr(client, "query", broken)
    with pytest.raises(ToolError, match="sync state of this local copy cannot be read"):
        await freshness.check(client, db, ("done",), SETTINGS)


async def test_shared_tables_reveal_no_row_counts(copy):
    client, db = copy
    with pytest.raises(ToolError) as e:
        await freshness.check(client, db, ("loading",), SETTINGS, counts=False)
    assert "(25%)" in str(e.value) and "1,200" not in str(e.value)
    out = await freshness.describe(client, db, ("loading",), SETTINGS, counts=False)
    assert out[f"{db}.loading"] == "loading (25%)" or out[f"{db}.loading"].startswith("loading (25%),")
