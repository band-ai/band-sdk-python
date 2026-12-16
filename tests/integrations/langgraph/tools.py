"""Doubles for the AgentTools boundary exercised by LangGraph tool tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock


def _mock_agent_tools() -> MagicMock:
    tools = MagicMock()
    tools.execute_tool_call = AsyncMock(return_value={"ok": True})
    return tools
