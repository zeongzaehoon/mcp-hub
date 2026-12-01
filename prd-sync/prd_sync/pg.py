"""PostgreSQL source -> local PostgreSQL, query-based (no replication slot, nothing installed on the source).

Per table, decided from the catalog on every run:
  incremental  primary key + a btree-indexed cursor column (PG_CURSOR_COLUMNS). Batches walk the cursor index
               in order (`cursor >= x ORDER BY cursor LIMIT n`: no sort) with a lookback for late commits and are
               upserted on the primary key. When one cursor value fills a whole batch (bulk update), that group is
               read in one statement if it is small enough, otherwise the table is skipped. A weekly reconcile walks
               the source primary key to drop rows deleted there and fetch rows the cursor never delivered.
  full         small tables (row estimate and size on disk) without that: one bounded COPY, swapped in locally.
  skipped      anything else - reading it would mean scanning a large table, so it is not read at all.
Every statement shape is checked with EXPLAIN (planned, not executed) before its first use on a table; a plan
that reads a large relation sequentially skips the table.
"""

import hashlib
import json
import logging
import socket
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta

import psycopg
from psycopg import sql

from .config import Limits, PgConfig, redact
from .throttle import Retry, RunAborted, TableAborted, Throttle

log = logging.getLogger("prd_sync")

APP_NAME = "ftg-prd-sync"
STATE_SCHEMA = "_prd_sync"
READER = "mcp_reader"
# a never-analyzed relation (no row estimate) this small on disk is cheap to read whole whatever it holds
_UNKNOWN_SMALL_BYTES = 1 << 20
# not date: with day granularity every busy day becomes one huge group of equal values
_TS_TYPES = {"timestamp with time zone", "timestamp without time zone"}
_SCANS = ("Seq Scan", "Index Scan", "Index Only Scan")
# bind parameters per statement stay well below the protocol limit (65535)
_MAX_PARAMS = 30_000


@dataclass
class Column:
    name: str
    type: str       # with typmod, e.g. timestamp(3) without time zone
    base: str       # without typmod
    portable: bool

    @property
    def local_type(self) -> str:
        # extension / enum / domain types may not exist locally: carried as text
        return self.type if self.portable else "text"


