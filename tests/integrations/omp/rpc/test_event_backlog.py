"""An undelivered message snapshot is replaced even while its consumer is idle."""

from __future__ import annotations

import asyncio

from band.integrations.omp.rpc.backlog import EventBacklog
from band.integrations.omp.wire import (
    OMP_ASSISTANT_ROLE,
    OmpEvent,
    OmpEventType,
    OmpMessage,
)


def snapshot(text: str) -> OmpEvent:
    return OmpEvent(
        type=OmpEventType.MESSAGE_UPDATE,
        message=OmpMessage(role=OMP_ASSISTANT_ROLE, content=text),
    )


class TestEventBacklog:
    async def test_waiting_consumer_receives_only_the_newest_snapshot(self) -> None:
        backlog = EventBacklog(limit=2)
        consumer = asyncio.create_task(backlog.get())
        # One yield parks the consumer in get() before anything is admitted.
        await asyncio.sleep(0)
        newest = snapshot("second")

        assert backlog.admit(snapshot("first"))
        assert backlog.admit(newest)

        async with asyncio.timeout(1):
            assert await consumer is newest
            backlog.task_done()
            await backlog.join()
