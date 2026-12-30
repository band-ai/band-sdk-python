"""Bounded backlog of native OMP events awaiting the prompt's event callback."""

from __future__ import annotations

import asyncio
from collections import deque

from band.integrations.omp.wire import OmpEvent, OmpEventType


class EventBacklog:
    """Queue events in arrival order, keeping one undelivered message snapshot.

    OMP streams a ``message_update`` per token, each carrying the whole
    in-progress message. While the callback is busy (posting to the platform),
    an undelivered update is superseded by the next one, so a fast stream
    occupies one slot instead of exhausting the bound. The callback receives
    the latest snapshot; the per-token deltas of superseded updates are not
    delivered. Any other event ends the run, so snapshots never move across it.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._events: deque[OmpEvent] = deque()
        self._arrived = asyncio.Event()
        self._unfinished = 0
        self._drained = asyncio.Event()
        self._drained.set()

    def admit(self, event: OmpEvent) -> bool:
        """Queue ``event`` without waiting; return ``False`` when the bound is reached."""
        if self._supersedes_newest(event):
            self._events[-1] = event
            return True
        if len(self._events) >= self._limit:
            return False
        self._events.append(event)
        self._unfinished += 1
        self._drained.clear()
        self._arrived.set()
        return True

    async def get(self) -> OmpEvent:
        while not self._events:
            self._arrived.clear()
            await self._arrived.wait()
        return self._events.popleft()

    def task_done(self) -> None:
        self._unfinished -= 1
        if self._unfinished == 0:
            self._drained.set()

    async def join(self) -> None:
        """Wait until every admitted event has been delivered."""
        await self._drained.wait()

    def _supersedes_newest(self, event: OmpEvent) -> bool:
        return (
            event.type == OmpEventType.MESSAGE_UPDATE
            and bool(self._events)
            and self._events[-1].type == OmpEventType.MESSAGE_UPDATE
        )
