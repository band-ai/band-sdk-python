"""A room-bound Band MCP server takes each call's room from its endpoint path.

Real ``LocalMCPServer``s and real MCP clients: the room comes from the HTTP
request, which only a real server carries.
"""

from __future__ import annotations

import ast

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent

from band.core.types import ALL_CAPABILITIES, Capability
from band.integrations.mcp import BandMCPTransport
from band.integrations.mcp.engine import (
    EngineSpec,
    build_band_mcp_tool_registrations,
    build_engine,
    build_resolved_band_mcp_tool_registrations,
)
from band.runtime.tools import DEFAULT_FILE_CAPTION, BandTool, iter_tool_definitions
from band.testing import FakeAgentTools
from tests.integrations.mcp.roomboundkit import LookupInput, lookup
from tests.mcpclient import (
    STORE_MEMORY_ARGS,
    advertised_arguments,
    backend_session,
    started_backend,
    tool_arguments,
)
from tests.paths import SRC_ROOT
from tests.testing.support import seeded_participant

ROOM_A = "room-a"
ROOM_B = "room-b"
TRANSPORTS = list(BandMCPTransport)


@pytest.fixture
def rooms() -> dict[str, FakeAgentTools]:
    return {
        ROOM_A: FakeAgentTools(room_id=ROOM_A),
        ROOM_B: FakeAgentTools(room_id=ROOM_B),
    }


def room_backend(rooms: dict[str, FakeAgentTools], *, room_bound: bool):
    return started_backend(
        room_bound=room_bound,
        tool_definitions=list(iter_tool_definitions(capabilities=ALL_CAPABILITIES)),
        get_tools=rooms.get,
        additional_tools=[(LookupInput, lookup)],
    )


