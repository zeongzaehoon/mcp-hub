"""prd-sync bookkeeping read by mcp-postgres, against the sample Postgres (`make up`); skipped when it is down.
A throwaway database plays the local copy; the state tables mirror prd-sync/prd_sync/pg.py ensure_state()."""

import os
import uuid

import asyncpg
import pytest
from fastmcp.exceptions import ToolError

from mcp_postgres import freshness

PG = os.environ.get("TEST_PG_URL", "postgresql://mcp:mcp-dev-password@localhost:55432")
STATE_DDL = """
CREATE SCHEMA _prd_sync;
CREATE TABLE _prd_sync.tables (name text PRIMARY KEY, mode text, signature text, cursor_value text,
    rows_synced bigint NOT NULL DEFAULT 0, last_rows bigint, status text, detail text, last_run_at timestamptz,
    last_ok_at timestamptz, last_reconcile_at timestamptz, source_estimate bigint, load_started_at timestamptz);
CREATE TABLE _prd_sync.runs (engine text PRIMARY KEY, started_at timestamptz, finished_at timestamptz, status text,
    detail text, next_at timestamptz);
CREATE TABLE public.done (id int);
CREATE TABLE public.loading (id int);
CREATE TABLE public.local_only (id int);
INSERT INTO _prd_sync.runs VALUES ('pg', now() - interval '20 min', NULL, 'running', '', now() + interval '220 min');
INSERT INTO _prd_sync.tables (name, mode, status, detail, rows_synced, last_run_at, last_ok_at, source_estimate,
                              load_started_at) VALUES
  ('public.done', 'incremental', 'ok', 'secret detail', 10, now(), now() - interval '1 h', 10, now() - interval '2 d'),
  ('public.loading', 'incremental', 'running', 'secret detail', 300, now(), NULL, 1200, now() - interval '10 min');
"""


async def _admin():
    try:
        return await asyncpg.connect(f"{PG}/sample", timeout=2)
    except (OSError, asyncpg.PostgresError):
        pytest.skip("pg-sample not running (make up)")


@pytest.fixture
async def copy_db():
    name = f"fresh_{uuid.uuid4().hex[:8]}"
    admin = await _admin()
    await admin.execute(f"CREATE DATABASE {name}")
    try:
        conn = await asyncpg.connect(f"{PG}/{name}")
        await conn.execute(STATE_DDL)
        await conn.close()
        yield name
    finally:
        await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        await admin.close()


async def _check(db, tables, **kw):
    pool = await asyncpg.create_pool(f"{PG}/{db}", min_size=1, max_size=1)
    try:
        async with pool.acquire() as conn:
            return await freshness.check(pool, conn, tables, **kw)
    finally:
        await pool.close()


async def test_a_plain_database_is_left_alone():
    admin = await _admin()
    await admin.close()
    pool = await asyncpg.create_pool(f"{PG}/sample", min_size=1, max_size=1)
    try:
        async with pool.acquire() as conn:
            assert await freshness.check(pool, conn, ((None, "anything"),), write=True) is None
            assert await freshness.describe(pool, conn, ((None, "anything"),)) is None
    finally:
        await pool.close()


async def test_complete_tables_carry_their_age_and_untracked_ones_nothing(copy_db):
    note = await _check(copy_db, ((None, "done"), ("public", "local_only")))
    assert list(note["as_of"]) == ["public.done"] and note["next_refresh"]
    assert await _check(copy_db, ((None, "local_only"),)) is None


async def test_loading_table_is_refused_with_progress_and_eta(copy_db):
    with pytest.raises(ToolError) as e:
        await _check(copy_db, ((None, "done"), (None, "loading")))
    msg = str(e.value)
    assert msg.startswith("not ready: table public.loading is still being copied") and "25%" in msg
    assert "Expected complete around" in msg and "secret detail" not in msg


async def test_writes_to_a_copy_are_refused(copy_db):
    with pytest.raises(ToolError, match="read-only local copy of production"):
        await _check(copy_db, (("public", "local_only"),), write=True)


async def test_listing_reports_each_requested_table(copy_db):
    pool = await asyncpg.create_pool(f"{PG}/{copy_db}", min_size=1, max_size=1)
    try:
        async with pool.acquire() as conn:
            out = await freshness.describe(pool, conn, (("public", "done"), ("public", "loading"), ("public", "local_only")))
    finally:
        await pool.close()
    assert out["public.done"].startswith("complete, as of") and out["public.loading"].startswith("loading (25%")
    assert "public.local_only" not in out


async def test_unreadable_bookkeeping_refuses_instead_of_serving(copy_db):
    # a role that may connect but has no USAGE on _prd_sync
    role = f"r_{uuid.uuid4().hex[:8]}"
    host = PG.rsplit("@", 1)[1]
    admin = await _admin()
    await admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'dummy-test-pw'")
    await admin.execute(f"GRANT CONNECT ON DATABASE {copy_db} TO {role}")
    try:
        pool = await asyncpg.create_pool(f"postgresql://{role}:dummy-test-pw@{host}/{copy_db}", min_size=1, max_size=1)
        try:
            async with pool.acquire() as conn:
                with pytest.raises(ToolError, match="sync state of this local copy cannot be read"):
                    await freshness.check(pool, conn, ((None, "done"),))
        finally:
            await pool.close()
    finally:
        await admin.execute(f"REVOKE CONNECT ON DATABASE {copy_db} FROM {role}")
        await admin.execute(f"DROP ROLE {role}")
        await admin.close()
