import pytest

from prd_sync import config, main
from prd_sync.config import ConfigError, check_ch_tls, check_pg_tls, redact

LOCAL = {"pg-sample", "clickhouse"}


def test_production_postgres_must_verify_the_certificate():
    assert check_pg_tls("postgresql://u:p@db.example.com/app", LOCAL).endswith("?sslmode=verify-full")
    assert check_pg_tls("host=db.example.com dbname=app", LOCAL).endswith(" sslmode=verify-full")
    for weak in ("disable", "allow", "prefer", "require", "verify-ca"):
        with pytest.raises(ConfigError, match="verify-full"):
            check_pg_tls(f"postgresql://u:p@db.example.com/app?sslmode={weak}", LOCAL)
    assert check_pg_tls("postgresql://u:p@pg-sample/sample?sslmode=disable", LOCAL)  # dev sample only


def test_production_clickhouse_must_use_https():
    with pytest.raises(ConfigError, match="https"):
        check_ch_tls("http://u:p@ch.example.com:8123", LOCAL)
    assert check_ch_tls("https://u:p@ch.example.com:8443", LOCAL)
    assert check_ch_tls("http://u:p@clickhouse:8123", LOCAL)


def test_passwords_are_redacted_from_messages():
    msg = 'connection to "postgresql://sync:s3cr3t@db.example.com/app" failed; password=hunter2 rejected'
    out = redact(msg)
    assert "s3cr3t" not in out and "hunter2" not in out and "db.example.com" in out


def test_target_is_required_with_a_source(monkeypatch):
    monkeypatch.setenv("PG_SOURCE_DSN", "postgresql://u:p@pg-sample/sample")
    monkeypatch.setenv("SYNC_INSECURE_HOSTS", "pg-sample")
    monkeypatch.delenv("PG_TARGET_DSN", raising=False)
    with pytest.raises(ConfigError, match="PG_TARGET_DSN"):
        config.load()


def test_bad_config_exits_once_mode_without_touching_anything(monkeypatch):
    monkeypatch.setenv("PG_SOURCE_DSN", "postgresql://u:p@db.example.com/app?sslmode=disable")
    monkeypatch.setenv("PG_TARGET_DSN", "postgresql://u:p@localhost/x")
    monkeypatch.delenv("SYNC_INSECURE_HOSTS", raising=False)
    assert main.main(["--once"]) == 2


class FakeEngine:
    def __init__(self, last):
        self.last = last

    def last_started(self):
        return self.last


def test_due_respects_the_stored_start_across_restarts():
    from datetime import UTC, datetime, timedelta
    now = datetime.now(UTC)
    assert main.due(FakeEngine(None), timedelta(hours=4))
    assert not main.due(FakeEngine(now - timedelta(hours=1)), timedelta(hours=4))
    assert main.due(FakeEngine(now - timedelta(hours=4, seconds=1)), timedelta(hours=4))


def test_replica_password_is_added_only_where_missing():
    assert config.with_password("postgresql://replica@pg-replica:5432/prd", "a/b@c") == \
        "postgresql://replica:a%2Fb%40c@pg-replica:5432/prd"
    assert config.with_password("http://default:given@ch-replica:8123", "x") == "http://default:given@ch-replica:8123"
    assert config.with_password("http://default@ch-replica:8123", "") == "http://default@ch-replica:8123"


def test_tunnels_keep_the_certificate_name(monkeypatch):
    from prd_sync.ch import connect
    from prd_sync.pg import connect_source

    from .conftest import CH, FAST, PG
    # the DSN host does not resolve: only the tunnel address is dialled
    pg_dsn = PG.replace("localhost:55432", "db.invalid:5432") + "/sample"
    with connect_source(pg_dsn, FAST, tunnel="localhost:55432") as c:
        assert c.execute("SELECT 1").fetchone() == (1,)
    ch = connect(CH.replace("localhost:58123", "ch.invalid:8123"), timeout_s=10, tunnel="localhost:58123")
    assert ch.command("SELECT 1") == 1
    ch.close()
    monkeypatch.setenv("PG_SOURCE_TUNNEL", "not a tunnel")
    monkeypatch.setenv("PG_SOURCE_DSN", "postgresql://u:p@db.example.com/app")
    monkeypatch.setenv("PG_TARGET_DSN", "postgresql://u:p@localhost/x")
    with pytest.raises(ConfigError, match="host:port"):
        config.load()
