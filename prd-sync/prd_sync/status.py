"""`make sync-status`: what each local copy holds and when the next run is due (read from the copies only)."""

import sys
from datetime import UTC, datetime, timedelta

from . import config
from .ch import ChSync, connect
from .pg import STATE_SCHEMA, connect_target


def _ago(t: datetime | None) -> str:
    if t is None:
        return "never"
    s = int((datetime.now(UTC) - t).total_seconds())
    return f"{s // 3600}h{s % 3600 // 60:02d}m ago"


def _progress(synced: int, estimate: int | None, complete: bool, status: str = "") -> str:
    if status == "skipped":
        return "-"
    if complete:
        return "complete"
    if not estimate:
        return "loading"
    return f"loading {min(99, synced * 100 // estimate)}%"


def main() -> int:
    cfg = config.load()
    interval = timedelta(hours=cfg.interval_hours)
    if not (cfg.pg or cfg.ch):
        print("no source configured (env/secrets/prd-sync.env)")
        return 0
    if cfg.pg:
        with connect_target(cfg.pg.target_dsn) as dst:
            run = dst.execute(f"SELECT started_at, finished_at, detail FROM {STATE_SCHEMA}.runs WHERE engine = 'pg'"
                              ).fetchone() if dst.execute(f"SELECT to_regclass('{STATE_SCHEMA}.runs')").fetchone()[0] \
                else None
            print("== postgres")
            if run:
                print(f"last run started {_ago(run[0])}: {run[2] or 'running'}; next due {_due(run[0], interval)}")
                for name, mode, status, ok, synced, est, detail in dst.execute(
                        f"SELECT name, mode, status, last_ok_at, rows_synced, source_estimate, detail"
                        f" FROM {STATE_SCHEMA}.tables ORDER BY name"):
                    print(f"  {name:40} {mode:11} {status:8} {_progress(synced, est, ok is not None, status):12} "
                          f"ok {_ago(ok):12} {detail or ''}")
            else:
                print("no run yet")
    if cfg.ch:
        eng = ChSync(cfg.ch, cfg.limits)
        dst = connect(cfg.ch.target_dsn, timeout_s=30)
        try:
            eng.ensure_state(dst)
            print("== clickhouse")
            started = eng.last_started()
            if started:
                print(f"last run started {_ago(started)}; next due {_due(started, interval)}")
                for name, mode, status, ok, synced, est, detail in dst.query(
                        "SELECT name, mode, status, toUnixTimestamp64Micro(last_ok_at), rows_synced, source_estimate,"
                        f" detail FROM {eng.state_db}.tables FINAL ORDER BY name").result_rows:
                    okt = None if ok is None else datetime.fromtimestamp(ok / 1e6, UTC)
                    print(f"  {name:40} {mode:11} {status:8} {_progress(synced, est, okt is not None, status):12} "
                          f"ok {_ago(okt):12} {detail or ''}")
            else:
                print("no run yet")
        finally:
            dst.close()
    return 0


def _due(started: datetime, interval: timedelta) -> str:
    left = started + interval - datetime.now(UTC)
    return "now" if left.total_seconds() <= 0 else f"in {int(left.total_seconds()) // 3600}h{int(left.total_seconds()) % 3600 // 60:02d}m"


if __name__ == "__main__":
    sys.exit(main())
