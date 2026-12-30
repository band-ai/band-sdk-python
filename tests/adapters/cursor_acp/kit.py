"""Doubles and helpers for the Cursor ACP adapter tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from acp.schema import NewSessionResponse
from pydantic import BaseModel, create_model

from band.adapters.cursor_acp import (
    CursorACPAdapter,
    CursorACPAdapterConfig,
    CursorTurn,
)
from band.core.protocols import AgentToolsProtocol
from band.core.types import AgentInput, HistoryProvider, PlatformMessage
from band.integrations.acp.client_types import ACPTurn
from band.runtime.custom_tools import CustomToolDef
from band.runtime.execution import ExecutionContext
from band.runtime.tools.registry import BAND_MCP_SERVER_NAME, mcp_tool_spelling
from band.runtime.tools.types import BandTool
from band.testing import FakeAgentTools
from tests.adapters.waiting import UNTIL_TIMEOUT_S
from tests.integrations.acp.acp_toolkit.agent import (
    FakeACPAgent,
    Gate,
    allow_or_reject,
)
from tests.integrations.acp.acp_toolkit.harness import (
    accepted_work_finished,
    pending_decisions,
)
from tests.runtime.activityownership.kit import ActivityPlatform, deliver_event
from tests.runtime.helpers import ALICE, ROOM_ID
from tests.support.events import make_message_event
from tests.testing.support import seeded_participant

ALLOW_ONCE = "allow-once"


def room_participants() -> list[dict[str, Any]]:
    """Seed the finite participants used by the Cursor room scenarios."""
    return [
        seeded_participant("user-1", handle="@alice", name="Alice"),
        seeded_participant("user-2", handle="@bob", name="Bob"),
        seeded_participant("requester", handle="@requester"),
        seeded_participant("owner", handle="@owner"),
        seeded_participant("intruder", handle="@intruder"),
    ]


class DecisionTools(FakeAgentTools):
    """Room tools that enforce the real mention contract (unlike a hand-rolled
    fake, this raises on a mention-less send -- see FakeAgentTools.send_notice)
    and signal once a pending decision is visible in the room.

    Decision prompts and replies are the adapter's own posts, so they go
    through ``send_notice``.
    """

    def __init__(self) -> None:
        super().__init__(participants=room_participants())
        self.prompt_sent = asyncio.Event()

    async def send_notice(
        self, content: str, mentions: list[str] | list[dict[str, str]] | None = None
    ) -> object:
        result = await super().send_notice(content, mentions)
        self.prompt_sent.set()
        return result

    @property
    def messages(self) -> list[str]:
        return [cast(str, sent["content"]) for sent in self.messages_sent]


class FailingDecisionTools(DecisionTools):
    def __init__(self, *, fail_after: int = 0) -> None:
        super().__init__()
        self._fail_after = fail_after

    async def send_notice(
        self, content: str, mentions: list[str] | list[dict[str, str]] | None = None
    ) -> object:
        if len(self.messages_sent) >= self._fail_after:
            raise RuntimeError("room delivery failed")
        return await super().send_notice(content, mentions)


def cursor_turn(
    adapter: CursorACPAdapter,
    room_id: str,
    tools: AgentToolsProtocol,
    sender_id: str,
    session_id: str | None = None,
) -> CursorTurn:
    return CursorTurn(
        room=adapter._room(room_id),
        tools=tools,
        audience=(sender_id,),
        release=asyncio.get_running_loop().create_future(),
        session_id=session_id,
    )


def room_message(
    content: str, *, room_id: str = "room-1", sender_id: str = "user-1"
) -> PlatformMessage:
    return PlatformMessage(
        id=str(uuid4()),
        room_id=room_id,
        content=content,
        sender_id=sender_id,
        sender_type="User",
        sender_name="Alice",
        message_type="text",
        metadata={},
        created_at=datetime.now(UTC),
    )


def said(tools: FakeAgentTools) -> list[str]:
    return [cast(str, sent["content"]) for sent in tools.messages_sent]


def permission_requests(tools: FakeAgentTools) -> list[str]:
    return [message for message in said(tools) if "needs permission" in message]


@dataclass
class ScopedCursorRoom:
    """A Cursor room run by a real execution context, as the runtime runs it:
    each delivery gets that context's scoped tools and control handling."""

    adapter: CursorACPAdapter
    agent: FakeACPAgent
    ctx: ExecutionContext
    platform: ActivityPlatform

    async def deliver(self, message_id: str, content: str = "run it") -> None:
        await deliver_event(
            self.ctx,
            make_message_event(room_id=ROOM_ID, msg_id=message_id, content=content),
        )

    async def turn_ended(self) -> None:
        """Wait for the room's turn to end, including after its release."""
        async with asyncio.timeout(UNTIL_TIMEOUT_S):
            await accepted_work_finished(self.adapter._rooms[ROOM_ID])


