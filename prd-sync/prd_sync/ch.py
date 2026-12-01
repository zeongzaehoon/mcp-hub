"""ClickHouse source -> local ClickHouse, query-based.

Per MergeTree-family table, decided from system.tables on every run:
  incremental  a Date/DateTime cursor column (CH_CURSOR_COLUMNS) that leads the sorting key, so a time range reads
               only its own granules. Copied in time windows up to now - CH_LAG_MINUTES; the window size adapts to
               a cheap count() and is capped. Rows inserted later with an older timestamp than the lag are not
               picked up.
  full         small tables (total_rows <= CH_FULL_COPY_MAX_ROWS and total_bytes <= CH_FULL_COPY_MAX_BYTES): one
               bounded copy into a shadow table, swapped in with EXCHANGE TABLES (updates and deletes included).
  skipped      everything else (other engines, large tables without a usable cursor).
Every source query carries max_threads=1, max_execution_time, a low priority and log_comment=ftg-prd-sync.
Local tables reuse the source engine definition without replication, TTL and storage settings.
"""

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urlsplit

import clickhouse_connect
from clickhouse_connect.driver.binding import quote_identifier as qi
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError, ProgrammingError

from .config import ChConfig, Limits, redact
from .throttle import Retry, RunAborted, TableAborted, Throttle

log = logging.getLogger("prd_sync")

APP_NAME = "ftg-prd-sync"
STATE_DB = "_prd_sync"
_SYSTEM_DBS = ("system", "INFORMATION_SCHEMA", "information_schema", STATE_DB)
_TIME_TYPES = re.compile(r"^(Date|Date32|DateTime(\(.*\))?|DateTime64\(.*\))$")
_DAY = 86_400_000_000  # micros
_HOUR = 3_600_000_000
_PLAIN_ENGINES = ("MergeTree", "ReplicatedMergeTree", "SharedMergeTree")


class TableSkipped(Exception):
    """Reading this table would be expensive for the source: leave it alone (the local copy is kept)."""


def _is_timeout(e: Exception) -> bool:
    msg = str(e)
    return isinstance(e, OperationalError) or "TIMEOUT_EXCEEDED" in msg or "Code: 159" in msg


def connect(dsn: str, *, timeout_s: int, tunnel: str = ""):
    u = urlsplit(dsn)
    host, port = u.hostname, u.port or (8443 if u.scheme == "https" else 8123)
    if tunnel:
        # connect to the tunnel; TLS still verifies (and sends SNI for) the DSN host
        host, _, p = tunnel.rpartition(":")
        port = int(p)
    return clickhouse_connect.get_client(
        host=host, port=port, server_host_name=u.hostname if tunnel else None,
        username=unquote(u.username or "default"), password=unquote(u.password or ""),
        secure=u.scheme == "https", verify=True, connect_timeout=10, send_receive_timeout=timeout_s + 10,
        client_name=APP_NAME, autogenerate_session_id=False)


@dataclass
class ChTable:
    database: str
    name: str
    engine: str
    engine_full: str
    sorting_key: str
    partition_key: str
    total_rows: int | None
    total_bytes: int | None
    columns: list[tuple[str, str]] = field(default_factory=list)
    cursor: str | None = None
    cursor_is_date: bool = False
    mode: str = "skipped"
    reason: str = ""

    @property
    def key(self) -> str:
        return f"{self.database}.{self.name}"

    @property
    def ident(self) -> str:
        return f"{qi(self.database)}.{qi(self.name)}"

    def local_engine(self) -> str:
        """The source engine clause minus what only makes sense there: replication paths, TTL moves/deletes and
        storage settings (policies, disks)."""
        e = re.sub(r"^(?:Replicated|Shared)(\w*MergeTree)\((?:'[^']*',\s*'[^']*'(?:,\s*)?)?", r"\1(", self.engine_full)
        return re.split(r"\s+(?:TTL|SETTINGS)\s", e, maxsplit=1)[0]

    def signature(self) -> str:
        raw = json.dumps([self.mode, self.columns, self.local_engine(), self.cursor])
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


