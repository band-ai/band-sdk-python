"""The LangGraph bridge's platform send tool contract."""

from __future__ import annotations

from typing import Any

import pytest

from band.core.exceptions import BandToolError
from band.integrations.langgraph.langchain_tools import agent_tools_to_langchain
from tests.integrations.langgraph.tools import _mock_agent_tools


class TestLangGraphSendMessageTool:
    def _send_message_tool(self):
        tools = agent_tools_to_langchain(_mock_agent_tools())
        return next(tool for tool in tools if tool.name == "band_send_message")

    def test_send_message_schema_offers_either_audience(self) -> None:
        send_message = self._send_message_tool()

        schema = send_message.args_schema.model_json_schema()
        assert schema["required"] == ["content"]
        assert schema["properties"]["mentions"]["items"] == {"type": "string"}
        assert {
            branch["type"] for branch in schema["properties"]["everyone"]["anyOf"]
        } == {"boolean", "null"}

    @pytest.mark.parametrize("mode", [{}, {"everyone": False}, {"everyone": None}])
    @pytest.mark.asyncio
    async def test_valid_mentions_dispatch_to_agent_tools_boundary(
        self, mode: dict[str, Any]
    ) -> None:
        agent_tools = _mock_agent_tools()
        send_message = next(
            tool
            for tool in agent_tools_to_langchain(agent_tools)
            if tool.name == "band_send_message"
        )

        result = await send_message.ainvoke(
            {
                "content": "hello",
                "mentions": ["00000000-0000-0000-0000-000000000001"],
                **mode,
            }
        )

        assert result == {"ok": True}
        agent_tools.execute_tool_call.assert_awaited_once_with(
            "band_send_message",
            {"content": "hello", "mentions": ["00000000-0000-0000-0000-000000000001"]},
        )

    @pytest.mark.parametrize("mode", [{}, {"everyone": False}, {"everyone": None}])
    async def test_omitting_both_audiences_fails_before_dispatch(
        self, mode: dict[str, Any]
    ) -> None:
        agent_tools = _mock_agent_tools()
        send_message = next(
            tool
            for tool in agent_tools_to_langchain(agent_tools)
            if tool.name == "band_send_message"
        )

        result = await send_message.ainvoke({"content": "hello", **mode})

        assert "mentions" in result
        agent_tools.execute_tool_call.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_send_message_tool_surfaces_retryable_tool_errors(self) -> None:
        agent_tools = _mock_agent_tools()
        agent_tools.execute_tool_call.side_effect = BandToolError(
            "At least one mention is required. Available handles: ['@alice']"
        )
        send_message = next(
            tool
            for tool in agent_tools_to_langchain(agent_tools)
            if tool.name == "band_send_message"
        )

        result = await send_message.ainvoke({"content": "hello", "mentions": []})

        assert "At least one mention is required" in result
        assert "@alice" in result
