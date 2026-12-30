"""Fixtures holding a Band MCP call at the server's lookup."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

import pytest

from band.integrations.mcp import backends
from band.integrations.mcp.engine import MCPToolRegistration
from tests.integrations.acp.acp_toolkit.agent import Gate


@pytest.fixture
def lookup_gate(monkeypatch: pytest.MonkeyPatch) -> Gate:
    """Hold every call the server accepted, just before it looks up its owner.

    The lookup itself is synchronous, so the only place a call can wait there
    is in front of the registration's real executor.
    """
    gate = Gate()
    build = backends.build_resolved_band_mcp_tool_registrations

    def held(
        execute: Callable[[dict[str, Any]], Awaitable[Any]],
    ) -> Callable[[dict[str, Any]], Awaitable[Any]]:
        async def run(arguments: dict[str, Any]) -> Any:
            await gate.hold()
            return await execute(arguments)

        return run

    def build_held(**kwargs: Any) -> list[MCPToolRegistration]:
        return [
            replace(registration, execute=held(registration.execute))
            for registration in build(**kwargs)
        ]

    monkeypatch.setattr(
        backends, "build_resolved_band_mcp_tool_registrations", build_held
    )
    return gate
