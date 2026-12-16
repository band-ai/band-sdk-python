"""The room tools fake observes the real audience refusal rules."""

from __future__ import annotations

import pytest

from band.core.exceptions import BandToolError
from band.runtime.participants import BOTH_AUDIENCES_ERROR, NO_ONE_ELSE_ERROR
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
