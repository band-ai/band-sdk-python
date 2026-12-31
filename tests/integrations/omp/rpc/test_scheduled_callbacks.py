"""Native cancellation retires callbacks queued behind another mailbox job."""

from __future__ import annotations

import asyncio
import gc
from collections.abc import Awaitable, Callable

import pytest

from band.integrations.omp.wire import (
    OmpHostToolCall,
    OmpToolResult,
    OmpUIRequest,
    OmpUIResponse,
)
from band.runtime.mailbox import RoomMailbox
from tests.integrations.omp.peers.base import COMPLETE
from tests.integrations.omp.peers.callbacks import HOST_CANCELLED_ID, UI_CANCELLED_ID
from tests.integrations.omp.rpc.events import EventRecorder, follow_up_texts
from tests.integrations.omp.rpc.spawn import ClientFactory
from tests.integrations.omp.rpc.wirelog import checkpoint_frames
from tests.integrations.omp.scenarios import PeerScenario

ROOM = "scheduled-callbacks"


class TestScheduledCallbacks:
    @pytest.mark.parametrize(
        ("kind", "target"), [("host", HOST_CANCELLED_ID), ("ui", UI_CANCELLED_ID)]
    )
    async def test_cancellation_before_execution_releases_the_callback(
        self,
        client_factory: ClientFactory,
        callback_warnings: pytest.WarningsRecorder,
        kind: str,
        target: str,
    ) -> None:
        client = await client_factory(PeerScenario(f"{kind}-cancel"))
        mailbox = RoomMailbox()
        entered, queued, release = (asyncio.Event() for _ in range(3))

        async def hold() -> None:
            entered.set()
            await release.wait()

        async def schedule(run: Callable[[], Awaitable[None]]) -> None:
            queued.set()
            await mailbox.ask(ROOM, run)

        async def on_tool(call: OmpHostToolCall) -> OmpToolResult:
            pytest.fail("A cancelled queued host tool must not execute")

        async def on_ui(request: OmpUIRequest) -> OmpUIResponse:
            pytest.fail("A cancelled queued UI request must not execute")

        client.schedule_callback = schedule
        observer = EventRecorder()
        held = asyncio.create_task(mailbox.ask(ROOM, hold))
        await entered.wait()
        running = asyncio.create_task(
            client.prompt(
                "first", on_event=observer.on_event, on_tool=on_tool, on_ui=on_ui
            )
        )
        try:
            await queued.wait()
            await client.request(f"cancel-{kind}")
            await running
            release.set()
            await held
            frames = await checkpoint_frames(client)
            assert not any(frame.get("id") == target for frame in frames)
            assert await follow_up_texts(client) == [COMPLETE]
            gc.collect()
            assert not callback_warnings
        finally:
            release.set()
            running.cancel()
            await asyncio.gather(held, running, return_exceptions=True)
            await mailbox.close(ROOM)
