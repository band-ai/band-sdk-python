"""A review must come from the intended peer in the current exchange."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from band.client.rest import ChatMessage
from tests.loaders import load_script_module
from tests.paths import EXAMPLES_ROOT

example = EXAMPLES_ROOT / "devin"
runner = load_script_module(example / "run.py", "devin_run")
server = load_script_module(example / "server.py", "devin_server")


class TestDevinReview:
    @pytest.mark.asyncio
    async def test_inbox_ignores_spoofed_stale_and_non_text_approvals(
        self, mock_rest_client: MagicMock
    ) -> None:
        messages = [
            ChatMessage(
                id=str(index),
                sender_id=sender,
                sender_type="Agent",
                message_type=kind,
                content=content,
            )
            for index, (sender, kind, content) in enumerate(
                [
                    ("other", "text", "APPROVED ABC 413 unrelated"),
                    ("reviewer", "text", "APPROVED ABCD 413 stale"),
                    ("reviewer", "thought", "APPROVED ABC 413 internal"),
                    ("reviewer", "text", "CHANGES ABC use 413"),
                    ("reviewer", "text", "APPROVED ABC HTTP 413"),
                ]
            )
        ]
        mock_rest_client.agent_api_context.get_agent_chat_context.return_value = (
            SimpleNamespace(data=messages)
        )
        reply = await runner.inbox(
            mock_rest_client, "room", "reviewer", "APPROVED", "ABC"
        )
        assert reply == "APPROVED ABC HTTP 413"

    def test_incomplete_feedback_cannot_advance_the_review(self) -> None:
        with pytest.raises(ValueError, match="policy details"):
            runner.check_reply(
                "CHANGES ABC use HTTP 429", "CHANGES", "ABC", "429", "Retry-After"
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["event", "invite"])
    async def test_failed_setup_releases_session_and_keeps_cleanup_ids(
        self,
        failure: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_rest_client: MagicMock,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        server.ROOMS.write_text("previous\n", encoding="utf-8")
        adapter = server.ReviewAdapter("reviewer", rest_client=mock_rest_client)
        invite = mock_rest_client.agent_api_participants.add_agent_chat_participant
        event = mock_rest_client.agent_api_events.create_agent_chat_event
        rejected = event if failure == "event" else invite
        rejected.side_effect = PermissionError("refused")
        with pytest.raises(PermissionError, match="refused"):
            await adapter.create_session()
        assert adapter.get_session_ids() == []
        assert server.ROOMS.read_text(encoding="utf-8").splitlines() == [
            "previous",
            "room-new-123",
        ]