@dataclass
class Table:
    oid: int
    schema: str
    name: str
    estimate: int   # -1 = unknown (never analyzed)
    size: int       # bytes, table + indexes + toast, all partitions
    columns: list[Column] = field(default_factory=list)
    pk: list[str] = field(default_factory=list)
    cursor: str | None = None
    mode: str = "skipped"
    reason: str = ""
    checked: set = field(default_factory=set)

    @property
    def key(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def ident(self) -> sql.Composed:
        return sql.Identifier(self.schema, self.name)

    def col(self, name: str) -> Column:
        return next(c for c in self.columns if c.name == name)

    def signature(self) -> str:
        raw = json.dumps([self.mode, [(c.name, c.local_type) for c in self.columns], self.pk, self.cursor])
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


class TableSkipped(Exception):
    """Reading this table would be expensive for the source: leave it alone (the local copy is kept)."""


def _is_timeout(e: Exception) -> bool:
    return isinstance(e, psycopg.errors.QueryCanceled)


def connect_source(dsn: str, limits: Limits, tunnel: str = "") -> psycopg.Connection:
    """Read-only, short statements, no lock waits, no parallel workers, index paths preferred (a statement that can
    only be answered by a sequential scan still plans one, and the EXPLAIN check catches it); autocommit so no transaction (and no
    snapshot holding back vacuum) outlives a statement. Keepalives so a dead link does not hang the worker."""
    opts = (f"-c statement_timeout={limits.statement_timeout_s * 1000} -c lock_timeout=1000 "
            "-c idle_in_transaction_session_timeout=10000 -c default_transaction_read_only=on "
            "-c max_parallel_workers_per_gather=0 -c enable_seqscan=off")
    via = {}
    if tunnel:
        # connect to the tunnel; libpq still verifies the certificate against the DSN host (verify-full)
        h, _, port = tunnel.rpartition(":")
        via = {"hostaddr": socket.gethostbyname(h), "port": int(port)}
    return psycopg.connect(dsn, autocommit=True, application_name=APP_NAME, options=opts, connect_timeout=10, **via,
                           keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
                           tcp_user_timeout=(limits.full_copy_timeout_s + 30) * 1000)


def connect_target(dsn: str) -> psycopg.Connection:
    conn = psycopg.connect(dsn, application_name=APP_NAME, connect_timeout=10)
    conn.execute("SET TIME ZONE 'UTC'")
    conn.commit()
    return conn


def ensure_state(dst: psycopg.Connection) -> None:
    dst.execute(f"CREATE SCHEMA IF NOT EXISTS {STATE_SCHEMA}")
    dst.execute(f"""CREATE TABLE IF NOT EXISTS {STATE_SCHEMA}.tables (
        name text PRIMARY KEY, mode text, signature text, cursor_value text,
        rows_synced bigint NOT NULL DEFAULT 0, last_rows bigint, status text, detail text,
        last_run_at timestamptz, last_ok_at timestamptz, last_reconcile_at timestamptz,
        source_estimate bigint)""")
    dst.execute(f"""CREATE TABLE IF NOT EXISTS {STATE_SCHEMA}.runs (
        engine text PRIMARY KEY, started_at timestamptz, finished_at timestamptz, status text, detail text)""")
    # read by the MCP servers to tell a caller how far a copy is and when the next run comes
    dst.execute(f"ALTER TABLE {STATE_SCHEMA}.tables ADD COLUMN IF NOT EXISTS load_started_at timestamptz")
    dst.execute(f"ALTER TABLE {STATE_SCHEMA}.runs ADD COLUMN IF NOT EXISTS next_at timestamptz")
    dst.commit()


def ensure_reader(dst: psycopg.Connection, password: str) -> None:
    """MCP_READER_PASSWORD: a read-only login for the MCP servers (docs/PRD_SYNC.md). SELECT on every copied
    schema, existing and future (default privileges of the role prd-sync writes as), and on the state."""
    exists = dst.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (READER,)).fetchone()
    verb = "ALTER" if exists else "CREATE"
    dst.execute(sql.SQL(verb + " ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
        sql.Identifier(READER), sql.Literal(password)))
    dst.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(sql.Identifier(READER)))
    db = dst.execute("SELECT current_database()").fetchone()[0]
    dst.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(db), sql.Identifier(READER)))
    dst.execute(sql.SQL("ALTER DEFAULT PRIVILEGES GRANT USAGE ON SCHEMAS TO {}").format(sql.Identifier(READER)))
    dst.execute(sql.SQL("ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO {}").format(sql.Identifier(READER)))
    for (schema,) in dst.execute("SELECT nspname FROM pg_namespace"
                                 " WHERE nspname NOT LIKE 'pg\\_%' AND nspname <> 'information_schema'").fetchall():
        dst.execute(sql.SQL("GRANT USAGE ON SCHEMA {0} TO {1}; GRANT SELECT ON ALL TABLES IN SCHEMA {0} TO {1}").format(
            sql.Identifier(schema), sql.Identifier(READER)))
    dst.commit()


def forget(dst: psycopg.Connection, name: str) -> None:
    """`make sync-rebuild`: drop the local copy and its state; the next run loads it from scratch."""
    ensure_state(dst)
    schema, _, table = name.partition(".")
    dst.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(schema, table)))
    dst.execute(f"DELETE FROM {STATE_SCHEMA}.tables WHERE name = %s", (name,))
    dst.commit()


