"""Run a one-pass worker forever (a systemd service) instead of from cron.

`run_loop(one_pass, poll=...)` calls `one_pass()` then sleeps `poll` seconds, for ever (or `passes` times in tests).
An error in one pass is logged by type only and the loop carries on: the next pass tries again, exactly as the
next cron run would have. The loop only decides WHEN a pass runs; every guard stays in the pass itself.

`file_lock(path)` is the non-blocking lock a pass takes so a manual run and the service never overlap.
"""

from __future__ import annotations

import fcntl
import logging
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)


@contextmanager
def file_lock(path: Path):
    """Yields True when this process holds the lock, False when another run holds it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def run_loop(one_pass: Callable[[], object], *, poll: float, name: str, sleep: Callable[[float], None] = time.sleep,
             passes: int | None = None) -> None:
    done = 0
    logger.info("%s loop started (poll %.0f s)", name, poll)
    while passes is None or done < passes:
        try:
            one_pass()
        except Exception as exc:  # noqa: BLE001 - one bad pass must not stop the service; type only
            logger.error("%s pass failed: %s", name, type(exc).__name__)
        done += 1
        if passes is None or done < passes:
            sleep(poll)
