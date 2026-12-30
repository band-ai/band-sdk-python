"""History converter for ACP client adapter."""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from band.converters.helpers import build_replay_messages
from band.core.protocols import HistoryConverter
from band.runtime.sessionresume import ResumeRecord

if TYPE_CHECKING:
    from band.integrations.acp.client_types import ACPClientSessionState

logger = logging.getLogger(__name__)


class ACPClientMetadataKey(StrEnum):
    """Metadata keys of the ACP client adapter's resume record."""

    ROOM = "acp_client_room_id"
    SESSION = "acp_client_session_id"
    RETIRED = "acp_client_retired_session_id"


ACP_CLIENT_RESUME_RECORD = ResumeRecord(
    label="ACP client session",
    room_key=ACPClientMetadataKey.ROOM,
    session_key=ACPClientMetadataKey.SESSION,
)


def retirement_metadata(room_id: str, session_id: str) -> dict[str, str]:
    """The metadata of a resume record saying ``session_id`` was replaced.

    It is posted before the replacement has a record of its own, so a restart
    in between replays the transcript rather than restoring the old session.
    """
    return {
        ACPClientMetadataKey.ROOM: room_id,
        ACPClientMetadataKey.RETIRED: session_id,
    }


def _retired_sessions(raw: list[dict[str, Any]]) -> set[str]:
    return {
        metadata[ACPClientMetadataKey.RETIRED]
        for message in raw
        if ACP_CLIENT_RESUME_RECORD.matches(message)
        and (metadata := message.get("metadata") or {}).get(
            ACPClientMetadataKey.RETIRED
        )
    }


class ACPClientHistoryConverter(HistoryConverter["ACPClientSessionState"]):
    """Extracts room-to-session resume candidates plus a replayable transcript.

    The candidates are the newest ``ACP_CLIENT_RESUME_RECORD`` per room, unless
    another record says that session was retired; the adapter validates each
    with the connected ACP agent before reusing it.

    It also renders the room's text messages as replay lines (the adapter's
    fallback context when no persisted session can be restored); the adapter's
    own narration events (thought/tool_call/tool_result/task) are excluded.
    """

    def convert(self, raw: list[dict[str, Any]]) -> ACPClientSessionState:
        """Extract ACP client session state from platform history.

        Args:
            raw: Platform history from format_history_for_llm().

        Returns:
            ACPClientSessionState with room-to-session resume candidates and
            the room's replayable text transcript.
        """
        # band.integrations.acp.client_types imports client_runtime, which
        # imports the optional `acp` extra (agent-client-protocol) at module
        # top level — deferred so this converter stays importable without it.
        from band.integrations.acp.client_types import (  # noqa: PLC0415
            ACPClientSessionState,
        )

        retired = _retired_sessions(raw)
        room_to_session = {
            room: session
            for room, session in ACP_CLIENT_RESUME_RECORD.candidates(raw).items()
            if session not in retired
        }
        state = ACPClientSessionState(
            room_to_session=room_to_session,
            replay_messages=build_replay_messages(raw),
        )

        logger.debug(
            "Converted ACP client history: %d room-session candidates, %d replay lines",
            len(room_to_session),
            len(state.replay_messages),
        )

        return state
