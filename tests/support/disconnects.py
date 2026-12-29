"""How the platform ends a socket, and the reasons a session records."""

from __future__ import annotations

from typing import Any

from band_sdk_core import DeadReason

from band.client.streaming import WebSocketDisconnectReason
from band.client.streaming.disconnect import TerminalReason
from band.client.streaming.session_decider import (
    RAPID_DISCONNECT_MESSAGE,
    closed_message,
)

# The platform's eviction of an older same-key session (``agent_control``
# ``supersede``), as the wire carries it.
TERMINAL_SUPERSEDE: dict[str, Any] = {
    "reason": "session.already_connected",
    "message": "Superseded by a newer session",
    "retryable": False,
    "retry_after": 15,
    "target_socket_id": "agent_socket:agent-123",
    "correlation_id": "evict-1",
}


# The same push, were the platform to let the evicted session retry.
RETRYABLE_SUPERSEDE: dict[str, Any] = {
    **TERMINAL_SUPERSEDE,
    "retryable": True,
    "retry_after": 20,
}


# The reason a session ended by ``TERMINAL_SUPERSEDE`` records.
SUPERSEDED = WebSocketDisconnectReason(
    **TERMINAL_SUPERSEDE, dead_reason=DeadReason.Classified
)


# The reasons the session records when it ends a live socket on its own.
CLOSED_1008 = WebSocketDisconnectReason(
    reason=TerminalReason.SOCKET_CLOSED,
    message=closed_message(1008),
    retryable=False,
    dead_reason=DeadReason.Classified,
)


KEPT_DROPPING = WebSocketDisconnectReason(
    reason=TerminalReason.RAPID_DISCONNECT,
    message=RAPID_DISCONNECT_MESSAGE,
    retryable=False,
    dead_reason=DeadReason.RapidDisconnect,
)
