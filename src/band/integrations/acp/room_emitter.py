"""Live, causally-ordered emission of one ACP turn's output to a Band room."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Self

from band_sdk_core import AgentFailure

from band.core.content import has_visible_content
from band.core.protocols import AgentToolsProtocol, send_event_safe
from band.core.types import Emit, MessageType, PermissionEventKey
from band.integrations.acp.types import (
    ACP_FAILURE_PROVIDER,
    REFUSAL_FAILURE_CODE,
    REFUSAL_FAILURE_MESSAGE,
    ACPToolActivity,
    ACPToolCall,
    ACPToolResult,
    ChunkType,
    CollectedChunk,
    ToolStatus,
)
from band.runtime.activity import UNKNOWN_ACTIVITY_TOOL_NAME, retain_request_permission
from band.runtime.activity.toolactivity import (
    end_activity,
    rename_native_tool_activity,
    start_native_tool_activity,
)
from band.runtime.tools import TurnEffect, turn_effect

logger = logging.getLogger(__name__)


class RoomTurnEmitter:
    """Posts one ACP turn's output to a Band room in causal order.

    A turn's events arrive as a live stream — ``emit`` is called per finalized
    chunk — so they interleave correctly with the two things that already post
    mid-turn: a denied-permission pair (``open_permission``) and a Band messaging
    tool's own room post (a remote/injected band-mcp calling the REST API as it
    runs). Every tool call is narrated (thought, tool_call, tool_result, plan) as
    it arrives — including Band messaging tools, so a call to ``band_send_message``
    shows its real ``tool_call``/``tool_result`` straddling the message it posts,
    with no special-casing needed. The ordering is enforced upstream by
    ``ACPCollectingClient``'s per-session lock — ``emit`` is never entered
    concurrently for one session. The assistant's text reply is held until close,
    because whether to relay it depends on whether the whole turn already replied
    or declined via a Band tool — if so the text would duplicate the reply already
    in the room.

    On clean close, held text is optional thought telemetry unless a tool
    replied or declined. A prompt the agent refused instead fails the turn
    with that text, unless the turn already replied or declined; runtime
    judging may subsequently report a missing reply. The session's resume
    record is state, not narration, so the adapter posts it after the close,
    outside this emitter.

    Which narration kinds reach the room is controlled by the emit set passed
    at construction (``None``: all kinds — the historical default). The tool
    calls the agent runs show as the turn's activity whatever that set is.
    """

    def __init__(
        self,
        tools: AgentToolsProtocol,
        *,
        emit: frozenset[Emit] | None = None,
        records_tool_effects: bool = False,
        activity_name: Callable[[ACPToolActivity], str | None] | None = None,
    ) -> None:
        """``records_tool_effects``: the turn's tools run out of process, so
        each completed call's effect is recorded on the turn from the stream.

        Those effects are staged and reach the turn only when the prompt closes
        successfully: a rejected, timed-out or cancelled prompt owns none of
        the work streamed during it, which may belong to another turn.
        """
        self._tools = tools
        self._activity_name = activity_name
        self._local_calls: set[str] = set()
        self._records_tool_effects = records_tool_effects
        # ``None``: post every kind (the historical behavior). Adapters pass
        # their resolved ``features.emit`` so a caller's ``emit=`` narrowing
        # reaches the room sink.
        self._emit = frozenset(emit) if emit is not None else frozenset(Emit)
        self._pending_text: list[str] = []
        self._staged_effects: list[TurnEffect] = []
        self._refused = False

    def refused(self) -> None:
        """Record that the agent refused the prompt, for the close to report."""
        self._refused = True

    async def emit(self, chunk: CollectedChunk) -> None:
        self._stage_tool_outcome(chunk)
        match chunk.chunk_type:
            case ChunkType.TEXT:
                if chunk.content:
                    self._pending_text.append(chunk.content)
            case ChunkType.THOUGHT:
                if Emit.THOUGHTS not in self._emit:
                    return
                await self._tools.send_event(
                    content=chunk.content,
                    message_type="thought",
                    metadata=chunk.metadata,
                )
            case ChunkType.TOOL_CALL | ChunkType.TOOL_RESULT:
                if Emit.TOOL_CALLS not in self._emit:
                    return
                await self._tools.send_event(
                    content=self._tool_event_content(chunk),
                    message_type=chunk.chunk_type,
                    metadata=chunk.metadata,
                )
            case ChunkType.PLAN:
                if Emit.TASK_EVENTS not in self._emit:
                    return
                await self._tools.send_event(
                    content=chunk.content,
                    message_type="task",
                    metadata=chunk.metadata,
                )
            case _:
                logger.warning(
                    "Unhandled ACP chunk type %r; not posting to the room",
                    chunk.chunk_type,
                )

    def _native_name(self, call: ACPToolActivity) -> str | None:
        if call.tool_call_id in self._local_calls:
            return None
        name = (
            self._activity_name(call)
            if self._activity_name
            else UNKNOWN_ACTIVITY_TOOL_NAME
        )
        if name is None:
            self._local_calls.add(call.tool_call_id)
        return name

    async def tool_started(self, call: ACPToolActivity) -> None:
        if (name := self._native_name(call)) is not None:
            await start_native_tool_activity(self._tools, call.tool_call_id, name)

    async def tool_updated(self, call: ACPToolActivity) -> None:
        name = self._native_name(call)
        if name is None:
            await end_activity(self._tools, call.tool_call_id)
        else:
            await rename_native_tool_activity(self._tools, call.tool_call_id, name)

    async def tool_ended(self, tool_call_id: str) -> None:
        await end_activity(self._tools, tool_call_id)

    def _stage_tool_outcome(self, chunk: CollectedChunk) -> None:
        """Stage successful external effects until the prompt closes cleanly."""
        if not self._records_tool_effects:
            return
        match chunk.tool:
            case ACPToolCall(name=name) | ACPToolResult(call=ACPToolCall(name=name)):
                if chunk.metadata.get("status") == ToolStatus.COMPLETED:
                    self._staged_effects.append(turn_effect(name))

    def _tool_event_content(self, chunk: CollectedChunk) -> str:
        """Serialize normalized tool activity for room persistence."""
        if isinstance(chunk.tool, (ACPToolCall, ACPToolResult)):
            return chunk.tool.room_event().model_dump_json()
        raise RuntimeError("ACP tool chunk is missing normalized tool activity")

    def retain_manual_request(self) -> None:
        retain_request_permission(self._tools)

    async def open_permission(
        self,
        *,
        call: ACPToolCall,
        session_id: str,
        outcome: str,
    ) -> None:
        """Post a denied permission request as a ``tool_call``/``tool_result`` pair.

        Only called for a denied request: the tool never runs, so there is no
        execution frame to show it happened — this synthetic pair is the only
        record. An approved request grants silently; if the tool then executes,
        its own real ``tool_call``/``tool_result`` narrate it like any other tool.
        The pair is part of tool-call narration, so it is suppressed when
        ``Emit.TOOL_CALLS`` is not in the emitter's emit set.
        """
        if Emit.TOOL_CALLS not in self._emit:
            return
        metadata: dict[str, object] = {
            PermissionEventKey.REQUEST: True,
            PermissionEventKey.TOOL_NAME: call.name,
            PermissionEventKey.TOOL_CALL_ID: call.tool_call_id,
            "acp_session_id": session_id,
            PermissionEventKey.AUTO_ALLOWED: False,
        }
        await self._tools.send_event(
            content=call.room_event().model_dump_json(),
            message_type="tool_call",
            metadata=metadata,
        )
        result = ACPToolResult(
            call=call,
            output=f"Permission {outcome}",
            status=ToolStatus.FAILED,
        )
        await self._tools.send_event(
            content=result.room_event().model_dump_json(),
            message_type="tool_result",
            metadata={**metadata, PermissionEventKey.OUTCOME: outcome},
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        # A failed turn is handled by on_message (error event + respawn); the
        # held text is not posted.
        if exc_type is not None:
            return False
        for effect in self._staged_effects:
            self._tools.turn.record(effect)
        text = "\n\n".join(self._pending_text)
        if self._refused:
            await self._report_refusal(text)
        elif (
            not self._tools.turn.replied
            and Emit.THOUGHTS in self._emit
            and has_visible_content(text)
        ):
            await send_event_safe(
                self._tools,
                content=text,
                message_type=MessageType.THOUGHT,
                log_label="ACP closing thought",
            )
        return False

    async def _report_refusal(self, text: str) -> None:
        """Fail a refused turn with the agent's text unless it is complete.

        A turn that already replied or declined is complete.
        """
        if self._tools.turn.replied:
            return
        await self._tools.send_failure(
            AgentFailure(
                ACP_FAILURE_PROVIDER,
                text if has_visible_content(text) else REFUSAL_FAILURE_MESSAGE,
                REFUSAL_FAILURE_CODE,
            )
        )
