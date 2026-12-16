"""Verify the schemas advertised by the standalone MCP server."""

from __future__ import annotations

from tests.mcp.wirecontract.kit import (
    _ROOM_BOUND_TOOL_NAMES_IN_BAND_MCP,
    CONTRACTS,
    ToolContract,
    _assert_tool_matches,
    _current_schemas,
)


class TestWireContract:
    async def test_full_profile_matches_contract(self) -> None:
        """Every curated tool, plus every room-bound tool, advertises the shape
        its real Pydantic model/StrEnum sources define."""
        live = await _current_schemas("full")
        for name in sorted(_ROOM_BOUND_TOOL_NAMES_IN_BAND_MCP | CONTRACTS.keys()):
            _assert_tool_matches(
                name,
                live[name],
                CONTRACTS.get(name, ToolContract()),
                chat_id_expected=name in _ROOM_BOUND_TOOL_NAMES_IN_BAND_MCP,
            )

    async def test_pinned_profile_hides_chat_id_and_matches_contract(self) -> None:
        """Pinned mode hides chat_id from every room-bound tool it advertises,
        without disturbing any other declared field."""
        live = await _current_schemas("pinned")
        for name in sorted(_ROOM_BOUND_TOOL_NAMES_IN_BAND_MCP):
            _assert_tool_matches(
                name,
                live[name],
                CONTRACTS.get(name, ToolContract()),
                chat_id_expected=False,
            )
