"""The room tools fake observes the real audience refusal rules."""

from __future__ import annotations

from unittest.mock import ANY

import pytest

from band.core.exceptions import BandToolError
from band.runtime.participants import BOTH_AUDIENCES_ERROR, NO_ONE_ELSE_ERROR
from band.runtime.tools import DEFAULT_FILE_CAPTION
from band.testing.fake_tools import FakeAgentTools
from tests.testing.support import seeded_participant


class TestFakeEveryone:
    @pytest.mark.parametrize(
        ("ids", "mentions", "error", "reason"),
        [
            (["me", "a"], ["a"], BandToolError, BOTH_AUDIENCES_ERROR),
            (["me"], None, BandToolError, NO_ONE_ELSE_ERROR),
            (["a"], None, ValueError, "verify room participants"),
            (["me", "a", "a"], None, ValueError, "duplicate identities"),
            (["me", " "], None, ValueError, "empty identity"),
        ],
    )
    async def test_refuses_unusable_audiences_without_recording_a_send(
        self,
        ids: list[str],
        mentions: list[str] | None,
        error: type[Exception],
        reason: str,
    ) -> None:
        tools = FakeAgentTools(
            agent_id="me",
            participants=[seeded_participant(identity) for identity in ids],
        )

        with pytest.raises(error, match=reason):
            await tools.send_message("hi", mentions, everyone=True)

        assert tools.messages_sent == []

    async def test_send_room_file_records_expansion(self) -> None:
        tools = FakeAgentTools(
            agent_id="me",
            participants=[
                seeded_participant("b", handle="bob"),
                seeded_participant("me"),
                seeded_participant("a", handle="alice"),
            ],
        )

        result = await tools.send_room_file("hi", "f.txt", everyone=True)

        assert result == {"attachment": ANY, "message_id": "msg-0"}
        assert tools.files == [result["attachment"]]
        assert tools.messages_sent == [
            {
                "id": "msg-0",
                "content": DEFAULT_FILE_CAPTION.format(filename="f.txt"),
                "mentions": [
                    {"id": "b", "handle": "bob"},
                    {"id": "a", "handle": "alice"},
                ],
            }
        ]

    @pytest.mark.parametrize(
        ("ids", "mentions", "reason"),
        [(["me"], None, NO_ONE_ELSE_ERROR), (["me", "a"], ["a"], BOTH_AUDIENCES_ERROR)],
    )
    async def test_send_room_file_refusal_records_no_file(
        self, ids: list[str], mentions: list[str] | None, reason: str
    ) -> None:
        tools = FakeAgentTools(
            agent_id="me",
            participants=[seeded_participant(identity) for identity in ids],
        )

        with pytest.raises(BandToolError, match=reason):
            await tools.send_room_file("hi", "f.txt", mentions=mentions, everyone=True)

        assert tools.files == []
        assert tools.messages_sent == []
