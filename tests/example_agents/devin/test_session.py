"""Every ACP session must invite the reviewer and retain its room for cleanup."""

from __future__ import annotations

from operator import attrgetter
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from band.client.rest import ParticipantRequest
from tests.example_agents.devin.kit import server


class TestSession:
    @pytest.mark.asyncio
    async def test_invites_reviewer_to_recorded_room(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_rest_client: MagicMock,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        adapter = server.ReviewAdapter("reviewer", rest_client=mock_rest_client)

        session = await adapter.create_session()

        [room] = server.ROOMS.read_text(encoding="utf-8").splitlines()
        assert adapter.get_session_for_room(room) == session
        invite = mock_rest_client.agent_api_participants.add_agent_chat_participant
        invite.assert_awaited_once_with(
            chat_id=room,
            participant=ParticipantRequest(participant_id="reviewer", role="member"),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "operation",
        [
            "agent_api_events.create_agent_chat_event",
            "agent_api_participants.add_agent_chat_participant",
        ],
    )
    async def test_failed_setup_releases_session_and_keeps_cleanup_ids(
        self,
        operation: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_rest_client: MagicMock,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        server.ROOMS.write_text("previous\n", encoding="utf-8")
        adapter = server.ReviewAdapter("reviewer", rest_client=mock_rest_client)
        attrgetter(operation)(mock_rest_client).side_effect = PermissionError("refused")
        with pytest.raises(PermissionError, match="refused"):
            await adapter.create_session()
        assert adapter.get_session_ids() == []
        assert server.ROOMS.read_text(encoding="utf-8").splitlines() == [
            "previous",
            "room-new-123",
        ]