class ChSync:
    def __init__(self, cfg: ChConfig, limits: Limits) -> None:
        self.cfg = cfg
        self.limits = limits
        # local names: <prefix><source database>; the prefix keeps a test run away from a real local copy
        self.state_db = qi(cfg.target_prefix + STATE_DB)

    def _dst(self, t: ChTable, suffix: str = "") -> str:
        return f"{qi(self.cfg.target_prefix + t.database)}.{qi(t.name + suffix)}"

    def _settings(self, timeout_s: int | None = None) -> dict:
        # timeout_overflow_mode=throw: a profile default of `break` would end a window early without an error
        return {"max_threads": 1, "max_execution_time": timeout_s or self.limits.statement_timeout_s,
                "timeout_overflow_mode": "throw", "priority": 10, "log_comment": APP_NAME}

    # ── schedule bookkeeping (in the target, so a wiped target also restarts the schedule) ────────────
    def last_started(self):
        dst = connect(self.cfg.target_dsn, timeout_s=30)
        try:
            self.ensure_state(dst)
            r = dst.query(f"SELECT {_micros('started_at')} FROM {self.state_db}.runs FINAL WHERE engine = 'ch'"
                          ).result_rows
            return _from_micros(r[0][0]) if r else None
        finally:
            dst.close()

    def mark(self, *, started: bool, status: str, detail: str = "", interval: timedelta | None = None) -> None:
        """interval (at the start of a run): stored as next_at = start + interval."""
        dst = connect(self.cfg.target_dsn, timeout_s=30)
        try:
            self.ensure_state(dst)
            prev = dst.query(f"SELECT {_micros('started_at')}, {_micros('next_at')} FROM {self.state_db}.runs FINAL"
                             " WHERE engine = 'ch'").result_rows
            if started or not prev:
                started_at = _now()
                next_at = started_at + interval if interval else None
            else:
                started_at, next_at = _from_micros(prev[0][0]), _from_micros(prev[0][1])
            dst.insert(self.cfg.target_prefix + STATE_DB + ".runs",
                       [["ch", started_at, None if started else _now(), status, detail, next_at, _now()]],
                       column_names=["engine", "started_at", "finished_at", "status", "detail", "next_at", "updated"])
        finally:
            dst.close()

    # ── run ──────────────────────────────────────────────────────────────────────────────────────────────
    def run(self) -> str:
        dst = connect(self.cfg.target_dsn, timeout_s=300)
        try:
            self.ensure_state(dst)
            try:
                src = connect(self.cfg.source_dsn, timeout_s=self.limits.full_copy_timeout_s, tunnel=self.cfg.tunnel)
            except Exception as e:  # noqa: BLE001
                return f"error: cannot connect to source: {redact(str(e))}"
            try:
                try:
                    busy = self._busy(src)
                    if busy:
                        return f"skipped: source busy ({busy})"
                    tables = self.discover(src)
                except ProgrammingError as e:
                    if "readonly" not in str(e):
                        raise
                    # the per-query limits cannot be applied: refuse rather than read without them
                    return "error: the source user is readonly=1; give it readonly=2 (docs/PRD_SYNC.md)"
                failed = 0
                for i, t in enumerate(tables):
                    busy = self._busy(src) if i else ""  # long runs: look again before every table
                    if busy:
                        return f"partial: stopped before {t.key}, source busy ({busy})"
                    try:
                        self.sync_table(src, dst, t, Throttle(self.limits, is_timeout=_is_timeout))
                    except RunAborted:
                        self._record(dst, t, status="aborted", detail="run aborted", keep=True)
                        raise
                    except TableAborted as e:
                        failed += 1
                        self._record(dst, t, status="error", detail=f"gave up for this run: {e}", keep=True)
                    except Exception as e:  # noqa: BLE001
                        failed += 1
                        log.warning("ch %s: %s", t.key, redact(str(e))[:300])
                        self._record(dst, t, status="error", detail=redact(str(e))[:500], keep=True)
                return f"ok: {len(tables)} tables, {failed} failed" if not failed else \
                    f"partial: {len(tables)} tables, {failed} failed"
            finally:
                src.close()
        finally:
            dst.close()

    def _busy(self, src) -> str:
        if self.limits.ch_busy_queries_max <= 0:
            return ""
        try:
            n = src.query("SELECT count() FROM system.processes WHERE is_initial_query AND query_id != queryID()",
                          settings=self._settings()).result_rows[0][0]
        except DatabaseError:
            log.info("ch busy check unavailable (grant SELECT ON system.processes to enable it)")
            return ""
        return f"{n} running queries" if n > self.limits.ch_busy_queries_max else ""

    # ── catalog ──────────────────────────────────────────────────────────────────────────────────────────
    def discover(self, src) -> list[ChTable]:
        rows = src.query(
            "SELECT database, name, engine, engine_full, sorting_key, partition_key, total_rows, total_bytes"
            " FROM system.tables"
            " WHERE database NOT IN {sys:Array(String)} AND NOT is_temporary AND name NOT LIKE '.inner%'"
            " ORDER BY database, name", parameters={"sys": list(_SYSTEM_DBS)}, settings=self._settings()).result_rows
        allow_db, allow_t = set(self.cfg.databases), set(self.cfg.tables)
        tables = [ChTable(*r) for r in rows
                  if (not allow_db or r[0] in allow_db) and (not allow_t or f"{r[0]}.{r[1]}" in allow_t)]
        for t in tables:
            self._describe(src, t)
        return tables

    def _describe(self, src, t: ChTable) -> None:
        if not t.engine.endswith("MergeTree"):
            t.reason = f"engine {t.engine} is not copied (copy the tables it reads from instead)"
            return
        cols = src.query("SELECT name, type FROM system.columns WHERE database = {d:String} AND table = {t:String}"
                         " AND default_kind NOT IN ('ALIAS', 'EPHEMERAL') ORDER BY position",
                         parameters={"d": t.database, "t": t.name}, settings=self._settings()).result_rows
        excluded = {c.split(".")[-1] for c in self.cfg.exclude_columns if c.rsplit(".", 1)[0] == t.key}
        t.columns = [(n, ty) for n, ty in cols if n not in excluded]
        types = dict(t.columns)
        lead = t.sorting_key.split(",")[0].strip().strip("`")
        for cand in self.cfg.cursor_columns:
            ty = types.get(cand)
            if not ty or not _TIME_TYPES.match(ty):
                continue
            # only a leading sort-key column limits a time range to its own granules (a partition-key-only cursor
            # would read whole partitions per window)
            if cand == lead:
                t.cursor, t.cursor_is_date = cand, ty.startswith("Date") and not ty.startswith("DateTime")
                break
        small = t.total_rows is not None and t.total_rows <= self.cfg.full_copy_max_rows and \
            (t.total_bytes or 0) <= self.cfg.full_copy_max_bytes
        if t.cursor:
            t.mode = "incremental"
        elif small:
            t.mode = "full"
        else:
            t.reason = (f"no cursor column ({', '.join(self.cfg.cursor_columns)}) leading the sorting key, and too"
                        f" large for a full copy ({t.total_rows} rows, {(t.total_bytes or 0) // 1024} KiB)")

    # ── state ────────────────────────────────────────────────────────────────────────────────────────────
    def ensure_state(self, dst) -> None:
        dst.command(f"CREATE DATABASE IF NOT EXISTS {self.state_db}")
        dst.command(f"""CREATE TABLE IF NOT EXISTS {self.state_db}.tables (
            name String, mode String, signature String, wm Nullable(Int64), pending_hi Nullable(Int64),
            rows_synced UInt64, last_rows UInt64, status String, detail String,
            last_run_at DateTime64(6, 'UTC'), last_ok_at Nullable(DateTime64(6, 'UTC')),
            source_estimate Nullable(UInt64),
            updated DateTime64(6, 'UTC')) ENGINE = ReplacingMergeTree(updated) ORDER BY name""")
        dst.command(f"""CREATE TABLE IF NOT EXISTS {self.state_db}.runs (
            engine String, started_at DateTime64(6, 'UTC'), finished_at Nullable(DateTime64(6, 'UTC')),
            status String, detail String, updated DateTime64(6, 'UTC'))
            ENGINE = ReplacingMergeTree(updated) ORDER BY engine""")
        # read by the MCP servers to tell a caller how far a copy is and when the next run comes
        dst.command(f"ALTER TABLE {self.state_db}.tables ADD COLUMN IF NOT EXISTS"
                    " load_started_at Nullable(DateTime64(6, 'UTC'))")
        dst.command(f"ALTER TABLE {self.state_db}.runs ADD COLUMN IF NOT EXISTS next_at Nullable(DateTime64(6, 'UTC'))")

    def _state(self, dst, t: ChTable) -> dict | None:
        r = dst.query(f"SELECT mode, signature, wm, pending_hi, rows_synced, {_micros('last_ok_at')},"
                      f" {_micros('load_started_at')}"
                      f" FROM {self.state_db}.tables FINAL"
                      " WHERE name = {n:String}", parameters={"n": t.key}).result_rows
        if not r:
            return None
        d = dict(zip(["mode", "signature", "wm", "pending_hi", "rows_synced", "last_ok_at", "load_started_at"], r[0]))
        d["last_ok_at"] = _from_micros(d["last_ok_at"])
        d["load_started_at"] = _from_micros(d["load_started_at"])
        return d

    def _record(self, dst, t: ChTable, *, status: str, detail: str = "", rows: int = 0, wm=..., pending=...,
                reset: bool = False, keep: bool = False) -> None:
        """keep=True (skipped/error/blocked): status only - the stored mode and signature stay, so a passing
        condition never makes the next run drop and re-read the table."""
        prev = (None if reset else self._state(dst, t)) or {}
        ok = status == "ok"
        mode, sig = (prev["mode"], prev["signature"]) if keep and prev else (t.mode, t.signature())
        dst.insert(self.cfg.target_prefix + STATE_DB + ".tables", [[
            t.key, mode, sig,
            prev.get("wm") if wm is ... else wm,
            prev.get("pending_hi") if pending is ... else pending,
            (prev.get("rows_synced") or 0) + rows, rows, status, detail,
            _now(), _now() if ok else prev.get("last_ok_at"), t.total_rows,
            _now() if reset else prev.get("load_started_at"), _now()]],
            column_names=["name", "mode", "signature", "wm", "pending_hi", "rows_synced", "last_rows", "status",
                          "detail", "last_run_at", "last_ok_at", "source_estimate", "load_started_at", "updated"])

    # ── per table ────────────────────────────────────────────────────────────────────────────────────────
    def sync_table(self, src, dst, t: ChTable, throttle: Throttle) -> None:
        if t.mode == "skipped":
            log.info("ch %s skipped: %s", t.key, t.reason)
            self._record(dst, t, status="skipped", detail=t.reason, keep=True)
            return
        state = self._state(dst, t)
        missing = not int(dst.command(f"EXISTS TABLE {self._dst(t)}"))
        if state is None or state["signature"] != t.signature() or missing:
            local = 0 if missing else int(dst.command(
                "SELECT total_rows FROM system.tables WHERE database = {d:String} AND name = {n:String}",
                parameters={"d": self.cfg.target_prefix + t.database, "n": t.name}) or 0)
            if state is not None and local > self.limits.rebuild_max_rows:
                self._record(dst, t, status="blocked", keep=True,
                             detail=f"columns/engine changed; rebuilding re-reads ~{local} rows from production:"
                                    f" run `make sync-rebuild T={t.key}` when acceptable")
                return
            self._create(dst, t, self._dst(t))
            self._record(dst, t, status="pending", detail="created", wm=None, pending=None, reset=True)
            state = self._state(dst, t)
        try:
            if t.mode == "full":
                self._full(src, dst, t, throttle)
            else:
                self._incremental(src, dst, t, throttle, state)
        except TableSkipped as e:
            log.info("ch %s skipped: %s", t.key, e)
            self._record(dst, t, status="skipped", detail=str(e), keep=True)

    def _create(self, dst, t: ChTable, ident: str) -> None:
        cols = ", ".join(f"{qi(n)} {ty}" for n, ty in t.columns)
        dst.command(f"CREATE DATABASE IF NOT EXISTS {qi(self.cfg.target_prefix + t.database)}")
        dst.command(f"DROP TABLE IF EXISTS {ident} SYNC")
        dst.command(f"CREATE TABLE {ident} ({cols}) ENGINE = {t.local_engine()}")

    def _copy(self, src, dst, t: ChTable, ident: str, where: str, params: dict, timeout_s: int) -> int:
        names = [n for n, _ in t.columns]
        q = f"SELECT {', '.join(qi(n) for n in names)} FROM {t.ident}" + (f" WHERE {where}" if where else "")
        stream = src.raw_stream(q, parameters=params, settings=self._settings(timeout_s), fmt="Native")
        try:
            summary = dst.raw_insert(ident, names, insert_block=stream, fmt="Native")
        finally:
            stream.close()
        return int(summary.written_rows)

    def _full(self, src, dst, t: ChTable, throttle: Throttle) -> None:
        shadow = self._dst(t, "__prd_sync_new")
        try:
            with throttle.batch():
                self._create(dst, t, shadow)
                n = self._copy(src, dst, t, shadow, "", {}, self.limits.full_copy_timeout_s)
        except Retry:
            dst.command(f"DROP TABLE IF EXISTS {shadow} SYNC")
            # not retried: the same statement would take as long again
            raise TableSkipped("full copy timed out (table larger than it looks)") from None
        dst.command(f"EXCHANGE TABLES {self._dst(t)} AND {shadow}")
        dst.command(f"DROP TABLE IF EXISTS {shadow} SYNC")
        self._record(dst, t, status="ok", detail=f"full copy {n} rows", rows=n, reset=True)

    def _bounds(self, t: ChTable, lo: int, hi: int) -> tuple[str, dict]:
        c = qi(t.cursor)
        if t.cursor_is_date:
            return (f"{c} > toDate(fromUnixTimestamp64Micro({{lo:Int64}}, 'UTC'))"
                    f" AND {c} <= toDate(fromUnixTimestamp64Micro({{hi:Int64}}, 'UTC'))"), {"lo": lo, "hi": hi}
        return (f"{c} > fromUnixTimestamp64Micro({{lo:Int64}}, 'UTC')"
                f" AND {c} <= fromUnixTimestamp64Micro({{hi:Int64}}, 'UTC')"), {"lo": lo, "hi": hi}

    def _incremental(self, src, dst, t: ChTable, throttle: Throttle, state: dict) -> None:
        if state["pending_hi"] is not None and state["wm"] is not None:
            # a window was being copied when the last run stopped: clear it before copying it again
            self._clear(dst, t, state["wm"], state["pending_hi"])
            self._record(dst, t, status="running", detail="cleared an unfinished window", pending=None)
        wm = state["wm"]
        c = qi(t.cursor)
        if wm is None:
            # the cursor leads the sorting key: read-in-order answers this from the first granule
            q = f"SELECT toUnixTimestamp64Micro(toDateTime64({c}, 6, 'UTC')) FROM {t.ident} ORDER BY {c} LIMIT 1"
            while True:
                try:
                    with throttle.batch():
                        r = src.query(q, settings=self._settings()).result_rows
                except Retry:
                    continue
                break
            if not r:
                self._record(dst, t, status="ok", detail="empty")
                return
            wm = r[0][0] - (_DAY if t.cursor_is_date else 1)
        now = src.query("SELECT toUnixTimestamp64Micro(now64(6))", settings=self._settings()).result_rows[0][0]
        end = now - self.cfg.lag_minutes * 60_000_000
        if t.cursor_is_date:
            end = end - end % _DAY - _DAY  # complete days only
        min_step, max_step = (_DAY, 31 * _DAY) if t.cursor_is_date else (1_000_000, _DAY)
        step = _DAY if t.cursor_is_date else _HOUR
        total = 0
        while wm < end:
            hi = min(end, wm + step)
            where, params = self._bounds(t, wm, hi)
            try:
                with throttle.batch():
                    n = src.query(f"SELECT count() FROM {t.ident} WHERE {where}", parameters=params,
                                  settings=self._settings()).result_rows[0][0]
            except Retry:
                step = max(min_step, step // 4)
                continue
            if n > throttle.rows * 4 and step > min_step:
                step = max(min_step, step // 4)
                continue
            written = 0
            if n:
                self._record(dst, t, status="running", detail=f"{total} rows this run", wm=wm, pending=hi)
                try:
                    with throttle.batch():
                        written = self._copy(src, dst, t, self._dst(t), where, params, self.limits.statement_timeout_s)
                except Retry:
                    self._clear(dst, t, wm, hi)
                    step = max(min_step, step // 2)
                    continue
                if written < n and t.engine in _PLAIN_ENGINES:
                    # a cut-short result must not move the position past rows it never delivered (only checkable
                    # on plain MergeTree: Replacing/Collapsing/... merges may lower the count in between)
                    self._clear(dst, t, wm, hi)
                    raise RuntimeError(f"window delivered {written} of {n} counted rows")
                total += written
            if not n:
                # empty window: jump to the next existing value instead of walking a sparse range window by window
                hi = self._next_value(src, t, hi, end, throttle)
            self._record(dst, t, status="running", detail=f"{total} rows this run", rows=written, wm=hi, pending=None)
            wm = hi
            if n < throttle.rows:
                step = min(max_step, step * 2)
        self._record(dst, t, status="ok", detail=f"{total} rows this run")

    def _next_value(self, src, t: ChTable, after: int, end: int, throttle: Throttle) -> int:
        """Position just below the first cursor value after `after` (read-in-order on the leading key), or `end`."""
        c = qi(t.cursor)
        lo = "toDate(fromUnixTimestamp64Micro({a:Int64}, 'UTC'))" if t.cursor_is_date else \
            "fromUnixTimestamp64Micro({a:Int64}, 'UTC')"
        q = (f"SELECT toUnixTimestamp64Micro(toDateTime64({c}, 6, 'UTC')) FROM {t.ident} WHERE {c} > {lo}"
             f" ORDER BY {c} LIMIT 1")
        try:
            with throttle.batch():
                r = src.query(q, parameters={"a": after}, settings=self._settings()).result_rows
        except Retry:
            return after
        if not r:
            return max(after, end)
        return max(after, min(end, r[0][0] - (_DAY if t.cursor_is_date else 1)))

    def _clear(self, dst, t: ChTable, lo: int, hi: int) -> None:
        where, params = self._bounds(t, lo, hi)
        dst.command(f"ALTER TABLE {self._dst(t)} DELETE WHERE {where}", parameters=params,
                    settings={"mutations_sync": 1})


def _now() -> datetime:
    return datetime.now(UTC)


# timestamps cross the driver as integers: a naive datetime coming back would be re-inserted shifted by the
# client's local offset
def _micros(col: str) -> str:
    return f"toUnixTimestamp64Micro({col})"


def _from_micros(v: int | None) -> datetime | None:
    return None if v is None else datetime.fromtimestamp(v / 1_000_000, UTC)


def forget(dst, prefix: str, name: str) -> None:
    """`make sync-rebuild`: drop the local copy and its state row; the next run loads it from scratch."""
    db, _, table = name.partition(".")
    dst.command(f"DROP TABLE IF EXISTS {qi(prefix + db)}.{qi(table)} SYNC")
    dst.command(f"DELETE FROM {qi(prefix + STATE_DB)}.tables WHERE name = {{n:String}}", parameters={"n": name})
