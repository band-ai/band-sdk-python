"""A room-bound MCP call with no resolved owner runs no handler."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session

from band.integrations.mcp import BandMCPTransport
from band.integrations.mcp.engine import (
    EngineSpec,
    build_custom_tool_registration,
    build_engine,
    build_resolved_band_mcp_tool_registrations,
)
from band.runtime.tools import TOOL_DEFINITIONS, BandTool, ToolDefinition
from band.testing.fake_tools import FakeAgentTools
from tests.mcp.engine.models import EchoInput
from tests.mcp.engine.peers import BOB_PEER
from tests.mcpclient import backend_session, started_backend

ROOM = "room-1"
BUILT_IN = BandTool.ADD_PARTICIPANT
TOOLS: list[ToolDefinition] = [TOOL_DEFINITIONS[BUILT_IN]]
CALLS = [
    pytest.param(BUILT_IN, {"identifier": "@bob"}, id="built-in"),
    pytest.param("echo", {"message": "hi"}, id="custom"),
]


class Owners:
    """The room's current tools, the custom handler's calls, and their effects."""

    def __init__(self) -> None:
        self.tools = FakeAgentTools(room_id=ROOM, peers=[BOB_PEER])
        self.rooms: dict[str, FakeAgentTools] = {}
        self.echoed: list[str] = []

    async def echo(self, args: EchoInput) -> str:
        self.echoed.append(args.message)
        return args.message

    @property
    def effects(self) -> int:
        return len(self.tools.participants_added) + len(self.echoed)


@pytest.fixture
def owners() -> Owners:
    return Owners()


@asynccontextmanager
async def direct_client(owners: Owners) -> AsyncIterator[ClientSession]:
    """A client of registrations built without a backend."""
    registrations = build_resolved_band_mcp_tool_registrations(
        get_tools=owners.rooms.get,
        tool_definitions=TOOLS,
        additional_tools=[(EchoInput, owners.echo)],
    )
    engine = build_engine(EngineSpec(name="band", tools=tuple(registrations)))
    async with create_connected_server_and_client_session(engine) as session:
        yield session


class TestMissingOwner:
    @pytest.mark.timeout(60)
    @pytest.mark.parametrize("transport", list(BandMCPTransport))
    @pytest.mark.parametrize("room_bound", [True, False])
    @pytest.mark.parametrize(("tool", "arguments"), CALLS)
    async def test_a_served_call_waits_for_an_owner_then_runs_once(
        self,
        owners: Owners,
        transport: BandMCPTransport,
        room_bound: bool,
        tool: str,
        arguments: dict[str, str],
    ) -> None:
        if not room_bound:
            arguments = {**arguments, "chat_id": ROOM}
        async with (
            started_backend(
                room_bound=room_bound,
                tool_definitions=TOOLS,
                get_tools=owners.rooms.get,
                additional_tools=[(EchoInput, owners.echo)],
            ) as backend,
            backend_session(
                backend, transport, ROOM if room_bound else None
            ) as session,
        ):
            refused = await session.call_tool(tool, arguments)
            effects_without_owner = owners.effects
            owners.rooms[ROOM] = owners.tools
            served = await session.call_tool(tool, arguments)

        assert (refused.isError, served.isError) == (True, False)
        assert (effects_without_owner, owners.effects) == (0, 1)

    @pytest.mark.parametrize(("tool", "arguments"), CALLS)
    async def test_a_direct_registration_refuses_too(
        self,
        owners: Owners,
        tool: str,
        arguments: dict[str, str],
    ) -> None:
        arguments = {**arguments, "chat_id": ROOM}
        async with direct_client(owners) as client:
            refused = await client.call_tool(tool, arguments)
            effects_without_owner = owners.effects
            owners.rooms[ROOM] = owners.tools
            served = await client.call_tool(tool, arguments)

        assert (refused.isError, served.isError) == (True, False)
        assert (effects_without_owner, owners.effects) == (0, 1)

    async def test_the_refusal_does_not_name_the_route(self, owners: Owners) -> None:
        async with direct_client(owners) as client:
            refused = await client.call_tool(
                BUILT_IN, {"identifier": "@bob", "chat_id": "opaque-route"}
            )

        assert "opaque-route" not in refused.model_dump_json()

    async def test_a_standalone_custom_tool_needs_no_owner(
        self, owners: Owners
    ) -> None:
        registration = build_custom_tool_registration((EchoInput, owners.echo))
        engine = build_engine(EngineSpec(name="standalone", tools=(registration,)))

        async with create_connected_server_and_client_session(engine) as session:
            served = await session.call_tool("echo", {"message": "hi"})

        assert not served.isError
        assert owners.echoed == ["hi"]

    async def test_a_call_whose_owner_retired_mid_call_fails_and_keeps_the_client(
        self, owners: Owners
    ) -> None:
        """Retired tools raise ``CancelledError`` in a request nobody cancelled."""

        class Retired(FakeAgentTools):
            async def add_participant(self, *args: object, **kwargs: object) -> object:
                raise asyncio.CancelledError

        arguments = {"identifier": "@bob", "chat_id": ROOM}
        owners.rooms[ROOM] = Retired(room_id=ROOM)
        async with asyncio.timeout(10), direct_client(owners) as client:
            refused = await client.call_tool(BUILT_IN, arguments)
            owners.rooms[ROOM] = owners.tools
            served = await client.call_tool(BUILT_IN, arguments)

        assert (refused.isError, served.isError) == (True, False)
        assert owners.effects == 1