class TestRoomBoundServer:
    @pytest.mark.asyncio
    async def test_embedded_file_send_validates_audience_before_upload(self) -> None:
        tools = FakeAgentTools(
            agent_id="me",
            participants=[
                seeded_participant("me"),
                seeded_participant("peer", handle="everyone"),
                seeded_participant("other", handle="other"),
            ],
        )
        registrations = build_band_mcp_tool_registrations(
            tools, capabilities=frozenset({Capability.FILES})
        )
        mcp = build_engine(EngineSpec(name="band", tools=tuple(registrations)))
        file_args = {"chat_id": ROOM_A, "content": "hi", "filename": "f.txt"}

        async with create_connected_server_and_client_session(mcp) as session:
            assert await advertised_arguments(session, BandTool.SEND_ROOM_FILE) == {
                "chat_id",
                "content",
                "filename",
                "caption",
                "mentions",
                "everyone",
            }
            refused = await session.call_tool(
                BandTool.SEND_ROOM_FILE,
                {**file_args, "mentions": ["everyone"], "everyone": "false"},
            )

            assert refused.isError
            assert tools.files == []
            assert tools.messages_sent == []

            result = await session.call_tool(
                BandTool.SEND_ROOM_FILE, {**file_args, "everyone": True}
            )

        assert not result.isError
        (attachment,) = tools.files
        assert attachment["name"] == "f.txt"
        assert tools.messages_sent == [
            {
                "id": "msg-0",
                "content": DEFAULT_FILE_CAPTION.format(filename="f.txt"),
                "mentions": [
                    {"id": "peer", "handle": "everyone"},
                    {"id": "other", "handle": "other"},
                ],
            }
        ]

    @pytest.mark.timeout(90)
    @pytest.mark.asyncio
    @pytest.mark.parametrize("transport", TRANSPORTS)
    async def test_room_endpoint_advertises_no_chat_id(
        self, rooms: dict[str, FakeAgentTools], transport: BandMCPTransport
    ) -> None:
        async with (
            room_backend(rooms, room_bound=True) as backend,
            backend_session(backend, transport, ROOM_A) as session,
        ):
            tools = (await session.list_tools()).tools

        assert tool_arguments(tools, BandTool.STORE_MEMORY) == set(
            STORE_MEMORY_ARGS
        ) | {
            "subject_id",
            "metadata",
        }
        assert tool_arguments(tools, "lookup") == {"query"}

    @pytest.mark.timeout(90)
    @pytest.mark.asyncio
    @pytest.mark.parametrize("transport", TRANSPORTS)
    async def test_call_lands_in_its_endpoints_room(
        self, rooms: dict[str, FakeAgentTools], transport: BandMCPTransport
    ) -> None:
        async with (
            room_backend(rooms, room_bound=True) as backend,
            backend_session(backend, transport, ROOM_A) as session,
        ):
            await session.call_tool(BandTool.STORE_MEMORY, STORE_MEMORY_ARGS)
            await session.call_tool(
                BandTool.STORE_MEMORY, {**STORE_MEMORY_ARGS, "chat_id": ROOM_B}
            )

        assert len(rooms[ROOM_A].memories) == 2
        assert rooms[ROOM_B].memories == []

    @pytest.mark.timeout(90)
    @pytest.mark.asyncio
    @pytest.mark.parametrize("room_bound", [True, False])
    async def test_custom_tool_records_its_effect_on_its_rooms_turn(
        self, rooms: dict[str, FakeAgentTools], room_bound: bool
    ) -> None:
        room_args = {} if room_bound else {"chat_id": ROOM_B}
        async with (
            room_backend(rooms, room_bound=room_bound) as backend,
            backend_session(
                backend, BandMCPTransport.HTTP, ROOM_B if room_bound else None
            ) as session,
        ):
            await session.call_tool("lookup", {"query": "q", **room_args})

        assert {room: tools.turn.complete for room, tools in rooms.items()} == {
            ROOM_A: False,
            ROOM_B: True,
        }

    @pytest.mark.timeout(90)
    @pytest.mark.asyncio
    async def test_rooms_share_one_server_without_crossing(
        self,
        rooms: dict[str, FakeAgentTools],
    ) -> None:
        async with room_backend(rooms, room_bound=True) as backend:
            for room_id in (ROOM_A, ROOM_B, ROOM_B):
                async with backend_session(
                    backend, BandMCPTransport.HTTP, room_id
                ) as session:
                    await session.call_tool(BandTool.STORE_MEMORY, STORE_MEMORY_ARGS)

        assert [len(rooms[ROOM_A].memories), len(rooms[ROOM_B].memories)] == [1, 2]

    @pytest.mark.timeout(90)
    @pytest.mark.asyncio
    async def test_multi_room_endpoint_routes_by_chat_id(
        self,
        rooms: dict[str, FakeAgentTools],
    ) -> None:
        async with (
            room_backend(rooms, room_bound=False) as backend,
            backend_session(backend) as session,
        ):
            assert "chat_id" in await advertised_arguments(
                session, BandTool.STORE_MEMORY
            )
            await session.call_tool(
                BandTool.STORE_MEMORY, {**STORE_MEMORY_ARGS, "chat_id": ROOM_B}
            )

        assert rooms[ROOM_A].memories == []
        assert len(rooms[ROOM_B].memories) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("room_bound", [True, False])
    async def test_endpoint_of_the_other_kind_raises(
        self, rooms: dict[str, FakeAgentTools], room_bound: bool
    ) -> None:
        other_kind_room = None if room_bound else ROOM_A
        expected = "room-bound" if room_bound else "multi-room"
        async with room_backend(rooms, room_bound=room_bound) as backend:
            for transport in TRANSPORTS:
                with pytest.raises(ValueError, match=expected):
                    backend.endpoint(transport, other_kind_room)

    @pytest.mark.asyncio
    async def test_room_bound_tool_without_an_http_request_fails_clearly(
        self,
        rooms: dict[str, FakeAgentTools],
    ) -> None:
        registrations = build_resolved_band_mcp_tool_registrations(
            get_tools=rooms.get,
            capabilities=ALL_CAPABILITIES,
            room_from_connection=True,
        )
        mcp = build_engine(EngineSpec(name="band", tools=tuple(registrations)))

        async with create_connected_server_and_client_session(mcp) as session:
            result = await session.call_tool(
                BandTool.STORE_MEMORY, {**STORE_MEMORY_ARGS, "chat_id": ROOM_A}
            )

        assert result.isError
        block = result.content[0]
        assert isinstance(block, TextContent)
        assert "room-bound MCP endpoint" in block.text
        assert rooms[ROOM_A].memories == []

    def test_engine_reads_room_from_fastmcp_context_not_lowlevel_request_ctx(
        self,
    ) -> None:
        """Room binding must stay on FastMCP's public Context surface."""
        tree = ast.parse(
            (SRC_ROOT / "integrations/mcp/engine.py").read_text(encoding="utf-8")
        )
        mcp_imports = [
            (
                node.module,
                [alias.name for alias in node.names],
            )
            for node in tree.body
            if isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("mcp")
        ]

        assert ("mcp.server.fastmcp", ["Context", "FastMCP"]) in mcp_imports
        assert not any(
            module == "mcp.server.lowlevel.server" or "request_ctx" in names
            for module, names in mcp_imports
        )
