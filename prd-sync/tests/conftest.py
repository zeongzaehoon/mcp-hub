"""Host-side tests against the compose sample datasources (`make up`): pg-sample plays production, a separate
database in it plays the local copy; the sample ClickHouse plays both sides with a database-name prefix.
The real local copies (pg-replica / ch-replica) are never touched."""

import os
import uuid

import clickhouse_connect
import psycopg
import pytest

from prd_sync.config import ChConfig, Limits, PgConfig

PG = os.environ.get("TEST_PG_URL", "postgresql://mcp:mcp-dev-password@localhost:55432")
CH = os.environ.get("TEST_CH_URL", "http://default:ch-dev-password@localhost:58123")
TARGET_DB = "prd_sync_test"

FAST = Limits(batch_rows=3, statement_timeout_s=5, full_copy_timeout_s=10, max_timeouts=3, pause_ratio=0,
              pg_busy_active_max=0, ch_busy_queries_max=0)


@pytest.fixture(scope="session")
def pg_target_dsn():
    with psycopg.connect(f"{PG}/sample", autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {TARGET_DB} WITH (FORCE)")
        c.execute(f"CREATE DATABASE {TARGET_DB}")
    yield f"{PG}/{TARGET_DB}"
    with psycopg.connect(f"{PG}/sample", autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {TARGET_DB} WITH (FORCE)")


@pytest.fixture
def pg_schema():
    name = f"prdsync_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(f"{PG}/sample", autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {name}")
    yield name
    with psycopg.connect(f"{PG}/sample", autocommit=True) as c:
        c.execute(f"DROP SCHEMA {name} CASCADE")


@pytest.fixture
def src():
    with psycopg.connect(f"{PG}/sample", autocommit=True) as c:
        yield c


@pytest.fixture
def dst(pg_target_dsn):
    with psycopg.connect(pg_target_dsn, autocommit=True) as c:
        yield c


@pytest.fixture
def pg_cfg(pg_schema, pg_target_dsn):
    def make(**kw):
        base = {"source_dsn": f"{PG}/sample", "target_dsn": pg_target_dsn, "schemas": [pg_schema], "tables": [],
                    "exclude_columns": set(), "cursor_columns": ["updated_at"], "full_copy_max_rows": 100,
                    "lookback_minutes": 10, "reconcile_days": 7}
        base.update(kw)
        return PgConfig(**base)
    return make


@pytest.fixture
def ch():
    c = clickhouse_connect.get_client(dsn=CH)
    yield c
    c.close()


@pytest.fixture
def ch_names(ch):
    tag = uuid.uuid4().hex[:8]
    src_db, prefix = f"prdsync_src_{tag}", f"prdsync_dst_{tag}_"
    ch.command(f"CREATE DATABASE {src_db}")
    yield src_db, prefix
    for (db,) in ch.query(f"SELECT name FROM system.databases WHERE name LIKE 'prdsync_%{tag}%'").result_rows:
        ch.command(f"DROP DATABASE `{db}` SYNC")


@pytest.fixture
def ch_cfg(ch_names):
    src_db, prefix = ch_names

    def make(**kw):
        base = {"source_dsn": CH, "target_dsn": CH, "databases": [src_db], "tables": [], "exclude_columns": set(),
                    "cursor_columns": ["ts", "d"], "full_copy_max_rows": 100, "lag_minutes": 0, "target_prefix": prefix}
        base.update(kw)
        return ChConfig(**base)
    return make
