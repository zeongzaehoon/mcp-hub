"""`make sync-rebuild T=<schema.table|db.table> [E=pg|ch]`: drop one local copy and its state so the next run
loads it from scratch. For tables held back as `blocked` (a large table whose columns changed)."""

import sys

from . import config
from .ch import ChSync, connect
from .ch import forget as ch_forget
from .pg import connect_target
from .pg import forget as pg_forget


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2) or "." not in argv[0] or (len(argv) == 2 and argv[1] not in ("pg", "ch")):
        print("usage: python -m prd_sync.rebuild <schema.table> [pg|ch]", file=sys.stderr)
        return 2
    name, engine = argv[0], (argv[1] if len(argv) == 2 else None)
    cfg = config.load()
    done = False
    if cfg.pg and engine in (None, "pg"):
        with connect_target(cfg.pg.target_dsn) as dst:
            pg_forget(dst, name)
        done = True
    if cfg.ch and engine in (None, "ch"):
        dst = connect(cfg.ch.target_dsn, timeout_s=60)
        try:
            ChSync(cfg.ch, cfg.limits).ensure_state(dst)
            ch_forget(dst, cfg.ch.target_prefix, name)
        finally:
            dst.close()
        done = True
    print(f"{name}: local copy dropped; the next run (make sync-now) loads it again" if done else "no engine configured")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
