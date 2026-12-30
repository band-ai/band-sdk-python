"""A ready Letta adapter over a recording server, per streaming mode."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import StrEnum
from typing import Any

import pytest

from band.adapters.letta import LettaAdapter, LettaAdapterConfig
from band.client.streaming import ControlMode
from band.core.exceptions import ProviderUnavailableError
from band.runtime.tools import CHAT_ID_FIELD_NAME, BandTool
from band.testing import FakeAgentTools
from tests.adapters.hold import Hold
from tests.adapters.letta.lettakit import (
    SELF_HOSTED,
    RecordingLettaClient,
    band_mcp_registrations,
    ready_letta_adapter,
)
from tests.framework_conformance.stopprobes import cancel_turn, wait_until
from tests.framework_conformance.turnprobes import ALICE, ROOM_ID, turn_input
from tests.toolkit.tasks import background

AGENT_ID = "agent-1"
CONVERSATION_ID = "conversation-1"


class StreamingMode(StrEnum):
    """Which Letta endpoint carries the room's turn."""

    PER_ROOM = "per_room"
    SHARED = "shared"

    @property
    def sent(self) -> str:
        """The journal entry a turn sent through this mode leaves."""
        return (
            f"send agent {AGENT_ID}"
            if self is StreamingMode.PER_ROOM
            else f"send conversation {CONVERSATION_ID}"
        )


def cancelled(run: int) -> str:
    """The journal entry a cancel of the server's ``run``-th run leaves."""
    return f"cancel {AGENT_ID} run-{run}"


MODES = [pytest.param(mode, id=mode.value) for mode in StreamingMode]


def adapter_over_recording_server(
    mode: StreamingMode, *, room_id: str = ROOM_ID, **settings: Any
) -> tuple[LettaAdapter, RecordingLettaClient]:
    adapter, _ = ready_letta_adapter(
        LettaAdapterConfig(**{"mode": mode, "base_url": SELF_HOSTED, **settings}),
        room_id=room_id,
    )
    client = RecordingLettaClient()
    adapter._client = client
    room = adapter._rooms[room_id]
    room.agent_id = AGENT_ID
    if mode is StreamingMode.SHARED:
        room.conversation_id = CONVERSATION_ID
    return adapter, client


def new_tools() -> FakeAgentTools:
    return FakeAgentTools(participants=[ALICE])


async def stop(adapter: LettaAdapter, turn: asyncio.Task[Any]) -> None:
    """Stop the room's running turn as a user's STOP does."""
    await cancel_turn(turn)
    await adapter.on_interrupt(ROOM_ID, ControlMode.STOP)


async def call_send_message(adapter: LettaAdapter, content: str) -> Any:
    """Letta's MCP client calling ``band_send_message`` for the room."""
    return await band_mcp_registrations(adapter)[BandTool.SEND_MESSAGE].execute(
        {"content": content, "mentions": ["@alice"], CHAT_ID_FIELD_NAME: ROOM_ID}
    )


@asynccontextmanager
async def running_turn(
    adapter: LettaAdapter, client: RecordingLettaClient, tools: FakeAgentTools
) -> AsyncIterator[asyncio.Task[Any]]:
    """A turn whose run the server is holding at work."""
    client.hold()
    sent = len(client.sent)
    async with background(adapter.on_event(turn_input(tools))) as turn:
        await wait_until(lambda: len(client.sent) > sent)
        yield turn


async def refused_as_unavailable(adapter: LettaAdapter) -> FakeAgentTools:
    """Deliver the room's next input and require its terminal refusal."""
    tools = new_tools()
    with pytest.raises(ProviderUnavailableError):
        await adapter.on_event(turn_input(tools))
    return tools


class HeldPostTools(FakeAgentTools):
    """Room tools that hold each named message until its ``posts`` hold opens."""

    def __init__(self, *contents: str) -> None:
        super().__init__(participants=[ALICE])
        self.posts = {content: Hold() for content in contents}

    async def send_message(self, content: str, *args: Any, **kwargs: Any) -> Any:
        await self.posts[content].wait()
        return await super().send_message(content, *args, **kwargs)


class DeliveringTools(FakeAgentTools):
    """Room tools whose reply waits at ``addressing``, while it looks up whom
    to mention, and then at ``posting``."""

    def __init__(self) -> None:
        super().__init__(participants=[ALICE])
        self.addressing, self.posting = Hold(), Hold()

    async def get_participants_snapshot(self) -> Any:
        await self.addressing.wait()
        return await super().get_participants_snapshot()

    async def send_message(self, *args: object, **kwargs: object) -> object:
        await self.posting.wait()
        return await super().send_message(*args, **kwargs)
