"""Optional audience arguments over the embedded MCP protocol."""

from __future__ import annotations

from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from band.runtime.participants import BOTH_AUDIENCES_ERROR
from band.testing.fake_tools import FakeAgentTools
from tests.mcp.engine.peers import ALICE_PARTICIPANT, NamedOnlyAgentTools
from tests.mcp.engine.protocol import _call
from tests.testing.support import seeded_participant


class TestEveryoneDispatch:
    async def test_everyone_dispatches_to_the_fake_room_tools(
        self, agent_session_factory
    ) -> None:
        me = seeded_participant("me", name="Me", handle="me", type="Agent")
        fake = FakeAgentTools(
            room_id="room-1", agent_id="me", participants=[me, ALICE_PARTICIPANT]
        )
        mcp = await agent_session_factory(fake)

        async with create_connected_server_and_client_session(mcp) as session:
            result = await _call(
                session,
                "band_send_message",
                chat_id="room-1",
                content="hi",
                everyone=True,
            )

        recipient = ALICE_PARTICIPANT
        assert result["recipients"] == [
            {"id": recipient["id"], "name": None, "handle": "alice"}
        ]
        assert fake.messages_sent == [
            {
                "id": result["id"],
                "content": "hi",
                "mentions": [{"id": recipient["id"], "handle": recipient["handle"]}],
            }
        ]

    @pytest.mark.parametrize("flag", ["true", 1, []])
    async def test_non_booleans_cannot_reach_the_send(
        self, agent_session_factory, flag: Any
    ) -> None:
        fake = FakeAgentTools(room_id="room-1")
        mcp = await agent_session_factory(fake)
        async with create_connected_server_and_client_session(mcp) as session:
            result = await session.call_tool(
                "band_send_message",
                {
                    "chat_id": "room-1",
                    "content": "hi",
                    "mentions": ["@alice"],
                    "everyone": flag,
                },
            )
        assert result.isError
        assert "everyone" in result.content[0].text
        assert not fake.messages_sent

    @pytest.mark.parametrize("flag", [{}, {"everyone": None}, {"everyone": False}])
    async def test_unset_mode_keeps_legacy_named_calls(
        self, agent_session_factory, flag: dict[str, Any]
    ) -> None:
        legacy = NamedOnlyAgentTools(room_id="room-1", participants=[ALICE_PARTICIPANT])
        mcp = await agent_session_factory(legacy)
        async with create_connected_server_and_client_session(mcp) as session:
            result = await _call(
                session,
                "band_send_message",
                chat_id="room-1",
                content="hi",
                mentions=["@alice"],
                **flag,
            )

        assert legacy.messages_sent == [
            {"id": result["id"], "content": "hi", "mentions": ["@alice"]}
        ]

    async def test_mixed_audience_reports_only_one_period(
        self, agent_session_factory
    ) -> None:
        fake = FakeAgentTools(room_id="room-1", participants=[ALICE_PARTICIPANT])
        mcp = await agent_session_factory(fake)
        async with create_connected_server_and_client_session(mcp) as session:
            result = await session.call_tool(
                "band_send_message",
                {
                    "chat_id": "room-1",
                    "content": "hi",
                    "mentions": ["@alice"],
                    "everyone": True,
                },
            )

        assert result.isError
        assert f"{BOTH_AUDIENCES_ERROR} Available handles:" in result.content[0].text
        assert not fake.messages_sent
