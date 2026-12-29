"""Waiting for an observed state on the loop's clock."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from band.runtime.execution import ExecutionContext
from tests.runtime.helpers import WAIT_SECONDS


async def wait_for_condition(
    predicate, *, timeout: float = 1.0, interval: float = 0.01
) -> None:
    """Wait until a predicate becomes true, failing fast on timeout."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            pytest.fail("Timed out waiting for condition")
        await asyncio.sleep(interval)


class Waiting:
    """What a test waits on in a started room, on the loop's clock."""

    @staticmethod
    async def until(condition: Callable[[], bool]) -> None:
        await wait_for_condition(condition, timeout=WAIT_SECONDS)

    @staticmethod
    async def suspended(ctx: ExecutionContext) -> None:
        """Wait for the consumer to finish its pass and suspend or exit."""
        while True:
            wait = ctx.scheduler.queue_wait
            # An expiring wait still owes its reconciliation pass.
            if ctx.scheduler.current_pass is None and (
                not ctx.is_running
                or (
                    wait is not None
                    and not wait.expired()
                    and ctx.scheduler.queue.empty()
                )
            ):
                return
            await asyncio.sleep(0)
