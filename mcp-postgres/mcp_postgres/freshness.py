"""prd-sync local copies (mcpcluster_common.syncstate): read the bookkeeping for the tables a statement touches.
Internal catalog queries on the caller's own connection; caller SQL can never reach the `_prd_sync` schema."""

import json
from datetime import UTC, datetime
from typing import Any

import asyncpg
from fastmcp.exceptions import ToolError

from mcpcluster_common.syncstate import (
    MISS, STATE, WRITE_REFUSED, NotReady, ProbeCache, RunState, TableState, assess, summary,
)

_copies = ProbeCache()


async def _is_copy(pool: Any, conn: asyncpg.Connection) -> bool:
    hit = _copies.get(pool)
    if hit is MISS:
        # pg_catalog is readable by every role, so this cannot fail on privileges (the state read below can)
        hit = bool(await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = $1 AND c.relname = 'tables')", STATE))
        _copies.put(pool, hit or None)
    return bool(hit)


async def _run(conn: asyncpg.Connection) -> RunState | None:
    # as JSON: columns added by later prd-sync versions (next_at, load_started_at) are simply absent on an older copy
    r = await conn.fetchrow(f"SELECT to_jsonb(r)::text AS j FROM {STATE}.runs r WHERE engine = 'pg'")
    if r is None:
        return None
    j = json.loads(r["j"])
    return RunState(_ts(j.get("started_at")), _ts(j.get("finished_at")), _ts(j.get("next_at")))


def _ts(v: str | None) -> datetime | None:
    return None if v is None else datetime.fromisoformat(v)


async def _states(conn: asyncpg.Connection, tables: tuple[tuple[str | None, str], ...]) -> tuple[list[TableState], RunState | None]:
    try:
        rows = await conn.fetch(
            f"SELECT to_jsonb(s)::text AS j FROM {STATE}.tables s WHERE name = ANY("
            " SELECT coalesce(u.s, current_schema()) || '.' || u.t FROM unnest($1::text[], $2::text[]) AS u(s, t))",
            [s for s, _ in tables], [t for _, t in tables])
        run = await _run(conn)
    except (asyncpg.PostgresError, ValueError) as e:
        raise ToolError("rejected: the sync state of this local copy cannot be read; ask an operator to check"
                        " prd-sync") from e
    return [TableState(
        name=j["name"], mode=j.get("mode") or "", status=j.get("status") or "",
        last_ok_at=_ts(j.get("last_ok_at")), last_run_at=_ts(j.get("last_run_at")),
        rows_synced=int(j.get("rows_synced") or 0), source_estimate=j.get("source_estimate"),
        load_started_at=_ts(j.get("load_started_at"))) for j in (json.loads(r["j"]) for r in rows)], run


async def describe(pool: Any, conn: asyncpg.Connection, tables: tuple[tuple[str | None, str], ...]) -> dict[str, str] | None:
    """{schema.table: one-line copy state} for listing; None for a database that is not a copy."""
    if not await _is_copy(pool, conn):
        return None
    states, run = await _states(conn, tables) if tables else ([], None)
    now = datetime.now(UTC)
    return {t.name: summary(t, run, now) for t in states}


async def check(pool: Any, conn: asyncpg.Connection, tables: tuple[tuple[str | None, str], ...], *,
                write: bool = False) -> dict[str, Any] | None:
    """None for a database that is not a copy. Raises ToolError for writes to a copy, for tables whose copy is
    not complete, and when the copy's bookkeeping cannot be read (fail-closed)."""
    if not await _is_copy(pool, conn):
        return None
    if write:
        raise ToolError(f"rejected: {WRITE_REFUSED}")
    if not tables:
        return None
    states, run = await _states(conn, tables)
    try:
        return assess(states, run, datetime.now(UTC))
    except NotReady as e:
        raise ToolError(f"not ready: {e}") from None
