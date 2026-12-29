"""The Band MCP tool names Claude sees."""

from __future__ import annotations

from band.runtime.tools import (
    ALL_TOOL_NAMES,
    BASE_TOOL_NAMES,
    MEMORY_TOOL_NAMES,
    TASK_TOOL_NAMES,
    mcp_tool_names,
)

# Tool names as constants (MCP naming convention: mcp__{server}__{tool})
# Derived from TOOL_MODELS — single source of truth
BAND_BASE_TOOLS: list[str] = mcp_tool_names(BASE_TOOL_NAMES)

BAND_MEMORY_TOOLS: list[str] = mcp_tool_names(MEMORY_TOOL_NAMES)

BAND_TASK_TOOLS: list[str] = mcp_tool_names(TASK_TOOL_NAMES)

# All tools: chat + contacts + memory + files + tasks (27 total). For
# chat-only tools (7), see band.integrations.claude_sdk.tools.BAND_CHAT_TOOLS.
BAND_ALL_TOOLS: list[str] = mcp_tool_names(ALL_TOOL_NAMES)
