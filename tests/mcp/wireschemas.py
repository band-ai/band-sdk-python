"""The tool schemas a server advertises over the wire."""

from __future__ import annotations

from typing import Any

from mcp import ClientSession


async def advertised_schemas(session: ClientSession) -> dict[str, dict[str, Any]]:
    """Project a real ``list_tools()`` round trip into a snapshot-comparable dict.

    Keyed by tool name (sorted, for a deterministic diff), each entry carries
    exactly the fields a wire-contract change would touch: description and
    input schema. Used by the wire-schema snapshot test to guard the
    published band-mcp contract.
    """
    result = await session.list_tools()
    return {
        tool.name: {"description": tool.description, "inputSchema": tool.inputSchema}
        for tool in sorted(result.tools, key=lambda t: t.name)
    }
