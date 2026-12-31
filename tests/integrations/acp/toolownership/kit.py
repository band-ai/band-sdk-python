"""Turns, calls and stops the ACP tool-ownership tests share."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from acp.schema import LoadSessionResponse
from mcp import ClientSession
from mcp.types import CallToolResult

from band.core.types import MessageType
from band.integrations.mcp import BandMCPTransport
from band.runtime.tools import BAND_MCP_SERVER_NAME, BandTool
from tests.integrations.acp.acp_toolkit import (
    DEFAULT_ROOM,
    AcpSession,
    FakeACPAgent,
    TranscriptTools,
)
from tests.integrations.acp.acp_toolkit.agent import Gate
from tests.toolkit.tasks import background


@dataclass
class HeldPrompts:
    """Every prompt of ``agent`` waits at its own gate, in arrival order."""

    agent: FakeACPAgent
    gates: list[Gate] = field(default_factory=list)
    arrived: asyncio.Condition = field(default_factory=asyncio.Condition)

    def __post_init__(self) -> None:
        self.agent.on_prompt(self._hold)

    async def _hold(self, peer: FakeACPAgent, session_id: str) -> None:
        del peer, session_id
        gate = Gate()
        async with self.arrived:
            self.gates.append(gate)
            self.arrived.notify_all()
        await gate.hold()

    async def reached(self, count: int) -> Gate:
        """Wait for the ``count``-th prompt and return its gate."""
        async with self.arrived:
            await self.arrived.wait_for(lambda: len(self.gates) >= count)
        return self.gates[count - 1]


@dataclass(frozen=True)
class PromptedTurn:
    """A turn whose prompt the agent has received and not answered."""

    tools: TranscriptTools
    session_id: str
    gate: Gate
    task: asyncio.Task[Any]

    async def finish(self) -> None:
        self.gate.release.set()
        await self.task


@asynccontextmanager
async def prompted(
    acp: AcpSession,
    prompts: HeldPrompts,
    content: str,
    *,
    room: str = DEFAULT_ROOM,
    tools: TranscriptTools | None = None,
) -> AsyncIterator[PromptedTurn]:
    """Run one turn up to its held prompt."""
    tools = tools or TranscriptTools()
    number = len(prompts.gates) + 1
    async with background(acp.send(content, room=room, tools=tools)) as task:
        gate = await prompts.reached(number)
        yield PromptedTurn(tools, acp.session_id(room), gate, task)


async def stop_confirmed(acp: AcpSession, turn: PromptedTurn) -> None:
    """Stop ``turn`` and let the agent answer its prompt, keeping the process."""
    acp.adapter.backend_turns.cancel(DEFAULT_ROOM)
    await acp.adapter.backend_turns.drain()
    await turn.finish()


def band_server(agent: FakeACPAgent, session_id: str) -> Any:
    """The Band MCP server ``session_id`` was told to dial."""
    return agent.mcp_server(session_id, BAND_MCP_SERVER_NAME)


async def send_message(client: ClientSession, content: str) -> CallToolResult:
    return await client.call_tool(
        BandTool.SEND_MESSAGE, {"content": content, "mentions": ["@alice"]}
    )


def agent_on(transport: BandMCPTransport) -> FakeACPAgent:
    """An agent that dials the Band tools over ``transport``."""
    http = transport is BandMCPTransport.HTTP
    return FakeACPAgent(http=http, sse=not http, supports_session_load=True)


def texts(owners: Sequence[PromptedTurn]) -> list[list[str]]:
    """What each turn's own tools posted to the room."""
    return [owner.tools.reply.texts for owner in owners]


class HeldSend(TranscriptTools):
    """Room tools whose message post waits at ``sending``."""

    def __init__(self) -> None:
        super().__init__()
        self.sending = Gate()

    async def send_message(self, *args: object, **kwargs: object) -> object:
        await self.sending.hold()
        return await super().send_message(*args, **kwargs)


class RememberingAgent(FakeACPAgent):
    """An agent that keeps the Band URL of every session it was asked to load,
    including those it reports missing."""

    def __init__(self) -> None:
        super().__init__(supports_session_load=True)
        self.load_urls: list[str] = []

    async def load_session(
        self, cwd: str, session_id: str, mcp_servers: Any = None, **kwargs: Any
    ) -> LoadSessionResponse:
        self.load_urls.append(mcp_servers[-1].url)
        return await super().load_session(cwd, session_id, mcp_servers, **kwargs)


async def finish_turn(
    acp: AcpSession,
    prompts: HeldPrompts,
    content: str,
    *,
    tools: TranscriptTools | None = None,
) -> None:
    """Run one turn whose prompt the agent answers."""
    async with prompted(acp, prompts, content, tools=tools) as turn:
        await turn.finish()


def room_history(count: int) -> list[dict[str, Any]]:
    """``count`` stored messages, ``line-001`` first."""
    return [
        {
            "id": f"stored-{index:03d}",
            "content": f"line-{index:03d}",
            "message_type": MessageType.TEXT,
            "sender_id": "alice",
            "sender_name": "Alice",
            "sender_type": "User",
            "inserted_at": f"2020-01-01T00:{index // 60:02d}:{index % 60:02d}Z",
        }
        for index in range(1, count + 1)
    ]


class LostRecordTools(TranscriptTools):
    """Room tools that cannot post a resume record."""

    async def send_event(
        self, content: str, message_type: str, metadata: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if message_type == MessageType.TASK:
            raise ConnectionError("platform unreachable")
        return await super().send_event(content, message_type, metadata)
