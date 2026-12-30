"""A turn's tool reports survive events the stream lost while disconnected."""

from __future__ import annotations

import httpx
import pytest

from band.core.types import Emit, MessageType
from band.testing import FakeAgentTools, events_of_type
from tests.adapters.opencode.helpers import (
    ObservedOpencodeAdapter,
    RawOpencodeEvent,
    event_message_updated,
    event_session_idle,
    event_text_part,
    event_tool_part,
)
from tests.adapters.opencode.resume.kit import room_tools
from tests.adapters.opencode.stopconfirmation.peer import OpencodePeer, turn
from tests.toolkit.tasks import background

SESSION = "session-1"
BUSY = httpx.Response(200, json={SESSION: {"type": "busy"}})


def completed_tool(message_id: str) -> RawOpencodeEvent:
    return event_tool_part(
        SESSION,
        message_id,
        tool="bash",
        call_id="call-1",
        status="completed",
        input_data={"command": "ls"},
    )


def reports(tools: FakeAgentTools) -> list[int]:
    return [
        len(events_of_type(tools, kind))
        for kind in (MessageType.TOOL_CALL, MessageType.TOOL_RESULT)
    ]


class TestReconnectReports:
    @pytest.fixture
    def emit(self) -> frozenset[Emit]:
        return frozenset({Emit.TOOL_CALLS})

    async def test_a_continuation_whose_user_message_was_lost_is_reported(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        """OpenCode compacted the prompt while the stream was down, so the
        user message its later answers name never arrives."""
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as running:
            async with peer.first_prompt:
                peer.status = BUSY
            await peer.events.disconnect().wait()
            for event in (
                event_message_updated(SESSION, "msg-1", parent_id="continue"),
                completed_tool("msg-1"),
                event_text_part(SESSION, "msg-1", "done"),
                event_session_idle(SESSION),
            ):
                await peer.events.enqueue(event).wait()
            await running

        assert reports(tools) == [1, 1]

    async def test_reports_waiting_for_a_lost_message_are_claimed_by_recovery(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        """One gap loses the message a tool part belongs to, and a second one
        its later updates and the idle, so only stored state names it."""
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as running:
            async with peer.first_prompt:
                peer.status = BUSY
            await peer.events.disconnect().wait()
            prompt = peer.prompt_ids[0]
            final = peer.reply(prompt, "done")
            await peer.events.enqueue(completed_tool(final["info"]["id"])).wait()
            peer.status = httpx.Response(200, json={})
            peer.history = [peer.prompt(), final]
            await peer.events.disconnect().wait()
            await running

        assert tools.chat == ["done"]
        assert reports(tools) == [1, 1]
