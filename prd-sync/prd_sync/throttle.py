"""Pacing shared by both engines: adaptive batch size, a pause after every batch, and a per-table timeout budget
(a new Throttle per table, so one slow table cannot starve the tables after it)."""

import logging
import threading
import time
from contextlib import contextmanager

from .config import Limits

log = logging.getLogger("prd_sync")

# set by SIGTERM: finish the current batch, store the position, stop
stop_event = threading.Event()


class RunAborted(Exception):
    """A stop was requested or the source became busy: end the run here (positions are saved)."""


class TableAborted(Exception):
    """This table keeps timing out (or cannot be read cheaply): give up on it for this run, go on with the next."""


class Throttle:
    def __init__(self, limits: Limits, *, is_timeout) -> None:
        self.limits = limits
        self.rows = limits.batch_rows
        self.timeouts = 0
        self._is_timeout = is_timeout

    @contextmanager
    def batch(self):
        """One source statement. Slow -> smaller next batch; timeout -> halve and maybe abort; always pause."""
        if stop_event.is_set():
            raise RunAborted("stop requested")
        t0 = time.monotonic()
        try:
            yield
        except Exception as e:
            if not self._is_timeout(e):
                raise
            self.timeouts += 1
            self.rows = max(1, self.rows // 2)
            log.warning("source statement timed out (%d/%d), batch now %d rows",
                        self.timeouts, self.limits.max_timeouts, self.rows)
            if self.timeouts >= self.limits.max_timeouts:
                raise TableAborted(f"{self.timeouts} statement timeouts") from e
            self._pause(time.monotonic() - t0)
            raise Retry() from e
        took = time.monotonic() - t0
        if took > self.limits.statement_timeout_s / 2:
            self.rows = max(1, self.rows // 2)
        elif took < self.limits.statement_timeout_s / 10 and self.rows < self.limits.batch_rows:
            self.rows = min(self.limits.batch_rows, self.rows * 2)
        self._pause(took)

    def _pause(self, took: float) -> None:
        stop_event.wait(took * self.limits.pause_ratio)


class Retry(Exception):
    """The batch timed out but the budget is not spent: the caller repeats it with the smaller size."""
