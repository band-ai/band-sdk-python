"""The ``/<word>`` room commands the Claude SDK adapter handles itself."""

from __future__ import annotations

from enum import StrEnum


class ClaudeSDKCommand(StrEnum):
    """The `/<word>` room commands handled locally instead of sent to Claude --
    the single source for parsing, dispatch, and room-facing prompt text."""

    APPROVE = "approve"
    DECLINE = "decline"
    APPROVALS = "approvals"
    STATUS = "status"


# Commands recognised as local (not forwarded to Claude)
APPROVAL_COMMANDS = frozenset(
    {ClaudeSDKCommand.APPROVE, ClaudeSDKCommand.DECLINE, ClaudeSDKCommand.APPROVALS}
)

# Membership by plain string: Python 3.11's Enum rejects `"word" in ClaudeSDKCommand`.
LOCAL_COMMANDS = frozenset(ClaudeSDKCommand)
