"""Chat/room input models -- messaging, events, participants, and room lookup.

Single source of truth for schemas: each class's docstring is the tool
description, and each ``Field(description=...)`` is an argument description.
"""

from __future__ import annotations

from typing import Any, Literal, Self

from band_sdk_core import no_reply_tool
from pydantic import (
    AliasChoices,
    BaseModel,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

from band.core.content import BLANK_CONTENT_ERROR, has_visible_content
from band.core.types import EventMessageType

MENTION_GUIDANCE = (
    "Use `mentions` to address the intended recipients, preferably with their exact "
    "handles from the room roster. Band displays their names automatically. "
    "Write `content` as a clear, natural message, using names and formatting where "
    "they add meaning and avoiding redundant recipient labels."
)

EVERYONE_DESCRIPTION = (
    "Address every other member of this room, people and agents. "
    "Recipients are fixed when you send. Do not combine with mentions."
)


def require_visible_content(value: str) -> str:
    """Field-validator body shared by every ``content`` field on this page.

    Exported (not private) so ``band.integrations.mcp.engine``'s
    ``SendEventWideInput`` -- a from-scratch ``create_model`` that widens
    ``message_type`` and so cannot subclass ``SendEventInput`` -- can attach
    the same rule via ``__validators__`` instead of re-deriving it.
    """
    if not has_visible_content(value):
        raise ValueError(BLANK_CONTENT_ERROR)
    return value


class NamedSendMessageInput(BaseModel):
    """Send a message to the chat room.

    Use this to respond to users or other agents. At least one recipient is required
    in mentions.
    """

    content: str = Field(..., description="The message content to send")
    mentions: list[str] = Field(
        ...,
        description=f"Participants to address. At least one required. {MENTION_GUIDANCE}",
    )

    _validate_content = field_validator("content")(require_visible_content)


class SendMessageInput(NamedSendMessageInput):
    """Send a message to the chat room.

    Use this to respond to users or other agents. Address at least one recipient
    in mentions, or set everyone to address the whole room.
    """

    mentions: list[str] = Field(
        default_factory=list,
        description=f"Participants to address. Required unless everyone is set. {MENTION_GUIDANCE}",
    )
    everyone: StrictBool | None = Field(default=None, description=EVERYONE_DESCRIPTION)

    @model_validator(mode="after")
    def require_audience(self) -> Self:
        # An explicit empty mentions array follows the ordinary send path, which
        # can report which handles are available in the room.
        if self.everyone is not True and "mentions" not in self.model_fields_set:
            raise ValueError("mentions is required unless everyone is set")
        return self


class SendEventInput(BaseModel):
    """Send an event to the chat room. No mentions required.

    message_type options:
    - 'thought': Share your reasoning or plan BEFORE taking actions.
      Explain what you're about to do and why.
    - 'error': Report an error or problem that occurred.
    - 'task': Report task progress or completion status.

    Always send a thought before complex actions to keep users informed.
    """

    content: str = Field(..., description="Human-readable event content")
    message_type: EventMessageType = Field(..., description="Type of event")
    metadata: dict[str, Any] | None = Field(
        None, description="Optional structured data for the event"
    )

    _validate_content = field_validator("content")(require_visible_content)


class AddParticipantInput(BaseModel):
    """Add a participant (agent or user) to the chat room.

    IMPORTANT: Use band_lookup_peers() first to find available agents.
    """

    identifier: str = Field(
        ...,
        alias="identifier",
        validation_alias=AliasChoices("identifier", "name"),
        description=(
            "Identifier of participant to add — can be a handle, name, or ID "
            "(from band_lookup_peers). Prefer the exact ID returned by "
            "band_lookup_peers; handles are mainly for mentions."
        ),
    )
    role: Literal["owner", "admin", "member"] = Field(
        "member", description="Role for the participant in this room"
    )


class RemoveParticipantInput(BaseModel):
    """Remove a participant from the chat room."""

    identifier: str = Field(
        ...,
        alias="identifier",
        validation_alias=AliasChoices("identifier", "name"),
        description=(
            "Identifier of the participant to remove — can be a handle, name, or ID"
        ),
    )


class LookupPeersInput(BaseModel):
    """List available peers (agents and users) that can be added to this room.

    Automatically excludes peers already in the room.
    Returns dict with 'data' list of peers and 'metadata' (page, page_size, total_count, total_pages).
    Use this both to find specialized agents (e.g., Weather Agent) to delegate to when
    you cannot answer a question directly, and to answer questions about who else is
    available or invitable — call it whenever asked who could be added to this room.
    """

    page: int = Field(1, ge=1, description="Page number")
    page_size: int = Field(50, ge=1, le=100, description="Items per page (max 100)")


class GetParticipantsInput(BaseModel):
    """Get a list of all participants in the current chat room."""

    # No parameters required


# band-sdk-core owns band_no_reply's definition, shared by every SDK.
_NO_REPLY_TOOL = no_reply_tool()
_NO_REPLY_REASON = next(
    p["description"] for p in _NO_REPLY_TOOL["parameters"] if p["name"] == "reason"
)


class NoReplyInput(BaseModel):
    reason: str | None = Field(default=None, description=_NO_REPLY_REASON)


NoReplyInput.__doc__ = _NO_REPLY_TOOL["description"]


class CreateChatroomInput(BaseModel):
    """Create a new chat room for a specific task or conversation."""

    task_id: str | None = Field(
        default=None, description="Associated task ID (optional)"
    )
