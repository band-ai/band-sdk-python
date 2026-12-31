"""Kit: hold a prompt's event callback inside its first event, then release it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from band.integrations.omp.rpc import OmpRpcClient
from band.integrations.omp.wire import OmpEvent
from tests.integrations.omp.rpc.events import EventRecorder
from tests.integrations.omp.rpc.processes import owned_rpc_process
from tests.integrations.omp.scenarios import PeerCommand


@dataclass(frozen=True)
class HeldPrompt:
    """A prompt whose event callback is held inside its first event."""

    running: asyncio.Task[None]
    process: asyncio.subprocess.Process
    observer: EventRecorder
    release: asyncio.Event
    stopped: asyncio.Event


@asynccontextmanager
async def held_event_prompt(client: OmpRpcClient) -> AsyncIterator[HeldPrompt]:
    observer = EventRecorder()
    entered = asyncio.Event()
    release = asyncio.Event()
    stopped = asyncio.Event()

    async def on_event(event: OmpEvent) -> None:
        entered.set()
        try:
            await release.wait()
        finally:
            stopped.set()
        await observer.on_event(event)

    running = asyncio.create_task(
        client.prompt(
            "first",
            on_event=on_event,
            on_tool=observer.on_tool,
            on_ui=observer.on_ui,
        )
    )
    try:
        await entered.wait()
        yield HeldPrompt(running, owned_rpc_process(client), observer, release, stopped)
    finally:
        running.cancel()
        release.set()
        await asyncio.gather(running, return_exceptions=True)


async def finish_held_prompt(client: OmpRpcClient, held: HeldPrompt) -> None:
    """Release the held callback and let the peer complete and settle the turn."""
    held.release.set()
    await client.request(PeerCommand.EVENT_RESULT)
    await held.running
