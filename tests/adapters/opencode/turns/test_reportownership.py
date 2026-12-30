"""A tool report belongs to the turn whose prompt its message answers."""

from __future__ import annotations

import json

from band.core.types import Emit, MessageType
from band.testing import FakeAgentTools, events_of_type
from tests.adapters.audiences import ROOM_MEMBERS
from tests.adapters.opencode.activity.kit import publish_events
from tests.adapters.opencode.helpers import (
    THIS_PROMPT,
    FakeOpencodeClient,
    RawOpencodeEvent,
    deliver_followup,
    event_message_updated,
    event_session_idle,
    event_text_part,
    event_tool_part,
    event_user_message_updated,
    run_single_turn,
)

IDLE = event_session_idle("sess-1")


def tool_part(message_id: str, status: str, *, output: str = "ok") -> RawOpencodeEvent:
    """One frame of the ``call-1`` bash call, whose id every turn reuses."""
    return event_tool_part(
        "sess-1",
        message_id,
        tool="bash",
        call_id="call-1",
        status=status,
        input_data={"command": message_id},
        output=output,
        part_id=f"part-{message_id}",
    )


def answers(message_id: str) -> RawOpencodeEvent:
    return event_message_updated("sess-1", message_id, parent_id=THIS_PROMPT)


def reported(tools: FakeAgentTools) -> list[tuple[str, object]]:
    """Each report, as its type and the arguments or output it carries."""
    contents = [
        (kind, json.loads(event["content"]))
        for kind in (MessageType.TOOL_CALL, MessageType.TOOL_RESULT)
        for event in events_of_type(tools, kind)
    ]
    return [(kind, body.get("args", body.get("output"))) for kind, body in contents]


class TestReportOwnership:
    async def test_a_report_ahead_of_its_message_waits_for_it(
        self, make_adapter, tools
    ) -> None:
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [
                    tool_part("msg-1", "running"),
                    tool_part("msg-1", "completed"),
                    answers("msg-1"),
                    IDLE,
                ]
            ]
        )
        await run_single_turn(make_adapter(client, emit=Emit.TOOL_CALLS), tools)

        assert reported(tools) == [
            (MessageType.TOOL_CALL, {"command": "msg-1"}),
            (MessageType.TOOL_RESULT, "ok"),
        ]

    async def test_a_late_result_is_not_charged_to_the_next_turn(
        self, make_adapter, tools
    ) -> None:
        """Both turns' calls share a native id. The first turn's result arrives
        during the second: it is dropped there, and leaves that turn's own
        pair of reports intact."""
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [answers("msg-1"), tool_part("msg-1", "running"), IDLE],
                [
                    tool_part("msg-1", "completed", output="late"),
                    answers("msg-2"),
                    tool_part("msg-2", "running"),
                    tool_part("msg-2", "completed", output="current"),
                    IDLE,
                ],
            ]
        )
        adapter = make_adapter(client, emit=Emit.TOOL_CALLS)
        second = FakeAgentTools(participants=ROOM_MEMBERS)

        await run_single_turn(adapter, tools)
        await deliver_followup(adapter, second, content="next")

        assert reported(tools) == [(MessageType.TOOL_CALL, {"command": "msg-1"})]
        assert reported(second) == [
            (MessageType.TOOL_CALL, {"command": "msg-2"}),
            (MessageType.TOOL_RESULT, "current"),
        ]

    async def test_work_that_outlives_its_turn_is_not_the_next_turns(
        self, make_adapter, tools
    ) -> None:
        """OpenCode adds a user message after the turn ended, and announces it
        again while the next turn runs."""
        leftover = event_user_message_updated("sess-1", "leftover")
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [IDLE],
                [
                    leftover,
                    event_message_updated("sess-1", "msg-1", parent_id="leftover"),
                    tool_part("msg-1", "completed"),
                    IDLE,
                ],
            ]
        )
        adapter = make_adapter(client, emit=Emit.TOOL_CALLS)
        second = FakeAgentTools(participants=ROOM_MEMBERS)

        await run_single_turn(adapter, tools)
        await publish_events(client, leftover)
        await deliver_followup(adapter, second, content="next")

        assert reported(second) == []

    async def test_a_late_message_of_a_finished_prompt_adds_no_text_to_the_next_reply(
        self, make_adapter, tools
    ) -> None:
        first = [answers("msg-0"), event_text_part("sess-1", "msg-0", "first"), IDLE]
        client = FakeOpencodeClient(prompt_event_sequences=[first])
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)
        first_prompt = client.prompt_calls[0]["message_id"]
        client._prompt_event_sequences = [
            [
                event_message_updated("sess-1", "msg-1", parent_id=first_prompt),
                event_text_part("sess-1", "msg-1", "stale"),
                answers("msg-2"),
                event_text_part("sess-1", "msg-2", "current"),
                IDLE,
            ]
        ]
        second = FakeAgentTools(participants=ROOM_MEMBERS)
        await deliver_followup(adapter, second, content="next")

        assert second.chat == ["current"]

    async def test_a_compaction_continuation_is_still_reported(
        self, make_adapter, tools
    ) -> None:
        """OpenCode continues a compacted turn under a user message it adds."""
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [
                    event_user_message_updated("sess-1", "continue"),
                    event_message_updated("sess-1", "msg-1", parent_id="continue"),
                    tool_part("msg-1", "completed"),
                    IDLE,
                ]
            ]
        )
        await run_single_turn(make_adapter(client, emit=Emit.TOOL_CALLS), tools)

        assert [kind for kind, _ in reported(tools)] == [
            MessageType.TOOL_CALL,
            MessageType.TOOL_RESULT,
        ]
