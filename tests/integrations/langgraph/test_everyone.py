"""The real LangGraph turn loop validates and dispatches audience choices."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage

from band.adapters.langgraph import LangGraphAdapter
from band.runtime.tools.types import BandTool
from tests.framework_conformance.turnprobes import (
    ROOM_ID,
    DispatchingFakeTools,
    turn_input,
)
from tests.integrations.langgraph.declinekit import (
    ScriptedModel,
    tool_response,
    tool_results,
)
from tests.testing.support import seeded_participant


class TestEveryoneThroughLangGraph:
    @pytest.mark.parametrize("flag", ["false", 1])
    async def test_invalid_raw_flag_is_refused_and_a_boolean_retry_can_reply(
        self, flag: str | int
    ) -> None:
        invalid = tool_response(
            BandTool.SEND_MESSAGE,
            arguments={"content": "briefing", "mentions": ["alice"], "everyone": flag},
        )
        valid = tool_response(
            BandTool.SEND_MESSAGE,
            arguments={"content": "briefing", "everyone": True},
            call_id="corrected",
        )
        model = ScriptedModel(
            messages=iter(
                [
                    AIMessage(content="", tool_calls=[invalid]),
                    AIMessage(content="", tool_calls=[valid]),
                    AIMessage(content=""),
                ]
            ),
            disable_streaming=True,
        )
        tools = DispatchingFakeTools(
            room_id=ROOM_ID,
            agent_id="me",
            participants=[
                seeded_participant(who, handle=who) for who in ("me", "alice", "bob")
            ],
        )
        adapter = LangGraphAdapter(llm=model)
        try:
            await adapter.on_started("Bot", "Bot")
            await adapter.on_event(turn_input(tools))
        finally:
            await adapter.cleanup_all()

        [(name, _, response, status)] = tool_results(model.inputs[1])
        assert name == BandTool.SEND_MESSAGE
        assert status == "error"
        assert "everyone: Input should be a valid boolean" in response
        assert tools.tool_calls == [
            {
                "tool_name": BandTool.SEND_MESSAGE,
                "arguments": {"content": "briefing", "mentions": [], "everyone": True},
            }
        ]
        assert tools.messages_sent == [
            {
                "id": "msg-0",
                "content": "briefing",
                "mentions": [
                    {"id": "alice", "handle": "alice"},
                    {"id": "bob", "handle": "bob"},
                ],
            }
        ]
        assert tools.turn.complete
