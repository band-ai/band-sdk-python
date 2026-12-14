"""Exercise the ACP request and notification tables with editor payloads."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast
from unittest.mock import MagicMock

from acp.agent.router import build_agent_router
from acp.interfaces import Agent
from acp.schema import (
    ForkSessionResponse,
    InitializeResponse,
    ListSessionsResponse,
    NewSessionResponse,
    ResumeSessionResponse,
)

from band.integrations.acp.server import ACPServer
from band.integrations.acp.server_adapter import BandACPServerAdapter
from tests.integrations.acp.conftest import wait_for_prompt_post
from tests.integrations.acp.serverkit import wait_for_pending_prompt
from tests.paths import host_absolute_path

WORKSPACE = host_absolute_path("workspace")

# Substituted with the live session id at dispatch time.
SESSION = "<session>"

# method -> (camelCase wire payload, expected router result).
#
# The expectation is a response class where the router returns the model, and
# a literal where it returns a serialized payload: the SDK applies
# normalize_result to session/load, session/close, session/set_mode,
# session/set_config_option and authenticate, whose responses carry no
# non-default fields and so serialize to {}.
#
# session/prompt is excluded: it blocks until the peer replies, so it has a
# dedicated test below.
REQUESTS: dict[str, tuple[dict[str, Any], Any]] = {
    "initialize": ({"protocolVersion": 1}, InitializeResponse),
    "authenticate": ({"methodId": "api_key"}, {}),
    "session/new": ({"cwd": WORKSPACE, "mcpServers": []}, NewSessionResponse),
    "session/load": (
        {"cwd": WORKSPACE, "sessionId": SESSION, "mcpServers": []},
        {},
    ),
    "session/list": ({}, ListSessionsResponse),
    "session/set_mode": ({"sessionId": SESSION, "modeId": "code"}, {}),
    "session/set_config_option": (
        {"sessionId": SESSION, "configId": "theme", "value": "dark"},
        {},
    ),
    "session/fork": (
        {"sessionId": SESSION, "cwd": WORKSPACE},
        ForkSessionResponse,
    ),
    "session/resume": (
        {"sessionId": SESSION, "cwd": WORKSPACE},
        ResumeSessionResponse,
    ),
    "session/close": ({"sessionId": SESSION}, {}),
}

BLOCKING_METHODS = {"session/prompt"}

# Dispatched as notifications, so they return nothing to assert a type on.
NOTIFICATION_METHODS = {"session/cancel"}


def routed_methods(router: Any) -> set[str]:
    """The wire methods the router bound to a live ACPServer handler.

    The SDK resolves each route's handler by attribute lookup at build time
    and stores None for a miss (dispatching such a route raises
    method_not_found), so the route tables are the SDK's own record of which
    methods the server implements.
    """
    routes = {**router._requests, **router._notifications}
    return {method for method, route in routes.items() if route.func is not None}


def payload_for(method: str, session_id: str) -> dict[str, Any]:
    """Return the wire payload for a method, bound to a live session id."""
    return {
        key: session_id if value == SESSION else value
        for key, value in REQUESTS[method][0].items()
    }


class WireEditor:
    """Drives ACPServer over the wire the way an editor does.

    Owns the dispatch plumbing every test would otherwise repeat: the
    router's positional is_notification flag behind ``request()``/``notify()``,
    and the background-task bookkeeping ``session/prompt`` needs because it
    blocks until the peer replies.
    """

    def __init__(
        self, server: ACPServer, adapter: BandACPServerAdapter, rest: MagicMock
    ) -> None:
        self.router = build_agent_router(
            cast(Agent, server), use_unstable_protocol=True
        )
        self.adapter = adapter
        self.sent = rest.agent_api_messages.create_agent_chat_message

    async def request(self, method: str, payload: dict[str, Any]) -> Any:
        return await self.router(method, payload, False)

    async def notify(self, method: str, payload: dict[str, Any]) -> None:
        await self.router(method, payload, True)

    @asynccontextmanager
    async def prompting(self, session_id: str, text: str) -> AsyncIterator[str]:
        """Dispatch session/prompt as a background task; yield its room id.

        On exit, resolves the prompt and awaits the dispatch task regardless
        of how the body already resolved it (a repeat ``cancel_prompt`` is a
        no-op), so a failing assertion never leaves a dangling task or an
        unresolved prompt for a later test to trip over.
        """
        task = asyncio.create_task(
            self.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
            )
        )
        room_id = self.adapter.get_room_for_session(session_id)
        try:
            await wait_for_pending_prompt(self.adapter, room_id)
            await wait_for_prompt_post(self.sent)
            yield room_id
        finally:
            await self.adapter.cancel_prompt(session_id)
            await task
