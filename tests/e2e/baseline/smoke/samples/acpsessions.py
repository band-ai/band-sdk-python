"""Read native ACP session identities from persisted task events."""

from __future__ import annotations

from band.converters.acp_client import ACP_CLIENT_RESUME_RECORD
from band.core.types import metadata_to_dict
from tests.e2e.baseline.toolkit.observations.events import Events


def room_session_id(tasks: Events, room_id: str) -> str:
    """Require a canonical native session record for this room."""
    candidates = ACP_CLIENT_RESUME_RECORD.candidates(
        {
            "message_type": task.message_type,
            "content": task.content,
            "metadata": metadata_to_dict(task.metadata),
        }
        for task in tasks
    )
    assert room_id in candidates, f"No native session record for room {room_id}"
    return candidates[room_id]
