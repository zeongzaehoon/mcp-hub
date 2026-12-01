"""Local copies of production made by prd-sync (docs/PRD_SYNC.md): is a table safe to answer from?

prd-sync keeps its bookkeeping next to the copies (`_prd_sync` schema in PostgreSQL, `<prefix>_prd_sync` database
in ClickHouse). A table whose first (or rebuilt) copy has not completed is refused with its progress and when to
ask again; a complete one is answered with the time it was last brought up to date. Each server only reads the
state rows; the decision is here so both engines answer the same way.

Fail-closed: when the bookkeeping exists but cannot be read, the caller refuses instead of serving a copy that
may be half loaded (`StateUnreadable`). A database without the bookkeeping is not a copy and is left alone.
"""

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

STATE = "_prd_sync"
# a loading table touched this recently by a run that has not finished is being copied right now
ACTIVE_WITHIN = timedelta(minutes=10)
WRITE_REFUSED = "this database is a read-only local copy of production (prd-sync); writes are not allowed"


class NotReady(Exception):
    """One or more referenced tables are not (completely) copied; the message is safe to show the caller."""


class StateUnreadable(Exception):
    pass


@dataclass(frozen=True)
class TableState:
    name: str
    mode: str
    status: str
    last_ok_at: datetime | None
    last_run_at: datetime | None
    rows_synced: int
    source_estimate: int | None
    load_started_at: datetime | None


@dataclass(frozen=True)
class RunState:
    started_at: datetime | None
    finished_at: datetime | None
    next_at: datetime | None


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.isoformat(timespec="minutes")


def _progress(t: TableState, counts: bool) -> str:
    """counts=False where a table is shared between tenants (ClickHouse column mode): its row counts are
    everyone's, only the share is shown."""
    if t.source_estimate:
        pct = min(99, t.rows_synced * 100 // t.source_estimate)
        return f"{pct}%: {t.rows_synced:,} of ~{t.source_estimate:,} rows" if counts else f"{pct}%"
    return f"{t.rows_synced:,} rows so far" if counts else "progress unknown"


def _eta(t: TableState, run: RunState | None, now: datetime) -> datetime | None:
    """Only from the current run's own pace: a load spread over several runs has idle hours in between."""
    if run is None or run.finished_at is not None or run.started_at is None:
        return None
    if t.last_run_at is None or now - t.last_run_at > ACTIVE_WITHIN:
        return None
    if not t.source_estimate or t.load_started_at is None or t.load_started_at < run.started_at:
        return None
    elapsed = (now - t.load_started_at).total_seconds()
    if t.rows_synced <= 0 or elapsed <= 0:
        return None
    remaining = max(0, t.source_estimate - t.rows_synced)
    return now + timedelta(seconds=remaining * elapsed / t.rows_synced)


def _not_ready(t: TableState, run: RunState | None, now: datetime, counts: bool) -> str:
    if t.mode == "skipped":
        return f"table {t.name} is not copied from production (left out by the sync load guards)"
    if t.status == "blocked":
        return (f"the local copy of {t.name} is waiting for an operator to rebuild it ({_progress(t, counts)}); "
                "ask again after the rebuild has finished")
    head = f"table {t.name} is still being copied from production ({_progress(t, counts)})"
    eta = _eta(t, run, now)
    if eta is not None:
        return f"{head}. Expected complete around {_iso(eta)}; ask again after that."
    nxt = run.next_at if run is not None else None
    if run is not None and run.finished_at is None and run.started_at is not None:
        return f"{head}. The copy is in progress but its end cannot be estimated yet; ask again later."
    if nxt is not None:
        return f"{head}. Copying continues in the next sync run at {_iso(max(nxt, now))}; ask again after that run."
    return f"{head}; ask again later."


def assess(states: list[TableState], run: RunState | None, now: datetime, *, counts: bool = True) -> dict[str, Any] | None:
    """Raises NotReady for any table without a completed copy. Otherwise the note to attach to the result
    (None when no referenced table is a synced copy)."""
    if not states:
        return None
    pending = [t for t in states if t.last_ok_at is None]
    if pending:
        raise NotReady(" ".join(_not_ready(t, run, now, counts) for t in sorted(pending, key=lambda s: s.name)))
    note: dict[str, Any] = {
        "source": "local copy of production, refreshed periodically",
        "as_of": {t.name: _iso(t.last_ok_at) for t in sorted(states, key=lambda s: s.name)},
    }
    if run is not None and run.next_at is not None:
        note["next_refresh"] = _iso(max(run.next_at, now))
    frozen = sorted(t.name for t in states if t.status == "blocked")
    if frozen:
        note["warning"] = f"not refreshed until an operator rebuilds them: {', '.join(frozen)}"
    return note


def summary(t: TableState, run: RunState | None, now: datetime, *, counts: bool = True) -> str:
    """One line per table for list_tables / describe_table (never refuses)."""
    if t.last_ok_at is not None:
        line = f"complete, as of {_iso(t.last_ok_at)}"
        return line + " (not refreshed until an operator rebuilds it)" if t.status == "blocked" else line
    if t.mode == "skipped":
        return "not copied from production"
    if t.status == "blocked":
        return f"waiting for an operator rebuild ({_progress(t, counts)})"
    eta = _eta(t, run, now)
    return f"loading ({_progress(t, counts)})" + (f", expected complete around {_iso(eta)}" if eta else "")


MISS = object()


class ProbeCache:
    """Per connection (pool / client): what the probe found, e.g. whether it points at a prd-sync copy. A copy
    stays a copy; a plain database (value None) is looked at again after `negative_ttl` (prd-sync writes its
    bookkeeping before it creates any copied table)."""

    def __init__(self, negative_ttl: float = 60.0, max_entries: int = 256) -> None:
        self._ttl = negative_ttl
        self._max = max_entries
        self._seen: dict[int, tuple[object, Any, float]] = {}

    def get(self, conn: object) -> Any:
        """The stored value, or MISS."""
        hit = self._seen.get(id(conn))
        if hit is None or hit[0] is not conn:
            return MISS
        if hit[1] is None and time.monotonic() - hit[2] > self._ttl:
            return MISS
        return hit[1]

    def put(self, conn: object, value: Any) -> None:
        if len(self._seen) >= self._max:
            self._seen.clear()
        self._seen[id(conn)] = (conn, value, time.monotonic())
