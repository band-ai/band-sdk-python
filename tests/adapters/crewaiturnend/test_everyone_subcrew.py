"""A real CrewAI Flow sub-crew sends using the selected room audience."""

from __future__ import annotations

from band.runtime.tools.types import BandTool
from band.testing.fake_tools import FakeAgentTools
from tests.adapters.crewaiturnend.kit import run_flow_turn, scripted_model
from tests.framework_conformance.turnprobes import ToolCall
from tests.testing.support import seeded_participant


class TestEveryoneSubCrew:
    async def test_subcrew_sends_once_and_confirms_its_message(self) -> None:
        tools = FakeAgentTools(
            agent_id="me",
            participants=[
                seeded_participant(who, handle=who) for who in ("me", "alice", "bob")
            ],
        )
        model = scripted_model(
            True,
            ToolCall(BandTool.SEND_MESSAGE, {"content": "briefing", "everyone": True}),
        )

        await run_flow_turn(model, tools)

        assert tools.messages_sent == [
            {
                "id": "msg-0",
                "content": "briefing",
                "mentions": [
                    {"id": "alice", "handle": "alice"},
                    {"id": "bob", "handle": "bob"},
                ],
            },
        ]
        [confirmation] = [
            item
            for item in tools.events_sent
            if item["content"].startswith("subcrew_sent:")
        ]
        assert any(
            value.get("final_message_id") == "msg-0"
            for value in confirmation["metadata"].values()
        )

    async def test_subcrew_message_failure_keeps_the_indeterminate_signal(self) -> None:
        tools = FakeAgentTools(
            agent_id="me",
            participants=[
                seeded_participant(who, handle=who) for who in ("me", "alice")
            ],
        )
        tools.send_message_error = TimeoutError("response lost")
        model = scripted_model(
            True,
            ToolCall(BandTool.SEND_MESSAGE, {"content": "briefing", "everyone": True}),
        )

        await run_flow_turn(model, tools, failure_policy="raise")

        assert tools.messages_sent == []
        event_contents = [item["content"] for item in tools.events_sent]
        [reservation] = [text for text in event_contents if text.startswith("reserve:")]
        assert f"indeterminate:{reservation.removeprefix('reserve:')}" in event_contents
        assert all(not text.startswith("subcrew_sent:") for text in event_contents)