class PgSync:
    def __init__(self, cfg: PgConfig, limits: Limits) -> None:
        self.cfg = cfg
        self.limits = limits

    # ── schedule bookkeeping (in the target, so a wiped target also restarts the schedule) ────────────
    def last_started(self):
        with connect_target(self.cfg.target_dsn) as dst:
            ensure_state(dst)
            r = dst.execute(f"SELECT started_at FROM {STATE_SCHEMA}.runs WHERE engine = 'pg'").fetchone()
            return r[0] if r else None

    def mark(self, *, started: bool, status: str, detail: str = "", interval: timedelta | None = None) -> None:
        """interval (at the start of a run): stored as next_at = start + interval."""
        with connect_target(self.cfg.target_dsn) as dst:
            ensure_state(dst)
            dst.execute(f"""INSERT INTO {STATE_SCHEMA}.runs AS r (engine, started_at, finished_at, status, detail, next_at)
                            VALUES ('pg', now(), NULL, %(st)s, %(d)s, now() + %(i)s::interval)
                            ON CONFLICT (engine) DO UPDATE SET
                              started_at = CASE WHEN %(s)s THEN now() ELSE r.started_at END,
                              finished_at = CASE WHEN %(s)s THEN NULL ELSE now() END,
                              next_at = CASE WHEN %(s)s THEN now() + %(i)s::interval ELSE r.next_at END,
                              status = %(st)s, detail = %(d)s""",
                        {"s": started, "st": status, "d": detail, "i": interval})
            dst.commit()

    # ── run ──────────────────────────────────────────────────────────────────────────────────────────────
    def run(self) -> str:
        with connect_target(self.cfg.target_dsn) as dst:
            ensure_state(dst)
            try:
                src = connect_source(self.cfg.source_dsn, self.limits, self.cfg.tunnel)
            except Exception as e:  # noqa: BLE001
                return f"error: cannot connect to source: {redact(str(e))}"
            with src:
                busy = self._busy(src)
                if busy:
                    return f"skipped: source busy ({busy})"
                tables = self.discover(src)
                failed = 0
                for i, t in enumerate(tables):
                    busy = self._busy(src) if i else ""  # long runs: look again before every table
                    if busy:
                        return f"partial: stopped before {t.key}, source busy ({busy})"
                    try:
                        self.sync_table(src, dst, t, Throttle(self.limits, is_timeout=_is_timeout))
                    except RunAborted:
                        dst.rollback()
                        self._record(dst, t, "aborted", "run aborted", keep=True)
                        raise
                    except TableAborted as e:
                        dst.rollback()
                        failed += 1
                        self._record(dst, t, "error", f"gave up for this run: {e}", keep=True)
                    except Exception as e:  # noqa: BLE001
                        dst.rollback()
                        failed += 1
                        log.warning("pg %s: %s", t.key, redact(str(e)))
                        self._record(dst, t, "error", redact(str(e))[:500], keep=True)
                return f"ok: {len(tables)} tables, {failed} failed" if not failed else \
                    f"partial: {len(tables)} tables, {failed} failed"

    def _busy(self, src: psycopg.Connection) -> str:
        """Skip while the source is busy. Needs pg_monitor (or pg_read_all_stats) to see other sessions; without
        it the check is unavailable and only the per-statement limits protect the source."""
        if self.limits.pg_busy_active_max <= 0:
            return ""
        can_see = src.execute("SELECT pg_has_role(current_user, 'pg_read_all_stats', 'member')").fetchone()[0]
        if not can_see:
            log.info("pg busy check unavailable (grant pg_monitor to the sync role to enable it)")
            return ""
        n = src.execute("""SELECT count(*) FROM pg_stat_activity
                           WHERE state = 'active' AND backend_type = 'client backend'
                             AND pid <> pg_backend_pid()""").fetchone()[0]
        return f"{n} active queries" if n > self.limits.pg_busy_active_max else ""

    # ── catalog ──────────────────────────────────────────────────────────────────────────────────────────
    def discover(self, src: psycopg.Connection) -> list[Table]:
        rows = src.execute("""
            SELECT c.oid, n.nspname, c.relname,
                   CASE WHEN c.relkind = 'p' THEN
                        (SELECT coalesce(sum(greatest(pc.reltuples, 0)), -1)::bigint
                           FROM pg_partition_tree(c.oid) pt JOIN pg_class pc ON pc.oid = pt.relid
                          WHERE pc.relkind = 'r')
                        ELSE c.reltuples::bigint END,
                   CASE WHEN c.relkind = 'p' THEN
                        (SELECT coalesce(sum(pg_total_relation_size(pt.relid)), 0)::bigint
                           FROM pg_partition_tree(c.oid) pt)
                        ELSE pg_total_relation_size(c.oid) END
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname = ANY(%s)
               AND n.nspname <> %s
             ORDER BY 2, 3""", (self.cfg.schemas, STATE_SCHEMA)).fetchall()
        allow = set(self.cfg.tables)
        tables = [Table(*r) for r in rows if not allow or f"{r[1]}.{r[2]}" in allow]
        for t in tables:
            self._describe(src, t)
        return tables

    def _describe(self, src: psycopg.Connection, t: Table) -> None:
        cols = src.execute("""
            SELECT a.attname, format_type(a.atttypid, a.atttypmod), format_type(a.atttypid, NULL),
                   t.typnamespace = 'pg_catalog'::regnamespace
              FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
             WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
             ORDER BY a.attnum""", (t.oid,)).fetchall()
        excluded = {c.split(".")[-1] for c in self.cfg.exclude_columns if c.rsplit(".", 1)[0] == t.key}
        t.columns = [Column(*c) for c in cols if c[0] not in excluded]
        pk = [r[0] for r in src.execute("""
            SELECT a.attname FROM pg_index i
              JOIN unnest(i.indkey) WITH ORDINALITY k(attnum, ord) ON true
              JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
             WHERE i.indrelid = %s AND i.indisprimary ORDER BY k.ord""", (t.oid,)).fetchall()]
        if any(p in excluded for p in pk):
            t.reason = "a primary key column is excluded"
            return
        names = {c.name: c for c in t.columns}
        t.pk = pk if all(p in names and names[p].portable for p in pk) else []
        for cand in self.cfg.cursor_columns:
            c = names.get(cand)
            if c and c.base in _TS_TYPES and self._leading_btree(src, t.oid, cand):
                t.cursor = cand
                break
        if t.estimate >= 0:
            small = t.estimate <= self.cfg.full_copy_max_rows and t.size <= self.cfg.full_copy_max_bytes
        else:
            small = t.size <= _UNKNOWN_SMALL_BYTES
        if t.pk and t.cursor:
            t.mode = "incremental"
        elif small:
            t.mode = "full"
        else:
            t.reason = ("no primary key" if not pk else "unsupported primary key type" if not t.pk
                        else f"no indexed cursor column ({', '.join(self.cfg.cursor_columns)})")
            t.reason += f" and too large for a full copy (estimate {t.estimate} rows, {t.size // 1024} KiB)"

    @staticmethod
    def _leading_btree(src: psycopg.Connection, oid: int, column: str) -> bool:
        return src.execute("""
            SELECT EXISTS (SELECT 1 FROM pg_index i
                             JOIN pg_class ic ON ic.oid = i.indexrelid JOIN pg_am am ON am.oid = ic.relam
                             JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
                            WHERE i.indrelid = %s AND a.attname = %s AND am.amname = 'btree'
                              AND i.indisvalid AND i.indpred IS NULL)""", (oid, column)).fetchone()[0]

    def _check_plan(self, src: psycopg.Connection, t: Table, shape: str, query: sql.Composable, params) -> None:
        """EXPLAIN (planned, not executed) each statement shape once per table. Rejected: a sequential scan of a
        large relation, an index scan of a large relation without an index condition (a full index walk) unless
        it is a bare ordered walk under a LIMIT, a large sort, and any plan the planner had to fall back to a
        disabled node for. Estimates can be stale, so the cursor paths also avoid sorts by construction."""
        if shape in t.checked:
            return
        plan = src.execute(sql.SQL("EXPLAIN (FORMAT JSON, VERBOSE) ") + query, params).fetchone()[0][0]["Plan"]
        problems: list[str] = []
        large_cache: dict[tuple[str, str], bool] = {}

        def large(schema: str, rel: str) -> bool:
            if (schema, rel) not in large_cache:
                r = src.execute("""SELECT c.reltuples::bigint, pg_relation_size(c.oid)
                                     FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                                    WHERE n.nspname = %s AND c.relname = %s""", (schema, rel)).fetchone()
                large_cache[(schema, rel)] = r is None or r[0] > self.cfg.full_copy_max_rows or \
                    (r[0] < 0 and r[1] > _UNKNOWN_SMALL_BYTES)
            return large_cache[(schema, rel)]

        def walk(node: dict, under_limit: bool) -> None:
            kind = node.get("Node Type")
            if node.get("Disabled Nodes") or node.get("Total Cost", 0) >= 1e10:
                problems.append("plan the planner only found with disabled scans")
            if kind in _SCANS and large(node.get("Schema", ""), node.get("Relation Name", "")):
                rel = f"{node.get('Schema')}.{node.get('Relation Name')}"
                if kind == "Seq Scan":
                    problems.append(f"sequential scan of {rel}")
                elif not node.get("Index Cond") and (node.get("Filter") or not under_limit):
                    problems.append(f"full index scan of {rel}")
            elif kind in ("Sort", "Incremental Sort") and \
                    node.get("Plan Rows", 0) > max(self.cfg.full_copy_max_rows, 10 * self.limits.batch_rows):
                problems.append(f"sort of ~{node['Plan Rows']} rows")
            for child in node.get("Plans", []):
                walk(child, under_limit or kind == "Limit")

        walk(plan, False)
        if problems:
            raise TableSkipped(f"{shape} query would need a {problems[0]}")
        t.checked.add(shape)

    # ── state ────────────────────────────────────────────────────────────────────────────────────────────
    def _state(self, dst: psycopg.Connection, t: Table) -> dict | None:
        r = dst.execute(f"""SELECT signature, cursor_value, last_reconcile_at, status
                            FROM {STATE_SCHEMA}.tables WHERE name = %s""", (t.key,)).fetchone()
        return dict(zip(["signature", "cursor_value", "last_reconcile_at", "status"], r)) if r else None

    def _record(self, dst: psycopg.Connection, t: Table, status: str, detail: str = "", *, rows: int | None = None,
                cursor: str | None = None, reset: bool = False, reconciled: bool = False, keep: bool = False) -> None:
        """keep=True (skipped/error/blocked): status only - the stored mode and signature stay, so a passing
        condition (an index being rebuilt, a timeout) never makes the next run drop and re-read the table."""
        dst.execute(f"""
            INSERT INTO {STATE_SCHEMA}.tables AS s (name, mode, signature, status, detail, last_run_at,
                   last_ok_at, last_rows, rows_synced, last_reconcile_at, source_estimate, load_started_at)
            VALUES (%(name)s, %(mode)s, %(sig)s, %(status)s::text, %(detail)s, now(),
                    CASE WHEN %(status)s::text = 'ok' THEN now() END, %(rows)s::bigint, coalesce(%(rows)s::bigint, 0),
                    CASE WHEN %(reconciled)s::boolean THEN now() END, %(est)s::bigint, now())
            ON CONFLICT (name) DO UPDATE SET
                mode = CASE WHEN %(keep)s::boolean THEN s.mode ELSE EXCLUDED.mode END,
                signature = CASE WHEN %(keep)s::boolean THEN s.signature ELSE EXCLUDED.signature END,
                status = EXCLUDED.status, detail = EXCLUDED.detail, last_run_at = now(),
                -- NULL until a fresh copy has completed once: readers must not trust a half-loaded table
                last_ok_at = CASE WHEN %(status)s::text = 'ok' THEN now() WHEN %(reset)s::boolean THEN NULL
                                  ELSE s.last_ok_at END,
                load_started_at = CASE WHEN %(reset)s::boolean THEN now() ELSE s.load_started_at END,
                source_estimate = EXCLUDED.source_estimate,
                last_rows = coalesce(%(rows)s::bigint, s.last_rows),
                rows_synced = CASE WHEN %(reset)s::boolean THEN coalesce(%(rows)s::bigint, 0)
                                   ELSE s.rows_synced + coalesce(%(rows)s::bigint, 0) END,
                cursor_value = CASE WHEN %(reset)s::boolean THEN NULL
                                    ELSE coalesce(%(cursor)s, s.cursor_value) END,
                last_reconcile_at = CASE WHEN %(reconciled)s::boolean THEN now()
                                         WHEN %(reset)s::boolean THEN NULL ELSE s.last_reconcile_at END""",
                    {"name": t.key, "mode": t.mode, "sig": t.signature(), "status": status, "detail": detail,
                     "rows": rows, "reset": reset, "reconciled": reconciled, "keep": keep, "cursor": cursor,
                     "est": t.estimate if t.estimate >= 0 else None})
        dst.commit()

    def _local_rows(self, dst: psycopg.Connection, t: Table) -> int:
        r = dst.execute("SELECT reltuples::bigint FROM pg_class WHERE oid = to_regclass(%s)",
                        (t.ident.as_string(dst),)).fetchone()
        if r is None:
            return 0
        if r[0] >= 0:
            return r[0]
        return dst.execute(sql.SQL("SELECT count(*) FROM {}").format(t.ident)).fetchone()[0]

    # ── per table ────────────────────────────────────────────────────────────────────────────────────────
    def sync_table(self, src: psycopg.Connection, dst: psycopg.Connection, t: Table, throttle: Throttle) -> None:
        if t.mode == "skipped":
            log.info("pg %s skipped: %s", t.key, t.reason)
            self._record(dst, t, "skipped", t.reason, keep=True)
            return
        state = self._state(dst, t)
        missing = dst.execute("SELECT to_regclass(%s) IS NULL", (t.ident.as_string(dst),)).fetchone()[0]
        if state is None or state["signature"] != t.signature() or missing:
            local = 0 if missing else self._local_rows(dst, t)
            if state is not None and local > self.limits.rebuild_max_rows:
                self._record(dst, t, "blocked", f"columns/key changed; rebuilding re-reads ~{local} rows from"
                             f" production: run `make sync-rebuild T={t.key}` when acceptable", keep=True)
                return
            # new table, or its columns / key / mode changed: rebuild locally from scratch
            self._create_target(dst, t)
            # a fresh copy needs no reconcile until PG_RECONCILE_DAYS from now
            self._record(dst, t, "pending", "created", reset=True, reconciled=True)
            state = self._state(dst, t)
        try:
            if t.mode == "full":
                self._full(src, dst, t, throttle)
                return
            self._incremental(src, dst, t, throttle, state)
            last = state["last_reconcile_at"]
            if self.cfg.reconcile_days and (last is None or dst.execute(
                    "SELECT now() - %s > make_interval(days => %s)", (last, self.cfg.reconcile_days)).fetchone()[0]):
                self._reconcile(src, dst, t, throttle)
        except TableSkipped as e:
            dst.rollback()
            log.info("pg %s skipped: %s", t.key, e)
            self._record(dst, t, "skipped", str(e), keep=True)

    def _create_target(self, dst: psycopg.Connection, t: Table) -> None:
        cols = [sql.SQL("{} {}").format(sql.Identifier(c.name), sql.SQL(c.local_type)) for c in t.columns]
        if t.pk:
            cols.append(sql.SQL("PRIMARY KEY ({})").format(sql.SQL(", ").join(map(sql.Identifier, t.pk))))
        dst.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(t.schema)))
        dst.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(t.ident))
        dst.execute(sql.SQL("CREATE TABLE {} ({})").format(t.ident, sql.SQL(", ").join(cols)))

    def _select_list(self, t: Table) -> sql.Composed:
        return sql.SQL(", ").join(
            sql.Identifier(c.name) if c.portable
            else sql.SQL("{}::text AS {}").format(sql.Identifier(c.name), sql.Identifier(c.name))
            for c in t.columns)

    def _stage(self, dst: psycopg.Connection, t: Table) -> None:
        dst.execute("DROP TABLE IF EXISTS pg_temp._stage")
        dst.execute(sql.SQL("CREATE TEMP TABLE _stage (LIKE {}) ON COMMIT DROP").format(t.ident))

    def _copy(self, src: psycopg.Connection, dst: psycopg.Connection, query: sql.Composable, params) -> int:
        with src.cursor().copy(sql.SQL("COPY ({}) TO STDOUT").format(query), params) as cin, \
                dst.cursor().copy("COPY _stage FROM STDIN") as cout:
            for chunk in cin:
                cout.write(chunk)
        return dst.execute("SELECT count(*) FROM _stage").fetchone()[0]

    @contextmanager
    def _long(self, src: psycopg.Connection):
        """The few one-statement reads (small table, one cursor group) get the longer full-copy timeout."""
        src.execute(f"SET statement_timeout = {self.limits.full_copy_timeout_s * 1000}")
        try:
            yield
        finally:
            src.execute(f"SET statement_timeout = {self.limits.statement_timeout_s * 1000}")

    def _full(self, src: psycopg.Connection, dst: psycopg.Connection, t: Table, throttle: Throttle) -> None:
        query = sql.SQL("SELECT {} FROM {}").format(self._select_list(t), t.ident)
        try:
            # the one statement meant to read a (small) table whole: a plain sequential scan is the cheap plan
            src.execute("SET enable_seqscan = on")
            self._check_plan(src, t, "full", query, None)
            with throttle.batch(), self._long(src):
                self._stage(dst, t)
                n = self._copy(src, dst, query, None)
        except Retry:
            # not retried: the same statement would take as long again
            raise TableSkipped("full copy timed out (table larger than it looks)") from None
        finally:
            src.execute("SET enable_seqscan = off")
        dst.execute(sql.SQL("TRUNCATE {}").format(t.ident))
        dst.execute(sql.SQL("INSERT INTO {} SELECT * FROM _stage").format(t.ident))
        self._record(dst, t, "ok", f"full copy {n} rows", rows=n, reset=True)

    def _cursor_query(self, t: Table, lo: tuple | None, hi: tuple, rows: int | None):
        """SELECT ... WHERE <lo> AND <hi> [ORDER BY cursor LIMIT rows]. lo: None (from the start) or
        (op, value, lookback_minutes|None); hi: (op, value). Returns (query, params, shape)."""
        c = sql.Identifier(t.cursor)
        ctype = sql.SQL(t.col(t.cursor).type)
        params: list = []
        if lo is None:
            conds = [sql.SQL("{} IS NOT NULL").format(c)]
            shape = "start"
        elif lo[2] is not None:
            conds = [sql.SQL("{} " + lo[0] + " %s::{} - make_interval(mins => %s)").format(c, ctype)]
            params += [lo[1], lo[2]]
            shape = "lookback"
        else:
            conds = [sql.SQL("{} " + lo[0] + " %s::{}").format(c, ctype)]
            params.append(lo[1])
            shape = lo[0]
        conds.append(sql.SQL("{} " + hi[0] + " %s::{}").format(c, ctype))
        params.append(hi[1])
        q = sql.SQL("SELECT {} FROM {} WHERE {}").format(self._select_list(t), t.ident, sql.SQL(" AND ").join(conds))
        if rows is not None:
            q += sql.SQL(" ORDER BY {} LIMIT {}").format(c, sql.Literal(rows))
        return q, params, f"{shape}{hi[0]}"

    def _incremental(self, src, dst, t: Table, throttle: Throttle, state: dict) -> None:
        """Phases, each paged in cursor-index order: the lookback below the stored position (late commits), then
        everything after it up to a bound fixed at the start (now + 1 day: future-dated rows cannot drag the
        position ahead, and a busy table cannot keep the loop chasing). The stored position itself is not read
        again, so a quiet table does not re-read its last bulk-update group every run."""
        upsert = self._upsert_sql(t)
        bounds = sql.SQL("SELECT min({c})::text, max({c})::text FROM _stage").format(c=sql.Identifier(t.cursor))
        ctype = sql.SQL(t.col(t.cursor).type)
        bound = src.execute(sql.SQL("SELECT (now() + interval '1 day')::{}::text").format(ctype)).fetchone()[0]
        v = state["cursor_value"]
        if v is None:
            phases = [(None, ("<=", bound), True)]
        else:
            phases = [((">=", v, self.cfg.lookback_minutes), ("<", v), False), ((">", v, None), ("<=", bound), True)]
        total = 0
        for lo, hi, advances in phases:
            while True:
                rows = throttle.rows
                query, params, shape = self._cursor_query(t, lo, hi, rows)
                self._check_plan(src, t, shape, query, params)
                try:
                    with throttle.batch():
                        self._stage(dst, t)
                        n = self._copy(src, dst, query, params)
                except Retry:
                    dst.rollback()
                    continue
                if not n:
                    dst.commit()
                    break
                dst.execute(upsert)
                first, last = dst.execute(bounds).fetchone()
                total += n
                # only the forward phase moves the stored position (the lookback lies below it)
                pos = last if advances else None
                if n < rows:
                    self._record(dst, t, "running", f"{total} rows this run", rows=n, cursor=pos)
                    break
                if first == last:
                    # one cursor value fills a whole batch (bulk update): read that group separately
                    total += self._group(src, dst, t, throttle, last, upsert)
                    lo = (">", last, None)
                else:
                    # the last value's group may continue past the batch: start the next batch at it (< n rows)
                    lo = (">=", last, None)
                self._record(dst, t, "running", f"{total} rows this run", rows=n, cursor=pos)
        self._record(dst, t, "ok", f"{total} rows this run", rows=0)

    def _group(self, src, dst, t: Table, throttle: Throttle, value: str, upsert) -> int:
        """All rows sharing one cursor value (a bulk update). Small groups: one statement. Large ones: their keys
        in one statement on the cursor index (no ORDER BY, so no sort however stale the statistics), then the
        rows by key in bounded chunks."""
        c, ctype = sql.Identifier(t.cursor), sql.SQL(t.col(t.cursor).type)
        count_q = sql.SQL("SELECT count(*) FROM {} WHERE {} = %s::{}").format(t.ident, c, ctype)
        self._check_plan(src, t, "group-count", count_q, [value])
        try:
            with throttle.batch():
                size = src.execute(count_q, [value]).fetchone()[0]
        except Retry:
            size = None  # too many even to count quickly: treat as large
        if size is not None and size <= self.cfg.full_copy_max_rows:
            query, params, _ = self._cursor_query(t, (">=", value, None), ("<=", value), None)
            self._check_plan(src, t, "group", query, params)
            try:
                with throttle.batch(), self._long(src):
                    self._stage(dst, t)
                    n = self._copy(src, dst, query, params)
                dst.execute(upsert)
                return n
            except Retry:
                dst.rollback()  # too slow in one statement: list the keys instead
        pk = sql.SQL(", ").join(map(sql.Identifier, t.pk))
        keys_q = sql.SQL("SELECT {} FROM {} WHERE {} = %s::{}").format(pk, t.ident, c, ctype)
        self._check_plan(src, t, "group-keys", keys_q, [value])
        try:
            with throttle.batch(), self._long(src):
                keys = src.execute(keys_q, [value]).fetchall()
        except Retry:
            raise TableSkipped(f"the rows sharing {t.cursor} = {value} are too many to list within"
                               f" {self.limits.full_copy_timeout_s}s") from None
        return self._fetch_keys(src, dst, t, throttle, keys, upsert)

    def _fetch_keys(self, src, dst, t: Table, throttle: Throttle, keys: list, upsert) -> int:
        """Copy the rows with these primary keys (in parameter-bounded chunks) and upsert them."""
        pk = sql.SQL(", ").join(map(sql.Identifier, t.pk))
        fetched, i = 0, 0
        while i < len(keys):
            part = keys[i:i + max(1, min(throttle.rows, _MAX_PARAMS // len(t.pk)))]
            q = sql.SQL("SELECT {cols} FROM {t} WHERE ({pk}) IN ({vals})").format(
                cols=self._select_list(t), t=t.ident, pk=pk,
                vals=sql.SQL(", ").join(sql.SQL("({})").format(sql.SQL(", ").join(sql.Placeholder() * len(t.pk)))
                                        for _ in part))
            flat = [v for k in part for v in k]
            self._check_plan(src, t, "pk-in", q, flat)
            try:
                with throttle.batch():
                    self._stage(dst, t)
                    fetched += self._copy(src, dst, q, flat)
            except Retry:
                dst.rollback()
                continue
            dst.execute(upsert)
            dst.commit()
            i += len(part)
        return fetched

    def _upsert_sql(self, t: Table) -> sql.Composed:
        cols = [c.name for c in t.columns]
        rest = [c for c in cols if c not in t.pk]
        action = sql.SQL("DO NOTHING") if not rest else sql.SQL("DO UPDATE SET {}").format(sql.SQL(", ").join(
            sql.SQL("{c} = EXCLUDED.{c}").format(c=sql.Identifier(c)) for c in rest))
        return sql.SQL("INSERT INTO {t} SELECT * FROM _stage ON CONFLICT ({pk}) {a}").format(
            t=t.ident, pk=sql.SQL(", ").join(map(sql.Identifier, t.pk)), a=action)

    def _reconcile(self, src, dst, t: Table, throttle: Throttle) -> None:
        """Walk the source primary key (index order, no sort) in batches: drop local rows the source no longer
        has, fetch rows the cursor never delivered (NULL cursor, inserts committed later than the lookback).
        Rows that exist on both sides are not compared: a late update shows up with the row's next update."""
        pk = sql.SQL(", ").join(map(sql.Identifier, t.pk))
        pk_types = sql.SQL(", ").join(sql.SQL("{} {}").format(sql.Identifier(p), sql.SQL(t.col(p).type)) for p in t.pk)
        dst.execute("DROP TABLE IF EXISTS pg_temp._seen")
        dst.execute(sql.SQL("CREATE TEMP TABLE _seen ({})").format(pk_types))
        after = None
        while True:
            rows = throttle.rows
            if after is None:
                q = sql.SQL("SELECT {pk} FROM {t} ORDER BY {pk} LIMIT {n}").format(pk=pk, t=t.ident, n=sql.Literal(rows))
                params: list = []
            else:
                q = sql.SQL("SELECT {pk} FROM {t} WHERE ({pk}) > ({ph}) ORDER BY {pk} LIMIT {n}").format(
                    pk=pk, t=t.ident, ph=sql.SQL(", ").join(sql.Placeholder() * len(t.pk)), n=sql.Literal(rows))
                params = list(after)
            self._check_plan(src, t, "pk-first" if after is None else "pk-next", q, params)
            try:
                with throttle.batch():
                    keys = src.execute(q, params).fetchall()
            except Retry:
                continue
            if keys:
                with dst.cursor().copy(sql.SQL("COPY _seen ({}) FROM STDIN").format(pk)) as cp:
                    for k in keys:
                        cp.write_row(k)
                after = keys[-1]
            if len(keys) < rows:
                break
        join = sql.SQL(" AND ").join(sql.SQL("s.{c} = x.{c}").format(c=sql.Identifier(p)) for p in t.pk)
        deleted = dst.execute(sql.SQL("DELETE FROM {t} x WHERE NOT EXISTS (SELECT 1 FROM _seen s WHERE {j})").format(
            t=t.ident, j=join)).rowcount
        missing = dst.execute(sql.SQL("SELECT {pk} FROM _seen s WHERE NOT EXISTS (SELECT 1 FROM {t} x WHERE {j})").format(
            pk=sql.SQL(", ").join(sql.SQL("s.{}").format(sql.Identifier(p)) for p in t.pk), t=t.ident, j=join)).fetchall()
        dst.commit()
        fetched = self._fetch_keys(src, dst, t, throttle, missing, self._upsert_sql(t))
        self._record(dst, t, "ok", f"reconciled: {deleted} deleted, {fetched} fetched", rows=0, reconciled=True)
