"""A Band tool call is served only while its turn's prompt runs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from band.client.streaming import ControlMode
from band.core.exceptions import InputNotAccepted
from band.runtime.tools import BandTool
from band.testing import FakeAgentTools
from tests.adapters.audiences import ROOM_MEMBERS
from tests.adapters.hold import Hold
from tests.adapters.opencode.helpers import (
    BandMCPCalls,
    FakeOpencodeClient,
    HeldReplyTools,
    ImmediateClient,
    ObservedOpencodeAdapter,
    agent_input,
    deliver_followup,
    event_message_updated,
    event_session_idle,
    event_text_part,
    run_single_turn,
)
from tests.toolkit.tasks import background

LATE = {"content": "late", "mentions": ["@alice"]}


class TestCallOwnership:
    async def test_a_call_made_before_the_prompt_returns_is_served(
        self, make_adapter, tools, mcp_backend: BandMCPCalls
    ) -> None:
        adapter = make_adapter(ImmediateClient(mcp_backend))

        await run_single_turn(adapter, tools)

        assert [result.isError for result in mcp_backend.results] == [False]
        assert tools.chat == ["at once"]

    async def test_a_call_during_final_delivery_is_refused(
        self, make_adapter, mcp_backend: BandMCPCalls
    ) -> None:
        """The model has finished, so nothing it could still send is owed;
        the turn's own fallback reply goes out once."""
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [
                    event_message_updated("sess-1", "msg-1"),
                    event_text_part("sess-1", "msg-1", "the answer"),
                    event_session_idle("sess-1"),
                ]
            ]
        )
        adapter, tools = make_adapter(client), HeldReplyTools()
        async with background(run_single_turn(adapter, tools)) as turn:
            await tools.reply_entered.wait()
            late = await mcp_backend.call(BandTool.SEND_MESSAGE, LATE)
            tools.release.set()
            await turn

        assert late.isError
        assert tools.chat == ["the answer"]

    async def test_a_stopped_turns_call_is_refused_and_the_successors_served(
        self, make_adapter, tools, mcp_backend: BandMCPCalls
    ) -> None:
        prompted = Hold()
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [prompted.wait],
                [
                    mcp_backend.band_tool_call(
                        BandTool.SEND_MESSAGE,
                        {"content": "current", "mentions": ["@alice"]},
                    ),
                    event_session_idle("sess-2"),
                ],
            ]
        )
        adapter, successor = (
            make_adapter(client),
            FakeAgentTools(participants=ROOM_MEMBERS),
        )
        async with background(run_single_turn(adapter, tools)):
            async with prompted:
                await adapter.on_interrupt("room-1", ControlMode.STOP)
                late = await mcp_backend.call(BandTool.SEND_MESSAGE, LATE)
            await adapter.backend_turns.drain()
            with pytest.raises(InputNotAccepted) as refused:
                await adapter.on_event(agent_input("too early", successor))
            assert refused.value.ready is not None
            await client.push_event(event_session_idle("sess-1"))
            await refused.value.ready
        await deliver_followup(adapter, successor, content="next")

        assert late.isError
        assert (tools.chat, successor.chat) == ([], ["current"])

    @pytest.mark.parametrize(
        "stop",
        [
            lambda adapter: adapter.on_interrupt("room-1", ControlMode.STOP),
            lambda adapter: adapter.on_cleanup("room-1"),
        ],
        ids=["stopped", "left"],
    )
    async def test_a_stop_before_the_prompt_is_sent_sends_none(
        self,
        make_adapter,
        tools,
        stop: Callable[[ObservedOpencodeAdapter], Awaitable[object]],
    ) -> None:
        """The turn holds the room, and its prompt would start work that
        nothing owns any more."""
        client = FakeOpencodeClient()
        adapter = make_adapter(client)

        async def stop_once_registered() -> None:
            await adapter.watcher_started.wait()
            await stop(adapter)

        async with (
            background(stop_once_registered()) as stopping,
            background(run_single_turn(adapter, tools)) as turn,
        ):
            with pytest.raises(asyncio.CancelledError):
                await turn
            await stopping

        assert client.prompt_calls == []
