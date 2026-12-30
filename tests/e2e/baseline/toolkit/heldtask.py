"""Hold the answer to a running agent's first real task-board create."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from band.platform.link import BandLink
from tests.e2e.baseline.toolkit.activity import ActivityCapture
from tests.e2e.baseline.toolkit.resultexchange import (
    ExchangeWork,
    release_all,
    wait_for,
)

BARRIER = "task create barrier"


class HeldTaskCreate:
    """Create every task for real, keeping the first one's answer in flight.

    ``ids`` maps each subject to the ids the platform minted for it, which a
    model can only learn from the tool's result.
    """

    def __init__(self, *, deadline_s: float) -> None:
        self.deadline_s = deadline_s
        self.first = ExchangeWork()
        self.ids: dict[str, list[str]] = {}

    def link(self, capture: ActivityCapture) -> Callable[..., BandLink]:
        """A link factory whose first task create waits at the gate."""

        def build(**kwargs: Any) -> BandLink:
            link = capture.link(**kwargs)
            tasks = link.rest.agent_api_chat_tasks
            tasks.create_chat_task = self._held(tasks.create_chat_task)
            return link

        return build

    def _held(
        self, create: Callable[..., Awaitable[Any]]
    ) -> Callable[..., Awaitable[Any]]:
        async def held(*args: Any, subject: str, **kwargs: Any) -> Any:
            response = await create(*args, subject=subject, **kwargs)
            self.ids.setdefault(subject, []).append(str(response.data.id))
            if not self.first.entered.is_set():
                self.first.entered.set()
                try:
                    await self.first.release.wait()
                finally:
                    self.first.settled.set()
            return response

        return held

    async def wait(self, event: asyncio.Event, *, phase: str) -> None:
        await wait_for(event, deadline_s=self.deadline_s, barrier=f"{BARRIER}: {phase}")

    @asynccontextmanager
    async def releasing_on_exit(self) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await release_all(
                (self.first,), deadline_s=self.deadline_s, barrier=BARRIER
            )
