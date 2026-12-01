"""prd-sync local copies: when a table may be answered from, and what the caller is told (pure logic)."""

from datetime import UTC, datetime, timedelta

import pytest

from mcp_postgres.sqlguard import SqlRejected, admit
from mcpcluster_common.model import TenantSpec
from mcpcluster_common.syncstate import MISS, NotReady, ProbeCache, RunState, TableState, assess, summary

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


def st(name="public.orders", **kw):
    base = {"mode": "incremental", "status": "ok", "last_ok_at": NOW - timedelta(hours=1), "last_run_at": NOW,
            "rows_synced": 100, "source_estimate": 100, "load_started_at": NOW - timedelta(days=1)}
    base.update(kw)
    return TableState(name=name, **base)


def running(started=NOW - timedelta(minutes=30)):
    return RunState(started_at=started, finished_at=None, next_at=started + timedelta(hours=4))


def test_not_a_copy_or_untracked_tables_get_no_note():
    assert assess([], running(), NOW) is None


def test_complete_copy_is_answered_with_its_age():
    note = assess([st(), st("public.items", last_ok_at=NOW - timedelta(hours=3))], running(), NOW)
    assert note["as_of"] == {"public.items": "2026-12-01T03:00+00:00", "public.orders": "2026-12-01T05:00+00:00"}
    assert note["next_refresh"] == "2026-12-01T09:30+00:00" and "warning" not in note


def test_loading_table_in_this_run_is_refused_with_a_pace_based_eta():
    # 30 minutes in, 1/4 copied: 90 more minutes
    t = st(last_ok_at=None, status="running", rows_synced=250, source_estimate=1000,
           load_started_at=NOW - timedelta(minutes=30), last_run_at=NOW - timedelta(seconds=5))
    with pytest.raises(NotReady) as e:
        assess([t, st("public.items")], running(), NOW)
    msg = str(e.value)
    assert "public.orders is still being copied" in msg and "25%: 250 of ~1,000 rows" in msg
    assert "around 2026-12-01T07:30+00:00; ask again after that" in msg and "items" not in msg


def test_load_spread_over_runs_points_at_the_next_run_instead_of_guessing():
    t = st(last_ok_at=None, status="aborted", rows_synced=10, source_estimate=1000,
           load_started_at=NOW - timedelta(days=1), last_run_at=NOW - timedelta(hours=2))
    done = RunState(started_at=NOW - timedelta(hours=3), finished_at=NOW - timedelta(hours=2),
                    next_at=NOW + timedelta(hours=1))
    with pytest.raises(NotReady, match="next sync run at 2026-12-01T07:00"):
        assess([t], done, NOW)
    with pytest.raises(NotReady, match="end cannot be estimated yet"):
        assess([t], running(), NOW)   # an earlier run's rows: no pace for this run
    with pytest.raises(NotReady, match="ask again later"):
        assess([t], None, NOW)


def test_overdue_next_run_is_not_shown_in_the_past():
    t = st(last_ok_at=None, rows_synced=0, source_estimate=None)
    late = RunState(started_at=NOW - timedelta(hours=5), finished_at=NOW - timedelta(hours=5), next_at=NOW - timedelta(hours=1))
    with pytest.raises(NotReady, match=r"0 rows so far\). Copying continues in the next sync run at 2026-12-01T06:00"):
        assess([t], late, NOW)


def test_left_out_and_blocked_tables():
    with pytest.raises(NotReady, match="not copied from production"):
        assess([st(mode="skipped", status="skipped", last_ok_at=None, rows_synced=0)], None, NOW)
    with pytest.raises(NotReady, match="waiting for an operator to rebuild"):
        assess([st(status="blocked", last_ok_at=None)], None, NOW)
    note = assess([st(status="blocked")], None, NOW)   # an older complete copy is still served, with a warning
    assert "public.orders" in note["warning"]


def test_summary_lines():
    assert summary(st(), None, NOW) == "complete, as of 2026-12-01T05:00+00:00"
    assert summary(st(last_ok_at=None, rows_synced=5, source_estimate=10), None, NOW) == "loading (50%: 5 of ~10 rows)"
    assert summary(st(mode="skipped", last_ok_at=None), None, NOW) == "not copied from production"


def test_state_detail_never_reaches_the_caller():
    # TableState carries no detail/error text at all: driver errors stay in prd-sync's own logs
    assert "detail" not in TableState.__dataclass_fields__


def test_probe_cache_keeps_copies_and_rechecks_plain_databases(monkeypatch):
    import mcpcluster_common.syncstate as ss
    c = ProbeCache(negative_ttl=60)
    a, b = object(), object()
    c.put(a, True)
    c.put(b, None)
    assert c.get(a) is True and c.get(b) is None and c.get(object()) is MISS
    t = ss.time.monotonic()
    monkeypatch.setattr(ss.time, "monotonic", lambda: t + 61)
    assert c.get(a) is True and c.get(b) is MISS


def test_guard_reports_real_tables_and_hides_the_bookkeeping():
    db = TenantSpec(mode="database", database="prd")
    out = admit('with c as (select 1) select * from c join Orders o on true join "S"."T" t on true', "select", db)
    assert out.tables == ((None, "orders"), ("S", "T"))
    out = admit("select * from orders join items using (id)", "select", TenantSpec(mode="schema", schema_name="Acme"))
    assert out.tables == (("Acme", "orders"), ("Acme", "items"))
    with pytest.raises(SqlRejected, match="_prd_sync is not accessible"):
        admit("select * from _prd_sync.tables", "select", db)


def test_shared_tables_show_only_the_share_not_counts():
    t = st(last_ok_at=None, rows_synced=300, source_estimate=1200)
    with pytest.raises(NotReady) as e:
        assess([t], None, NOW, counts=False)
    assert "(25%)" in str(e.value) and "1,200" not in str(e.value) and "300" not in str(e.value)
    assert summary(t, None, NOW, counts=False) == "loading (25%)"
