"""A turn ends on its own prompt's terminal event, not on another one's.

Event orders follow OpenCode 1.18.4: a failed prompt publishes an error and an
idle, then a second idle once its runner has cleaned up.
"""

from __future__ import annotations

import pytest

from band.client.streaming import ControlMode
from band.integrations.opencode.events import CONTEXT_OVERFLOW_ERROR
from band.runtime.tools import BandTool
from band.testing import FakeAgentTools, reported_failures
from tests.adapters.audiences import ROOM_MEMBERS
from tests.adapters.hold import Hold
from tests.adapters.opencode.activity.kit import publish_events
from tests.adapters.opencode.helpers import (
    BandMCPCalls,
    FakeOpencodeClient,
    RawOpencodeEvent,
    deliver_followup,
    event_message_updated,
    event_named_error,
    event_session_idle,
    event_text_part,
    event_user_message_updated,
    run_single_turn,
)
from tests.toolkit.tasks import background

IDLE = event_session_idle("sess-1")
ABORTED = event_named_error("sess-1", "MessageAbortedError")
OVERFLOW = event_named_error("sess-1", CONTEXT_OVERFLOW_ERROR)
REPLY = {"content": "served", "mentions": ["@alice"]}


class TestPromptEnding:
    async def test_the_last_prompts_trailing_idle_leaves_the_next_turn_running(
        self, make_adapter, tools, mcp_backend: BandMCPCalls
    ) -> None:
        """The stopped prompt's error reopens the room, and its trailing idle
        lands while the next turn is registering."""
        prompted = Hold()
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [IDLE],
                [prompted.wait],
                [mcp_backend.band_tool_attempt(BandTool.SEND_MESSAGE, REPLY), IDLE],
            ]
        )
        adapter = make_adapter(client)
        successor = FakeAgentTools(participants=ROOM_MEMBERS)
        await run_single_turn(adapter, tools)
        async with background(deliver_followup(adapter, tools, content="two")):
            async with prompted:
                await adapter.on_interrupt("room-1", ControlMode.STOP)
            await adapter.backend_turns.drain()
            await publish_events(client, ABORTED)
        adapter.watcher_started.clear()
        await client.push_event(adapter.watcher_started.wait)
        await client.push_event(IDLE)

        await deliver_followup(adapter, successor, content="three")

        assert len(client.prompt_calls) == 3
        assert successor.chat == ["served"]

    async def test_a_prompt_compacted_after_an_overflow_keeps_its_turn(
        self, make_adapter, tools, mcp_backend: BandMCPCalls
    ) -> None:
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [
                    OVERFLOW,
                    event_user_message_updated("sess-1", "continue"),
                    event_message_updated("sess-1", "msg-1", parent_id="continue"),
                    mcp_backend.band_tool_attempt(BandTool.SEND_MESSAGE, REPLY),
                    IDLE,
                ]
            ]
        )

        await run_single_turn(make_adapter(client), tools)

        assert tools.chat == ["served"]
        assert reported_failures(tools) == []

    async def test_an_overflow_that_is_not_compacted_fails_the_turn(
        self, make_adapter, tools
    ) -> None:
        client = FakeOpencodeClient(prompt_event_sequences=[[OVERFLOW, IDLE]])

        await run_single_turn(make_adapter(client), tools)

        assert len(reported_failures(tools)) == 1

    @pytest.mark.parametrize(
        "error", [[OVERFLOW], []], ids=["overflowed", "near-limit"]
    )
    async def test_a_compaction_summary_is_not_part_of_the_reply(
        self, make_adapter, tools, error: list[RawOpencodeEvent]
    ) -> None:
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [
                    *error,
                    event_user_message_updated("sess-1", "compact"),
                    event_message_updated(
                        "sess-1", "summary", parent_id="compact", summary=True
                    ),
                    event_text_part("sess-1", "summary", "internal summary"),
                    event_user_message_updated("sess-1", "continue"),
                    event_message_updated("sess-1", "msg-1", parent_id="continue"),
                    event_text_part("sess-1", "msg-1", "the answer"),
                    IDLE,
                ]
            ]
        )

        await run_single_turn(make_adapter(client), tools)

        assert tools.chat == ["the answer"]

    async def test_an_idle_before_opencode_takes_the_prompt_is_not_its_end(
        self, make_adapter, tools, mcp_backend: BandMCPCalls
    ) -> None:
        """The last prompt's trailing idle lands after this one was sent and
        before OpenCode announces it."""
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [mcp_backend.band_tool_attempt(BandTool.SEND_MESSAGE, REPLY), IDLE]
            ]
        )
        client.events_before_prompt.append(IDLE)

        await run_single_turn(make_adapter(client), tools)

        assert tools.chat == ["served"]
