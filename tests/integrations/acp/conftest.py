"""Fixtures for the ACP integration tests; doubles live in ``acp_toolkit`` and ``serverkit``."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest

from band.core.types import MessageType
from band.integrations.acp.server_adapter import BandACPServerAdapter
from band.integrations.acp.types import ACPSessionState, PendingACPPrompt
from band.testing import FakeAgentTools
from tests.integrations.acp.acp_toolkit import (
    FakeACPAgent,
    FakeSpawn,
    Reply,
    make_acp_connection,
)
from tests.integrations.acp.serverkit import make_platform_message


@pytest.fixture
def make_acp_transport() -> Callable[..., FakeSpawn]:
    """Factory for a :class:`FakeSpawn` wired with a scripted ACP connection.

    Defaults to advertising HTTP MCP; pass ``http=``/``sse=`` to script the
    capabilities the transport selection logic reads from ``initialize``.
    """

    def _make(*, http: bool = True, sse: bool = False) -> FakeSpawn:
        return FakeSpawn(conn=make_acp_connection(http=http, sse=sse))

    return _make


@pytest.fixture
def fake_agent() -> FakeACPAgent:
    """A fresh, unscripted in-process fake ACP agent.

    Script it in the test body (``fake_agent.will_say(...)`` / ``@fake_agent.on_prompt``)
    then drive it with ``acp_adapter(fake_agent)``.
    """
    return FakeACPAgent()


class ACPEditor:
    """Drive the ACP server boundary as an editor awaiting a room reply."""

    def __init__(self, client: AsyncMock) -> None:
        self._client = client
        self._bridge = BandACPServerAdapter()
        self._bridge.set_acp_client(client)
        self._tools = FakeAgentTools()
        self._room_id: str | None = None

    def awaiting_reply(self, room_id: str) -> ACPEditor:
        self._room_id = room_id
        self._bridge._pending_prompts[room_id] = PendingACPPrompt(
            session_id=room_id, posted=True
        )
        return self

    async def forward_tool_activity(self, reply: Reply) -> None:
        if self._room_id is None:
            raise RuntimeError("Call awaiting_reply() before forwarding room activity")

        for activity in reply.transcript:
            if activity.message_type not in {
                MessageType.TOOL_CALL,
                MessageType.TOOL_RESULT,
            }:
                continue
            await self._bridge.on_message(
                make_platform_message(
                    activity.content,
                    room_id=self._room_id,
                    message_type=activity.message_type,
                ),
                self._tools,
                ACPSessionState(),
                None,
                None,
                is_session_bootstrap=False,
                room_id=self._room_id,
            )

    @property
    def updates(self) -> list[object]:
        return [
            call.kwargs["update"]
            for call in self._client.session_update.await_args_list
        ]


@pytest.fixture
def acp_editor(mock_acp_client: AsyncMock) -> ACPEditor:
    """An ACP editor that can receive a room reply through the server bridge."""
    return ACPEditor(mock_acp_client)


@pytest.fixture
def mock_acp_client() -> AsyncMock:
    """Create a mock ACP Client interface."""
    client = AsyncMock()
    client.session_update = AsyncMock()
    return client


@pytest.fixture
def sample_acp_session_state() -> ACPSessionState:
    """Create a pre-populated ACPSessionState."""
    return ACPSessionState(
        session_to_room={"session-1": "room-1", "session-2": "room-2"},
    )
