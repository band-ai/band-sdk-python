"""A replaced session is not restored once the room's history says so."""

from __future__ import annotations

from typing import Any

import pytest

from band.converters.acp_client import (
    ACPClientHistoryConverter,
    ACPClientMetadataKey,
)
from band.core.types import MessageType
from band.integrations.acp.types import CANCELLED_STOP
from tests.integrations.acp.acp_toolkit import (
    DEFAULT_ROOM,
    AcpSession,
    FakeACPAgent,
    acp_adapter,
    fake_agent_config,
)
from tests.integrations.acp.acp_toolkit.agent import END_TURN_STOP
from tests.integrations.acp.toolownership.kit import LostRecordTools

pytestmark = pytest.mark.timeout(60)


def room_rows(acp: AcpSession, content: str) -> list[dict[str, Any]]:
    """What the turn just sent for ``content`` left in the room's history."""
    said = {
        "role": "user",
        "content": content,
        "message_type": MessageType.TEXT,
        "sender_name": "Alice",
        "sender_type": "User",
        "metadata": {},
    }
    records = [
        event
        for event in acp.last_reply.events
        if event["message_type"] == MessageType.TASK
    ]
    return [said, *records]


class TestRecordedRetirement:
    async def test_a_restart_replays_input_only_the_replacement_received(self) -> None:
        """``alpha`` completes on a recorded session, which ``bravo`` retires;
        ``charlie`` is cancelled on its unrecorded replacement."""
        agent = FakeACPAgent(supports_session_load=True)
        rows: list[dict[str, Any]] = []
        async with acp_adapter(agent, fake_agent_config()) as acp:
            for content, stop in (
                ("alpha", END_TURN_STOP),
                ("bravo", CANCELLED_STOP),
                ("charlie", CANCELLED_STOP),
            ):
                agent.stops_with(stop)
                await acp.send(content)
                rows += room_rows(acp, content)
            recorded = agent.prompts[0]["session_id"]
        agent.stops_with(END_TURN_STOP)
        agent.knows_session(recorded)

        async with acp_adapter(agent, fake_agent_config()) as acp:
            history = ACPClientHistoryConverter().convert(rows)
            await acp.send("after", history=history, bootstrap=True)
            assert acp.session_id(DEFAULT_ROOM) != recorded

        assert agent.session_load_requests == []
        assert "charlie" in agent.prompt_texts()[-1]

    async def test_a_record_that_was_not_posted_is_posted_by_the_next_turn(
        self,
    ) -> None:
        """The turn that failed to post it is cancelled too, and its session,
        which nothing recorded, must not take the pending record's place."""
        agent = FakeACPAgent(supports_session_load=True)
        async with acp_adapter(agent, fake_agent_config()) as acp:
            await acp.send("alpha")
            agent.stops_with(CANCELLED_STOP)
            await acp.send("bravo")
            await acp.send("charlie", tools=LostRecordTools())
            await acp.send("delta")

            recorded = agent.prompts[0]["session_id"]
            assert [
                event["metadata"][ACPClientMetadataKey.RETIRED]
                for event in acp.last_reply.events
                if event["message_type"] == MessageType.TASK
            ] == [recorded]
