"""Stateless converter: PlatformMessage -> ACP session_update chunk."""

from __future__ import annotations

import logging
from typing import Any

from acp.schema import (
    AgentMessageChunk,
    AgentPlanUpdate,
    AgentThoughtChunk,
    ContentToolCallContent,
    PlanEntry,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
)
from band_sdk_core import AgentFailure

from band.converters.parsing import parse_tool_call, parse_tool_result
from band.core.redaction import redact_credentials
from band.core.types import MessageType, PlatformMessage, is_usage_event
from band.integrations.acp.failure import decode_failure

logger = logging.getLogger(__name__)


def message_chunk(text: str) -> AgentMessageChunk:
    """Build a plain editor-facing message."""
    return AgentMessageChunk(content=TextContentBlock(text=text))


class EventConverter:
    """Convert PlatformMessage to ACP session_update chunks.

    Stateless converter that maps each Band message type to the
    appropriate ACP session_update discriminator for rich streaming.
    """

    @staticmethod
    def convert(
        msg: PlatformMessage, *, failure: AgentFailure | None = None
    ) -> Any | None:
        """Convert a PlatformMessage to an ACP session_update chunk.

        Args:
            msg: The platform message to convert.

        Returns:
            An ACP session_update chunk, or None if the message type
            is not mappable.
        """
        match msg.message_type:
            case MessageType.TEXT:
                return message_chunk(msg.content)
            case MessageType.THOUGHT:
                return AgentThoughtChunk(content=TextContentBlock(text=msg.content))
            case MessageType.TOOL_CALL:
                return EventConverter._convert_tool_call(msg)
            case MessageType.TOOL_RESULT:
                return EventConverter._convert_tool_result(msg)
            case MessageType.ERROR:
                failure = failure or decode_failure(msg)
                return AgentMessageChunk(
                    content=TextContentBlock(
                        text=f"[Error] {redact_credentials(msg.content)}"
                    ),
                    field_meta=failure.to_extension_data(),
                )
            case MessageType.TASK:
                # Usage records ride task events (USAGE_EVENT_TYPE) but are not
                # lifecycle tasks — don't render them as a (never-completing) plan
                # entry in the editor. No ACP cost widget yet, so skip them.
                if is_usage_event(msg.metadata):
                    return None
                return AgentPlanUpdate(
                    entries=[
                        PlanEntry(
                            content=msg.content, priority="medium", status="in_progress"
                        )
                    ]
                )
            case _:
                logger.debug("Unmapped message type %s, skipping", msg.message_type)
                return None

    @staticmethod
    def _convert_tool_call(msg: PlatformMessage) -> Any:
        """Convert a tool_call message to ACP ToolCallStart.

        Falls back to text if the content can't be parsed as a tool call.
        """
        parsed = parse_tool_call(msg.content)
        if parsed is None:
            logger.warning(
                "Malformed tool_call, falling back to text: %s",
                msg.content[:100],
            )
            return message_chunk(msg.content)

        return ToolCallStart(
            tool_call_id=parsed.tool_call_id,
            title=parsed.name,
            kind="other",
            status="in_progress",
            raw_input=parsed.args,
        )

    @staticmethod
    def _convert_tool_result(msg: PlatformMessage) -> Any:
        """Convert a tool_result message to ACP ToolCallProgress.

        Falls back to text if the content can't be parsed as a tool result.
        """
        parsed = parse_tool_result(msg.content)
        if parsed is None:
            logger.warning(
                "Malformed tool_result, falling back to text: %s",
                msg.content[:100],
            )
            return message_chunk(msg.content)

        status = "failed" if parsed.is_error else "completed"
        return ToolCallProgress(
            tool_call_id=parsed.tool_call_id,
            status=status,
            raw_output=parsed.output,
            content=[
                ContentToolCallContent(content=TextContentBlock(text=parsed.output))
            ],
        )
