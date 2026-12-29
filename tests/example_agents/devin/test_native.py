"""The CLI runner must follow the configured room and the actual exchange."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.example_agents.devin.kit import history, runner
from tests.support.restdoubles import make_participant_mock


class TestNative:
    def test_plugin_room_comes_from_the_same_file_as_devin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("BAND_MCP_ROOM_ID", "other")
        Path("mcp.env").write_text(
            "BAND_AGENT_KEY=test\nBAND_BASE_URL=https://band.invalid\nBAND_MCP_ROOM_ID=room\n"
        )
        assert runner.PluginSettings.from_file().band_mcp_room_id == "room"

    def test_quoted_approval_is_not_a_verdict(self) -> None:
        with pytest.raises(ValueError, match="APPROVED"):
            runner.check_reply(
                "CHANGES ABC use 413 before I can say APPROVED ABC",
                "APPROVED",
                "ABC",
                "413",
            )

    @pytest.mark.asyncio
    @pytest.mark.looptime
    @pytest.mark.parametrize("page_start", [1, 3], ids=["same-page", "across-pages"])
    async def test_waits_for_approval_after_the_revision_on_last_page(
        self, mock_rest_client: MagicMock, page_start: int
    ) -> None:
        messages = history(
            ("reviewer", "text", "CHANGES XYZ use 413"),
            ("reviewer", "text", "APPROVED ABC 413 premature"),
            ("devin", "text", "[revision ABC] HTTP 413"),
            ("other", "text", "APPROVED ABC 413 unrelated"),
            ("reviewer", "text", "APPROVED ABCD 413 stale"),
            ("reviewer", "thought", "APPROVED ABC 413 internal"),
            ("reviewer", "text", "CHANGES XYZ use 413"),
            ("reviewer", "text", "APPROVED ABC HTTP 413"),
        )
        fetch = mock_rest_client.agent_api_context.get_agent_chat_context
        last = SimpleNamespace(has_more=False, next_cursor=None)
        fetch.side_effect = [
            SimpleNamespace(
                data=messages[:page_start],
                metadata=SimpleNamespace(has_more=True, next_cursor="next"),
            ),
            SimpleNamespace(data=messages[page_start:-1], metadata=last),
            SimpleNamespace(data=messages[page_start:], metadata=last),
        ]
        reply = await runner.inbox(
            mock_rest_client, "room", "reviewer", "APPROVED", "ABC", "devin"
        )
        assert reply == "APPROVED ABC HTTP 413"
        assert [request.kwargs.get("cursor") for request in fetch.await_args_list] == [
            None,
            "next",
            "next",
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cursor", [None, "next"], ids=["missing", "repeated"])
    async def test_rejects_a_page_that_cannot_advance(
        self, mock_rest_client: MagicMock, cursor: str | None
    ) -> None:
        fetch = mock_rest_client.agent_api_context.get_agent_chat_context
        fetch.side_effect = [
            SimpleNamespace(
                data=[], metadata=SimpleNamespace(has_more=True, next_cursor=value)
            )
            for value in ("next", cursor)
        ]
        with pytest.raises(ValueError, match="did not advance"):
            await runner.inbox(
                mock_rest_client, "room", "reviewer", "APPROVED", "ABC", "devin"
            )

    def test_incomplete_feedback_cannot_advance_the_review(self) -> None:
        with pytest.raises(ValueError, match="policy details"):
            runner.check_reply(
                "CHANGES ABC use HTTP 429", "CHANGES", "ABC", "429", "Retry-After"
            )

    @pytest.mark.asyncio
    async def test_revision_uses_the_review_and_waits_for_approval(
        self, mock_rest_client: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        rest = mock_rest_client
        rest.agent_api_identity.get_agent_me.return_value.data.id = "devin"
        rest.agent_api_participants.list_agent_chat_participants.return_value.data = [
            make_participant_mock(
                "reviewer", "Reviewer", "Agent", handle="api-reviewer"
            )
        ]
        feedback = "@owner/devin CHANGES ABC use 413 before I can say APPROVED ABC"
        messages = history(
            ("devin", "text", "[review ABC] HTTP 500"),
            ("reviewer", "text", feedback),
            ("devin", "text", "[revision ABC] HTTP 413"),
            ("reviewer", "text", "APPROVED ABC HTTP 413"),
        )
        rest.agent_api_context.get_agent_chat_context.side_effect = [
            SimpleNamespace(data=messages[:2]),
            SimpleNamespace(data=messages),
        ]
        turn = AsyncMock(side_effect=["draft sent", "revision sent"])
        caplog.set_level("INFO", logger=runner.__name__)
        await runner.native(rest, "room", "reviewer", "ABC", turn)

        draft, revision = turn.await_args_list
        assert "@api-reviewer" in draft.args[0]
        assert "[review ABC]" in draft.args[0]
        assert feedback in revision.args[0]
        assert "[revision ABC]" in revision.args[0]
        assert revision.kwargs == {"followup": True}
        assert caplog.messages == [
            "Reviewer CHANGES ABC — 413",
            "Reviewer APPROVED ABC — 413",
        ]

    @pytest.mark.asyncio
    @pytest.mark.looptime
    async def test_rejected_revision_ends_polling(
        self, mock_rest_client: MagicMock
    ) -> None:
        fetch = mock_rest_client.agent_api_context.get_agent_chat_context
        fetch.return_value = SimpleNamespace(
            data=history(
                ("devin", "text", "[revision ABC] HTTP 500"),
                ("reviewer", "text", "CHANGES ABC use 413"),
            ),
            metadata=SimpleNamespace(has_more=False, next_cursor=None),
        )
        with pytest.raises(ValueError, match="returned CHANGES ABC"):
            await runner.inbox(
                mock_rest_client, "room", "reviewer", "APPROVED", "ABC", "devin"
            )
        assert fetch.await_count == 1