def asks_then_replies(reply: str) -> FakeACPAgent:
    """An agent that asks for one permission, then answers through Band MCP
    whatever the room decided."""
    return (
        FakeACPAgent()
        .will_ask_permission(title="shell", options=allow_or_reject(ALLOW_ONCE))
        .will_call_mcp_tool(
            "reply",
            BandTool.SEND_MESSAGE,
            arguments={"content": reply, "mentions": [f"@{ALICE['handle']}"]},
        )
    )


class CursorRoom:
    """A Cursor room whose ``agent acp`` peer is a scripted in-process ACP
    agent: each message goes through ``on_event`` with its own tools, as the
    runtime delivers it, so every turn is judged."""

    def __init__(self, adapter: CursorACPAdapter, agent: FakeACPAgent) -> None:
        self.adapter = adapter
        self.agent = agent
        self._bootstrapped = False

    async def send(self, content: str) -> FakeAgentTools:
        """Deliver ``content``; return the tools its turn posted through."""
        tools = FakeAgentTools(room_id="room-1", participants=room_participants())
        bootstrap, self._bootstrapped = not self._bootstrapped, True
        await self.adapter.on_event(
            AgentInput(
                msg=room_message(content),
                tools=tools,
                history=HistoryProvider(raw=[]),
                participants_msg=None,
                contacts_msg=None,
                is_session_bootstrap=bootstrap,
                room_id="room-1",
            )
        )
        return tools

    async def turns_finished(self) -> None:
        """Wait for every turn still running after its message returned; a
        disposed room already joined its turns."""
        if (room := self.adapter._rooms.get("room-1")) is not None:
            await accepted_work_finished(room)


def pending_tokens(adapter: CursorACPAdapter) -> list[str]:
    """Every open decision token, across the adapter's rooms."""
    return [token for room in pending_decisions(adapter).values() for token in room]


def activate(adapter: CursorACPAdapter, turn: CursorTurn) -> CursorTurn:
    """Accept ``turn`` and let it take its room, as a running turn does."""
    adapter._accept(turn)
    adapter._take_room(turn)
    return turn


@asynccontextmanager
async def prompting_turn(
    adapter: CursorACPAdapter, turn: CursorTurn
) -> AsyncIterator[None]:
    """Give ``turn`` its room's live process and a running prompt, which is the
    only time Cursor may ask the room anything."""
    room = turn.room
    async with adapter._using_room(room, turn.tools) as runtime:
        activate(adapter, turn)
    assert turn.session_id is not None
    prompt = ACPTurn(runtime, turn.session_id, room, room.generation)
    async with adapter.backend_turns.running(room.room_id, prompt):
        yield


def cursor_in(
    workspace_root: Path, config: CursorACPAdapterConfig | None = None
) -> CursorACPAdapter:
    """A Cursor adapter whose room workspaces live under ``workspace_root``."""
    return CursorACPAdapter(
        config, workspace_for_room=lambda room_id: str(workspace_root / room_id)
    )


class EchoInput(BaseModel):
    text: str


def echo(arguments: EchoInput) -> str:
    return arguments.text


def custom_reply() -> str:
    return "custom reply"


def cursor_custom_tools(
    echo_handler: Callable[[EchoInput], str],
) -> list[CustomToolDef]:
    return [
        (EchoInput, echo_handler),
        (
            create_model(
                f"{mcp_tool_spelling(BAND_MCP_SERVER_NAME, BandTool.SEND_MESSAGE)}Input"
            ),
            custom_reply,
        ),
    ]


class SetupGatedAgent(FakeACPAgent):
    def __init__(self) -> None:
        super().__init__()
        self.setup = Gate()

    async def new_session(
        self, cwd: str, mcp_servers: Any = None, **kwargs: Any
    ) -> NewSessionResponse:
        self.setup.received.set()
        await self.setup.release.wait()
        return await super().new_session(cwd, mcp_servers, **kwargs)
