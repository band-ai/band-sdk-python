"""Everyone uses a complete roster and explicit sender context."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from band.runtime.tools.human import HumanTools
from tests.runtime.humantools.kit import (
    AGENT,
    ALICE,
    BOB,
    OWNER,
    ROOM_ID,
    assert_mentions,
    assert_no_reads,
    assert_no_send,
    rest_with_roster,
)


@pytest.mark.asyncio
class TestHumanEveryone:
    async def test_excludes_owner(self) -> None:
        rest = rest_with_roster(OWNER, ALICE, AGENT, BOB)
        reply = await HumanTools(rest, acting_agent_id=None).send_my_chat_message(
            ROOM_ID, "hi", everyone=True
        )
        assert reply is rest.human_api_messages.send_my_chat_message.return_value
        assert_mentions(
            rest, [(ALICE.id, "Alice"), (AGENT.id, "Scout"), (BOB.id, "Bob")]
        )

    @pytest.mark.parametrize("acting_id", [AGENT.id, "agent-outside-the-room"])
    async def test_excludes_the_verified_acting_agent_if_present(
        self, acting_id: str
    ) -> None:
        rest = rest_with_roster(OWNER, AGENT, ALICE, BOB)
        tools = HumanTools(rest, acting_agent_id=AsyncMock(return_value=acting_id))
        await tools.send_my_chat_message(ROOM_ID, "hi", everyone=True)
        allowed = [(AGENT.id, "Scout"), (ALICE.id, "Alice"), (BOB.id, "Bob")]
        assert_mentions(rest, [entry for entry in allowed if entry[0] != acting_id])

    async def test_roster_read_sends_no_paging_parameters(self) -> None:
        extra = [SimpleNamespace(id=f"a-{n}", name=f"Member {n}") for n in range(29)]
        rest = rest_with_roster(OWNER, *extra)
        await HumanTools(rest, acting_agent_id=None).send_my_chat_message(
            ROOM_ID, "hi", everyone=True
        )
        rest.human_api_participants.list_my_chat_participants.assert_awaited_once_with(
            chat_id=ROOM_ID
        )
        assert_mentions(rest, [(row.id, row.name) for row in extra])

    @pytest.mark.parametrize(
        ("arguments", "fragment"),
        [
            ({"recipients": "Alice", "everyone": True}, "Give recipients or everyone"),
            ({"everyone": "true"}, "everyone must be a boolean"),
            ({"everyone": 1}, "everyone must be a boolean"),
            ({"everyone": None}, "everyone must be a boolean"),
            ({"everyone": True}, "Can't verify who's sending for you"),
        ],
    )
    async def test_refuses_ambiguous_or_malformed_requests_before_reads(
        self, arguments: dict[str, object], fragment: str
    ) -> None:
        rest = rest_with_roster(OWNER, ALICE)
        result = await HumanTools(rest).send_my_chat_message(ROOM_ID, "hi", **arguments)
        assert result.startswith(f"Error: {fragment}")
        assert_no_reads(rest)
        assert_no_send(rest)

    @pytest.mark.parametrize(
        ("rows", "reason"),
        [
            (None, "Participant snapshot is missing or empty"),
            ([], "Participant snapshot is missing or empty"),
            (
                [OWNER, ALICE, ALICE],
                "Participant snapshot contains duplicate identities",
            ),
            ([ALICE], "Couldn't verify room participants. Try again."),
            (
                [OWNER, SimpleNamespace(id=" ")],
                "Participant snapshot contains an empty identity",
            ),
            (
                [OWNER, SimpleNamespace(id=None)],
                "Participant snapshot contains an empty identity",
            ),
            ([OWNER], "No one else is in this room."),
        ],
    )
    async def test_refuses_unusable_roster(
        self, rows: list[SimpleNamespace] | None, reason: str
    ) -> None:
        rest = rest_with_roster()
        rest.human_api_participants.list_my_chat_participants.return_value = (
            SimpleNamespace(data=rows, metadata=None)
        )
        result = await HumanTools(rest, acting_agent_id=None).send_my_chat_message(
            ROOM_ID, "hi", everyone=True
        )
        assert result == f"Error: {reason}"
        assert_no_send(rest)

    @pytest.mark.parametrize(
        "metadata",
        [
            SimpleNamespace(has_more=True),
            SimpleNamespace(next_cursor="continue"),
            SimpleNamespace(total_pages=2),
            SimpleNamespace(page=2),
            SimpleNamespace(total_count=3),
        ],
    )
    async def test_refuses_partial_roster(self, metadata: SimpleNamespace) -> None:
        rest = rest_with_roster(OWNER, ALICE)
        rest.human_api_participants.list_my_chat_participants.return_value.metadata = (
            metadata
        )
        result = await HumanTools(rest, acting_agent_id=None).send_my_chat_message(
            ROOM_ID, "hi", everyone=True
        )
        assert result == "Error: Participant snapshot is incomplete"
        assert_no_send(rest)

    @pytest.mark.parametrize(
        "identity", [None, "", " ", f" {AGENT.id}", f"{AGENT.id}\n", 42, OWNER.id]
    )
    async def test_refuses_malformed_acting_identity(self, identity: object) -> None:
        rest = rest_with_roster(OWNER, ALICE)
        result = await HumanTools(
            rest, acting_agent_id=AsyncMock(return_value=identity)
        ).send_my_chat_message(ROOM_ID, "hi", everyone=True)
        assert result.startswith("Error: Can't verify who's sending for you")
        rest.human_api_participants.list_my_chat_participants.assert_not_awaited()
        assert_no_send(rest)

    @pytest.mark.parametrize(
        "profile", [None, SimpleNamespace(), SimpleNamespace(id=" ")]
    )
    async def test_refuses_unknown_owner_id(
        self, profile: SimpleNamespace | None
    ) -> None:
        rest = rest_with_roster(OWNER, ALICE)
        rest.human_api_profile.get_my_profile.return_value = SimpleNamespace(
            data=profile
        )
        result = await HumanTools(rest, acting_agent_id=None).send_my_chat_message(
            ROOM_ID, "hi", everyone=True
        )
        assert result == "Error: Can't address everyone because your own ID is unknown."
        assert_no_send(rest)

    async def test_profile_read_failure_propagates(self) -> None:
        rest = rest_with_roster(OWNER, ALICE)
        rest.human_api_profile.get_my_profile.side_effect = RuntimeError(
            "profile failed"
        )
        with pytest.raises(RuntimeError, match="profile failed"):
            await HumanTools(rest, acting_agent_id=None).send_my_chat_message(
                ROOM_ID, "hi", everyone=True
            )
        assert_no_send(rest)

    async def test_acting_agent_read_failure_propagates(self) -> None:
        rest = rest_with_roster(OWNER, ALICE)
        tools = HumanTools(
            rest, acting_agent_id=AsyncMock(side_effect=RuntimeError("identity failed"))
        )
        with pytest.raises(RuntimeError, match="identity failed"):
            await tools.send_my_chat_message(ROOM_ID, "hi", everyone=True)
        assert_no_send(rest)

    async def test_roster_read_failure_propagates(self) -> None:
        rest = rest_with_roster(OWNER, ALICE)
        rest.human_api_participants.list_my_chat_participants.side_effect = (
            RuntimeError("roster failed")
        )
        with pytest.raises(RuntimeError, match="roster failed"):
            await HumanTools(rest, acting_agent_id=None).send_my_chat_message(
                ROOM_ID, "hi", everyone=True
            )
        assert_no_send(rest)
