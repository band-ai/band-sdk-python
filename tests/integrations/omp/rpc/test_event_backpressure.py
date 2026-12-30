"""Callback overload coalesces snapshots or fails closed without blocking control."""

from __future__ import annotations

import asyncio
import logging

import pytest

from band.integrations.omp.rpc import OmpProcessError, OmpRpcClient
from band.integrations.omp.rpc.errors import BACKLOG_EXCEEDED
from band.integrations.omp.rpc.prompt import EVENT_BACKLOG_LIMIT
from band.integrations.omp.wire import (
    OmpEvent,
    OmpEventType,
    OmpUIRequest,
    OmpUIResponse,
)
from tests.integrations.omp.frames import UI_APPROVE
from tests.integrations.omp.peers.base import COMPLETE
from tests.integrations.omp.peers.callbacks import burst_call_id
from tests.integrations.omp.rpc.events import EventRecorder, follow_up_texts
from tests.integrations.omp.rpc.heldevents import (
    HeldPrompt,
    finish_held_prompt,
    held_event_prompt,
)
from tests.integrations.omp.rpc.processes import owned_rpc_process
from tests.integrations.omp.rpc.spawn import ClientFactory
from tests.integrations.omp.scenarios import PeerCommand, PeerScenario


async def overflow_reaps_and_restarts(
    client: OmpRpcClient, held: HeldPrompt, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="band.integrations.omp.rpc.client"):
        burst = asyncio.create_task(
            client.request(PeerCommand.EVENT_BURST, count=EVENT_BACKLOG_LIMIT + 1)
        )
        try:
            with pytest.raises(OmpProcessError, match=BACKLOG_EXCEEDED):
                await held.running
            with pytest.raises(OmpProcessError, match=BACKLOG_EXCEEDED):
                await burst
        finally:
            burst.cancel()
            await asyncio.gather(burst, return_exceptions=True)
    assert any(
        record.levelno == logging.ERROR and BACKLOG_EXCEEDED in record.getMessage()
        for record in caplog.records
    )
    assert held.stopped.is_set()
    assert held.process.returncode is not None
    await client.start()
    assert await follow_up_texts(client) == [COMPLETE]
    assert owned_rpc_process(client) is not held.process


class TestEventBackpressure:
    async def test_full_backlog_keeps_reentrant_control_live_and_preserves_event_order(
        self, client_factory: ClientFactory
    ) -> None:
        client = await client_factory(PeerScenario.EVENT_BACKPRESSURE)
        process = owned_rpc_process(client)
        observer = EventRecorder()
        entered = asyncio.Event()
        release = asyncio.Event()
        delivered = asyncio.Event()
        burst_ids = [burst_call_id(number) for number in range(EVENT_BACKLOG_LIMIT)]
        last_burst = burst_ids[-1]

        async def on_event(event: OmpEvent) -> None:
            match event.type:
                case OmpEventType.AGENT_START:
                    entered.set()
                    await release.wait()
            await observer.on_event(event)
            if event.toolCallId == last_burst:
                delivered.set()

        async def on_ui(request: OmpUIRequest) -> OmpUIResponse:
            await client.request(PeerCommand.CHECKPOINT)
            return OmpUIResponse(value=UI_APPROVE)

        running = asyncio.create_task(
            client.prompt(
                "first",
                on_event=on_event,
                on_tool=observer.on_tool,
                on_ui=on_ui,
            )
        )
        try:
            async with asyncio.timeout(8):
                await entered.wait()
                await client.request(PeerCommand.EVENT_BURST, count=EVENT_BACKLOG_LIMIT)
                assert await client.request(PeerCommand.EVENT_UI) == {
                    "value": UI_APPROVE
                }
                assert observer.events == []
                assert not running.done()
                assert process.returncode is None

                release.set()
                await delivered.wait()
                await client.request(PeerCommand.EVENT_RESULT)
                await running

            assert observer.outline == [
                OmpEventType.AGENT_START,
                *([OmpEventType.TOOL_UPDATE] * EVENT_BACKLOG_LIMIT),
                OmpEventType.MESSAGE_END,
                OmpEventType.AGENT_END,
            ]
            assert observer.tool_update_ids == burst_ids
            assert observer.assistant_texts == [COMPLETE]
            assert await follow_up_texts(client) == [COMPLETE]
            assert owned_rpc_process(client) is process
            assert process.returncode is None
        finally:
            running.cancel()
            release.set()
            await asyncio.gather(running, return_exceptions=True)

    async def test_streamed_message_overload_delivers_only_the_latest_snapshot(
        self, client_factory: ClientFactory
    ) -> None:
        client = await client_factory(PeerScenario.EVENT_BACKPRESSURE)
        snapshots = EVENT_BACKLOG_LIMIT * 2
        async with asyncio.timeout(8), held_event_prompt(client) as held:
            await client.request(PeerCommand.MESSAGE_BURST, count=snapshots)
            await finish_held_prompt(client, held)

        assert held.observer.outline == [
            OmpEventType.AGENT_START,
            OmpEventType.MESSAGE_UPDATE,
            OmpEventType.MESSAGE_END,
            OmpEventType.AGENT_END,
        ]
        assert held.observer.message_snapshots == [str(snapshots - 1)]
        assert await follow_up_texts(client) == [COMPLETE]
        assert owned_rpc_process(client) is held.process

    async def test_snapshots_never_coalesce_across_another_event(
        self, client_factory: ClientFactory
    ) -> None:
        client = await client_factory(PeerScenario.EVENT_BACKPRESSURE)
        async with asyncio.timeout(8), held_event_prompt(client) as held:
            await client.request(PeerCommand.MESSAGE_BURST, count=2)
            await client.request(PeerCommand.EVENT_BURST, count=1)
            await client.request(PeerCommand.MESSAGE_BURST, count=2)
            await finish_held_prompt(client, held)

        assert held.observer.outline == [
            OmpEventType.AGENT_START,
            OmpEventType.MESSAGE_UPDATE,
            OmpEventType.TOOL_UPDATE,
            OmpEventType.MESSAGE_UPDATE,
            OmpEventType.MESSAGE_END,
            OmpEventType.AGENT_END,
        ]
        assert held.observer.message_snapshots == ["1", "3"]

    async def test_overload_before_result_fails_closed_and_restarts(
        self, client_factory: ClientFactory, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = await client_factory(PeerScenario.EVENT_BACKPRESSURE)
        async with asyncio.timeout(8), held_event_prompt(client) as held:
            await overflow_reaps_and_restarts(client, held, caplog)

    async def test_overload_after_settlement_fails_closed_and_restarts(
        self, client_factory: ClientFactory, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = await client_factory(PeerScenario.EVENT_BACKPRESSURE)
        async with asyncio.timeout(8), held_event_prompt(client) as held:
            await client.request(PeerCommand.EVENT_RESULT)
            await overflow_reaps_and_restarts(client, held, caplog)
