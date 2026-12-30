"""Leaving a room or shutting down while a stopped run may still work."""

from __future__ import annotations

import asyncio

import pytest

from band.core.exceptions import InputNotAccepted
from tests.adapters.letta.unconfirmed.kit import (
    AGENT_ID,
    StreamingMode,
    adapter_over_recording_server,
    cancelled,
    new_tools,
    refused_as_unavailable,
    running_turn,
    stop,
)
from tests.adapters.waiting import spin
from tests.framework_conformance.stopprobes import wait_until
from tests.framework_conformance.turnprobes import ROOM_ID, turn_input

MODE = StreamingMode.PER_ROOM
DELETED = f"delete agent {AGENT_ID}"


@pytest.mark.looptime
class TestLeaving:
    async def test_the_agent_is_deleted_only_once_its_run_ended(self) -> None:
        adapter, client = adapter_over_recording_server(
            MODE, delete_agents_on_cleanup=True
        )
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            await adapter.on_cleanup(ROOM_ID)
            assert client.journal == [MODE.sent, cancelled(1)]

            client.release.set()
            await wait_until(lambda: DELETED in client.journal)

        assert client.journal == [MODE.sent, cancelled(1), DELETED]

    async def test_a_rejoined_room_waits_until_the_old_agent_is_cleaned_up(
        self,
    ) -> None:
        adapter, client = adapter_over_recording_server(
            MODE, delete_agents_on_cleanup=True
        )
        client.delete_release.clear()
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            await adapter.on_cleanup(ROOM_ID)
            client.release.set()
            await wait_until(lambda: DELETED in client.journal)

            with pytest.raises(InputNotAccepted):
                await adapter.on_event(turn_input(new_tools()))
            client.delete_release.set()
            await wait_until(lambda: adapter.backend_turns.blocker(ROOM_ID) is None)

        assert client.journal == [MODE.sent, cancelled(1), DELETED]
        assert not adapter.backend_turns.unavailable(ROOM_ID)

    async def test_an_agent_whose_run_never_provably_ended_is_kept(self) -> None:
        adapter, client = adapter_over_recording_server(
            MODE, delete_agents_on_cleanup=True
        )
        client.version = "0.16.7"
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            await adapter.on_cleanup(ROOM_ID)
            client.release.set()
            await adapter.backend_turns.drain()
            await spin()

        await refused_as_unavailable(adapter)
        assert client.journal == [MODE.sent, cancelled(1)]

    async def test_shutdown_stops_waiting_and_leaves_the_room_closed(self) -> None:
        adapter, client = adapter_over_recording_server(MODE)
        before = asyncio.all_tasks()
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            await adapter.cleanup_all()

            await refused_as_unavailable(adapter)
        await wait_until(lambda: asyncio.all_tasks() <= before)

        assert client.runs["run-1"].closed
