"""Settings from env (env/prd-sync.env, secrets in env/secrets/prd-sync.env). Nothing here is ever logged as-is:
DSNs carry passwords, use `redact()` for messages."""

import os
import re
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit, urlunsplit

from psycopg.conninfo import conninfo_to_dict

# the only sslmode accepted for a non-local source: verifies the certificate and the host name
_VERIFIED_SSLMODES = {"verify-full"}


class ConfigError(ValueError):
    pass


def _list(name: str, default: str = "") -> list[str]:
    return [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        v = int(raw) if raw else default
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None
    if v < 0:
        raise ConfigError(f"{name} must be >= 0")
    return v


def _tunnel(name: str) -> str:
    raw = os.environ.get(name, "").strip()
    if raw and not re.fullmatch(r"[A-Za-z0-9.\-]+:\d{1,5}", raw):
        raise ConfigError(f"{name} must be host:port")
    return raw


def _ratio() -> float:
    raw = os.environ.get("SYNC_PAUSE_RATIO", "").strip()
    try:
        v = float(raw) if raw else Limits.pause_ratio
    except ValueError:
        raise ConfigError("SYNC_PAUSE_RATIO must be a number") from None
    if not 0.1 <= v <= 20:
        raise ConfigError("SYNC_PAUSE_RATIO must be between 0.1 and 20")
    return v


def redact(text: str) -> str:
    """Drop passwords (driver errors echo DSNs) and row values (`Key (email)=(...)`, `invalid input ...: "..."`)
    from anything that goes to logs or the state tables."""
    text = re.sub(r"(://[^:/@\s]+:)[^@\s]+@", r"\1***@", text)
    text = re.sub(r"(password\s*=\s*)('(?:[^'\\]|\\.)*'|\S+)", r"\1***", text, flags=re.IGNORECASE)
    text = re.split(r"\n?DETAIL:", text, maxsplit=1)[0]
    text = re.sub(r"\)=\([^)]*\)", ")=(…)", text)
    return re.sub(r':\s*"[^"]*"', ': "…"', text)


@dataclass(frozen=True)
class Limits:
    """How gently the production databases are read. Every statement is short and bounded; a slow answer makes
    the next batch smaller, repeated timeouts end the run (it resumes from the stored position next time)."""

    batch_rows: int = 5000
    statement_timeout_s: int = 5
    # one-statement copy of a small table; short so a waiting ALTER TABLE (and the app behind it) is not stalled
    full_copy_timeout_s: int = 15
    max_timeouts: int = 3
    # sleep after each batch = its duration x pause_ratio (1 = the source is busy with us at most half the time)
    pause_ratio: float = 1.0
    pg_busy_active_max: int = 20
    ch_busy_queries_max: int = 10
    # a column/key change normally rebuilds the local table from scratch; above this many local rows it waits for
    # `make sync-rebuild` instead of silently re-reading a large table from production
    rebuild_max_rows: int = 1_000_000


@dataclass(frozen=True)
class PgConfig:
    source_dsn: str
    target_dsn: str
    schemas: list[str]
    tables: list[str]
    exclude_columns: set[str]
    cursor_columns: list[str]
    full_copy_max_rows: int
    lookback_minutes: int
    reconcile_days: int
    full_copy_max_bytes: int = 64 << 20
    # host:port of a local tunnel (SSM / bastion) to the source; the DSN host stays the certificate name
    tunnel: str = ""
    # MCP_READER_PASSWORD: read-only login `mcp_reader` for the MCP servers, kept in sync at worker start
    reader_password: str = ""


@dataclass(frozen=True)
class ChConfig:
    source_dsn: str
    target_dsn: str
    databases: list[str]
    tables: list[str]
    exclude_columns: set[str]
    cursor_columns: list[str]
    full_copy_max_rows: int
    lag_minutes: int
    target_prefix: str = ""
    full_copy_max_bytes: int = 64 << 20
    tunnel: str = ""


@dataclass(frozen=True)
class Config:
    interval_hours: int
    limits: Limits
    pg: PgConfig | None
    ch: ChConfig | None
    insecure_hosts: set[str] = field(default_factory=set)


def check_pg_tls(dsn: str, insecure_hosts: set[str]) -> str:
    """A production source must verify the server certificate. Without an sslmode the strict one is added
    (PGSSLROOTCERT points at the AWS RDS bundle in the image)."""
    try:
        params = conninfo_to_dict(dsn)
    except Exception:  # noqa: BLE001
        raise ConfigError("PG_SOURCE_DSN is not a valid libpq connection string") from None
    host = (params.get("host") or "").lower()
    if not host or host.startswith("/") or "," in host:
        raise ConfigError("PG_SOURCE_DSN needs exactly one host")
    if params.get("hostaddr"):
        # hostaddr decides where the connection goes; host would only be used for the certificate check
        raise ConfigError("PG_SOURCE_DSN must not set hostaddr (use PG_SOURCE_TUNNEL=host:port for a tunnel)")
    if host in insecure_hosts:
        return dsn
    mode = params.get("sslmode")
    if mode is None:
        sep = "&" if "?" in dsn else "?"
        return f"{dsn}{sep}sslmode=verify-full" if "://" in dsn else f"{dsn} sslmode=verify-full"
    if mode not in _VERIFIED_SSLMODES:
        raise ConfigError(f"PG_SOURCE_DSN sslmode={mode} does not verify the server; use verify-full")
    return dsn


def check_ch_tls(dsn: str, insecure_hosts: set[str]) -> str:
    u = urlsplit(dsn)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ConfigError("CH_SOURCE_DSN must be http(s)://user:password@host:port")
    if u.scheme == "http" and u.hostname.lower() not in insecure_hosts:
        raise ConfigError("CH_SOURCE_DSN must use https for a non-local host")
    return dsn


def with_password(url: str, password: str) -> str:
    """The local copies' password lives in env/secrets/replica.env (generated by `make sync-init`); the tracked
    target URLs carry only the user."""
    u = urlsplit(url)
    if not password or u.password is not None or not u.username:
        return url
    netloc = f"{u.username}:{quote(password, safe='')}@{u.hostname}" + (f":{u.port}" if u.port else "")
    return urlunsplit(u._replace(netloc=netloc))


def load() -> Config:
    insecure = {h.lower() for h in _list("SYNC_INSECURE_HOSTS")}
    limits = Limits(
        batch_rows=max(1, _int("SYNC_BATCH_ROWS", Limits.batch_rows)),
        statement_timeout_s=max(1, _int("SYNC_STATEMENT_TIMEOUT_S", Limits.statement_timeout_s)),
        full_copy_timeout_s=max(1, _int("SYNC_FULL_COPY_TIMEOUT_S", Limits.full_copy_timeout_s)),
        max_timeouts=max(1, _int("SYNC_MAX_TIMEOUTS", Limits.max_timeouts)),
        pause_ratio=_ratio(),
        pg_busy_active_max=_int("PG_BUSY_ACTIVE_MAX", Limits.pg_busy_active_max),
        ch_busy_queries_max=_int("CH_BUSY_QUERIES_MAX", Limits.ch_busy_queries_max),
        rebuild_max_rows=_int("SYNC_REBUILD_MAX_ROWS", Limits.rebuild_max_rows),
    )
    pg = None
    if os.environ.get("PG_SOURCE_DSN", "").strip():
        if not os.environ.get("PG_TARGET_DSN", "").strip():
            raise ConfigError("PG_TARGET_DSN is required with PG_SOURCE_DSN")
        pg = PgConfig(
            source_dsn=check_pg_tls(os.environ["PG_SOURCE_DSN"].strip(), insecure),
            target_dsn=with_password(os.environ["PG_TARGET_DSN"].strip(), os.environ.get("REPLICA_PASSWORD", "")),
            schemas=_list("PG_SCHEMAS", "public"),
            tables=_list("PG_TABLES"),
            exclude_columns=set(_list("PG_EXCLUDE_COLUMNS")),
            cursor_columns=_list("PG_CURSOR_COLUMNS", "updated_at,modified_at,updated"),
            full_copy_max_rows=_int("PG_FULL_COPY_MAX_ROWS", 100_000),
            lookback_minutes=_int("PG_LOOKBACK_MINUTES", 10),
            reconcile_days=_int("PG_RECONCILE_DAYS", 7),
            full_copy_max_bytes=_int("PG_FULL_COPY_MAX_BYTES", 64 << 20),
            tunnel=_tunnel("PG_SOURCE_TUNNEL"),
            reader_password=os.environ.get("MCP_READER_PASSWORD", ""),
        )
    ch = None
    if os.environ.get("CH_SOURCE_DSN", "").strip():
        if not os.environ.get("CH_TARGET_DSN", "").strip():
            raise ConfigError("CH_TARGET_DSN is required with CH_SOURCE_DSN")
        ch = ChConfig(
            source_dsn=check_ch_tls(os.environ["CH_SOURCE_DSN"].strip(), insecure),
            target_dsn=with_password(os.environ["CH_TARGET_DSN"].strip(), os.environ.get("REPLICA_PASSWORD", "")),
            databases=_list("CH_DATABASES"),
            tables=_list("CH_TABLES"),
            exclude_columns=set(_list("CH_EXCLUDE_COLUMNS")),
            cursor_columns=_list("CH_CURSOR_COLUMNS", "updated_at,event_time,created_at,timestamp,ts,date"),
            full_copy_max_rows=_int("CH_FULL_COPY_MAX_ROWS", 200_000),
            lag_minutes=_int("CH_LAG_MINUTES", 10),
            target_prefix=os.environ.get("CH_TARGET_DB_PREFIX", "").strip(),
            full_copy_max_bytes=_int("CH_FULL_COPY_MAX_BYTES", 64 << 20),
            tunnel=_tunnel("CH_SOURCE_TUNNEL"),
        )
    return Config(interval_hours=max(1, _int("SYNC_INTERVAL_HOURS", 4)), limits=limits, pg=pg, ch=ch,
                  insecure_hosts=insecure)
