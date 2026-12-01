"""prd-sync local copies (mcpcluster_common.syncstate): read the bookkeeping for the tables a query touches.

prd-sync writes copies of source database `db` to `<prefix>db` and its bookkeeping to `<prefix>_prd_sync`, keyed by
the source name `db.table`. Internal queries on the caller's own client; caller SQL can never reach that database."""

from datetime import UTC, datetime
from typing import Any

from clickhouse_connect.driver.binding import quote_identifier as qi
from clickhouse_connect.driver.exceptions import ClickHouseError
from fastmcp.exceptions import ToolError

from mcpcluster_common.syncstate import MISS, STATE, NotReady, ProbeCache, RunState, TableState, assess, summary

_copies = ProbeCache()
_UNREADABLE = "rejected: the sync state of this local copy cannot be read; ask an operator to check prd-sync"


def _ts(v: int | None) -> datetime | None:
    return None if v is None else datetime.fromtimestamp(v / 1_000_000, UTC)


async def _state_db(client: Any, db: str, settings: dict[str, Any]) -> tuple[str, str] | None:
    """(bookkeeping database, source database name) when `db` is a prd-sync copy, else None. With several
    prefixes on one server the longest one that fits wins."""
    hit = _copies.get(client)
    if hit is MISS:
        try:
            res = await client.query("SELECT database FROM system.tables WHERE name = 'tables' AND endsWith(database, {s:String})",
                                     parameters={"s": STATE}, settings=settings)
        except ClickHouseError as e:
            raise ToolError(_UNREADABLE) from e
        hit = sorted((r[0] for r in res.result_rows), key=len, reverse=True)
        _copies.put(client, hit or None)
    for sdb in hit or ():
        prefix = sdb[: -len(STATE)]
        if db.startswith(prefix) and db != sdb:
            return sdb, db[len(prefix):]
    return None


async def _states(client: Any, sdb: str, src_db: str, db: str, tables: tuple[str, ...],
                  settings: dict[str, Any]) -> tuple[list[TableState], RunState | None]:
    keys = {f"{src_db}.{t}": f"{db}.{t}" for t in tables}
    try:
        res = await client.query(
            "SELECT name, mode, status, toUnixTimestamp64Micro(last_ok_at), toUnixTimestamp64Micro(last_run_at),"
            " rows_synced, source_estimate, toUnixTimestamp64Micro(load_started_at)"
            f" FROM {qi(sdb)}.tables FINAL WHERE name IN {{k:Array(String)}}", parameters={"k": list(keys)}, settings=settings)
        run = await client.query(
            "SELECT toUnixTimestamp64Micro(started_at), toUnixTimestamp64Micro(finished_at), toUnixTimestamp64Micro(next_at)"
            f" FROM {qi(sdb)}.runs FINAL WHERE engine = 'ch'", settings=settings)
    except ClickHouseError as e:
        raise ToolError(_UNREADABLE) from e
    states = [TableState(name=keys[n], mode=m, status=s, last_ok_at=_ts(ok), last_run_at=_ts(ran), rows_synced=int(rs),
                         source_estimate=est, load_started_at=_ts(ls))
              for n, m, s, ok, ran, rs, est, ls in res.result_rows]
    r = run.result_rows
    return states, (RunState(_ts(r[0][0]), _ts(r[0][1]), _ts(r[0][2])) if r else None)


async def describe(client: Any, db: str, tables: tuple[str, ...], settings: dict[str, Any], *,
                   counts: bool = True) -> dict[str, str] | None:
    """{db.table: one-line copy state} for listing; None for a database that is not a copy."""
    found = await _state_db(client, db, settings)
    if found is None:
        return None
    states, run = await _states(client, *found, db, tables, settings) if tables else ([], None)
    now = datetime.now(UTC)
    return {t.name: summary(t, run, now, counts=counts) for t in states}


async def check(client: Any, db: str, tables: tuple[str, ...], settings: dict[str, Any], *,
                counts: bool = True) -> dict[str, Any] | None:
    """None for a database that is not a copy. Raises ToolError for tables whose copy is not complete and when
    the copy's bookkeeping cannot be read (fail-closed). counts=False for tables shared between tenants."""
    found = await _state_db(client, db, settings)
    if found is None or not tables:
        return None
    states, run = await _states(client, *found, db, tables, settings)
    try:
        return assess(states, run, datetime.now(UTC), counts=counts)
    except NotReady as e:
        raise ToolError(f"not ready: {e}") from None
