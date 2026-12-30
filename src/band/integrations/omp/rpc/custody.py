"""Signal retained process identities without reviving expired PID records."""

from __future__ import annotations

import logging
import time
from collections.abc import Collection

import psutil

logger = logging.getLogger(__name__)

EXIT_POLL_INTERVAL_S = 0.01


def process_is_alive(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def kill_retained_process(process: psutil.Process) -> None:
    """Signal only a still-live retained process identity."""
    # A confirmed-dead psutil record no longer rechecks PID identity.
    if process_is_alive(process):
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            # Windows denies access to a process that is already exiting. One that
            # stays alive is reported by the wait that follows.
            logger.debug("Access denied killing OMP process %s", process.pid)


def wait_for_exit(
    processes: Collection[psutil.Process], timeout: float
) -> list[psutil.Process]:
    """Wait for the processes to exit and return those still alive.

    ``psutil.wait_procs`` raises when Windows denies access to an exiting process.
    """
    deadline = time.monotonic() + timeout
    while alive := [process for process in processes if process_is_alive(process)]:
        if time.monotonic() >= deadline:
            break
        time.sleep(EXIT_POLL_INTERVAL_S)
    return alive
