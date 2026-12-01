"""Scheduler: each configured engine runs every SYNC_INTERVAL_HOURS, one at a time, never two runs at once.

The start of a run is stored in the target before the source is touched, so a crash or container restart does not
trigger an early rerun against production. SIGUSR1 (`make sync-now`) runs both now; SIGTERM stops after the
current batch with the position saved.
"""

import argparse
import logging
import signal
import sys
import threading
from datetime import UTC, datetime, timedelta

from . import config
from .ch import ChSync
from .pg import PgSync, connect_target, ensure_reader, ensure_state
from .throttle import RunAborted, TableAborted, stop_event

log = logging.getLogger("prd_sync")
force = threading.Event()


def engines(cfg: config.Config) -> list[tuple[str, object]]:
    out = []
    if cfg.pg:
        out.append(("pg", PgSync(cfg.pg, cfg.limits)))
    if cfg.ch:
        out.append(("ch", ChSync(cfg.ch, cfg.limits)))
    return out


def prepare_reader(cfg: config.Config) -> None:
    """The MCP servers' read-only PostgreSQL login (ClickHouse's is declared in ch-replica's users.d)."""
    if not (cfg.pg and cfg.pg.reader_password):
        return
    try:
        with connect_target(cfg.pg.target_dsn) as dst:
            ensure_state(dst)
            ensure_reader(dst, cfg.pg.reader_password)
    except Exception as e:  # noqa: BLE001
        log.warning("pg: cannot set up the MCP reader login: %s", config.redact(str(e))[:300])


def run_engine(name: str, eng, interval: timedelta) -> str:
    eng.mark(started=True, status="running", interval=interval)
    try:
        result = eng.run()
    except (RunAborted, TableAborted) as e:
        result = f"aborted: {e}"
    except Exception as e:  # noqa: BLE001
        result = f"error: {config.redact(str(e))[:300]}"
    eng.mark(started=False, status=result.split(":")[0], detail=result)
    log.info("%s run: %s", name, result)
    return result


def due(eng, interval: timedelta) -> bool:
    last = eng.last_started()
    return last is None or datetime.now(UTC) - last >= interval


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="prd_sync")
    ap.add_argument("--once", action="store_true", help="run every configured engine now and exit")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not args.once:
        # before any wait: as PID 1 the process would otherwise ignore SIGTERM and `docker stop` would hang
        signal.signal(signal.SIGUSR1, lambda *_: force.set())
        signal.signal(signal.SIGTERM, lambda *_: (stop_event.set(), force.set()))
    try:
        cfg = config.load()
    except config.ConfigError as e:
        log.error("configuration: %s", e)
        if args.once:
            return 2
        stop_event.wait()  # idle instead of restarting in a loop; fix env/secrets/prd-sync.env and recreate
        return 2
    todo = engines(cfg)
    if not todo:
        log.warning("nothing to sync: set PG_SOURCE_DSN and/or CH_SOURCE_DSN in env/secrets/prd-sync.env")
        if not args.once:
            stop_event.wait()
        return 0
    prepare_reader(cfg)
    if args.once:
        results = [run_engine(n, e, timedelta(hours=cfg.interval_hours)) for n, e in todo]
        return 0 if all(r.startswith(("ok", "skipped")) for r in results) else 1

    interval = timedelta(hours=cfg.interval_hours)
    log.info("prd-sync: %s every %dh", ", ".join(n for n, _ in todo), cfg.interval_hours)
    while not stop_event.is_set():
        forced = force.is_set()
        force.clear()
        for name, eng in todo:
            if stop_event.is_set():
                break
            try:
                if forced or due(eng, interval):
                    run_engine(name, eng, interval)
            except Exception as e:  # target unreachable etc.: try again next tick  # noqa: BLE001
                log.warning("%s: %s", name, config.redact(str(e))[:300])
        force.wait(60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
