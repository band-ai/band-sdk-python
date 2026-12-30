"""Turns, calls and stops the ACP tool-ownership tests share."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from mcp import ClientSession
from mcp.types import CallToolResult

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
