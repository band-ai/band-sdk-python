"""Route a sub-Crew's visible sends through the turn's side-effect executor."""

from __future__ import annotations

import logging
from typing import Any

from band.adapters.crewai_flow.sideeffects import SideEffectExecutor
from band.converters.crewai_flow import (
    CrewAIFlowRunStatus,
    CrewAIFlowSessionState,
    CrewAIFlowSideEffectState,
    CrewAIFlowStage,
)
from band.core.exceptions import BandToolError
from band.core.protocols import AgentToolsProtocol

logger = logging.getLogger(__name__)


class CrewAIFlowSubCrewReporter:
    """``CrewAIToolReporter`` that routes sub-Crew visible sends via executor."""

    def __init__(
        self,
        *,
        executor: SideEffectExecutor,
        run_id: str,
        state: CrewAIFlowSessionState,
    ) -> None:
        self._executor = executor
        self._run_id = run_id
        self._state = state

    async def execute_send_message(
        self,
        tools: AgentToolsProtocol,
        content: str,
        mentions: list[str],
    ) -> None:
        key = self._executor.next_subcrew_key()
        existing = self._existing_side_effect(key)
        if existing is not None:
            if existing.message_id is not None:
                logger.debug("Skipping duplicate sub-Crew side effect %s", key)
                return
            await self._executor._record_indeterminate(side_effect_key=key)
            raise BandToolError(
                f"sub-Crew side effect {key} was reserved but not confirmed"
            )

        reservation = await self._executor._send_event(
            content=f"reserve:{key}",
            message_type="task",
            metadata=self._subcrew_envelope(
                status=CrewAIFlowRunStatus.SIDE_EFFECT_RESERVED,
                stage=CrewAIFlowStage.DELEGATED,
                side_effect_key=key,
            ),
            retry_attempts=2,
        )
        try:
            message_response = await self._executor._tools.send_message(
                content=content,
                mentions=mentions or None,
            )
        except Exception:
            logger.warning(
                "send_message failed for sub-Crew side effect %s",
                key,
                exc_info=True,
            )
            await self._executor._record_indeterminate(side_effect_key=key)
            raise BandToolError(f"send_message failed for sub-Crew side effect {key}")
        message_id = (
            getattr(message_response, "id", None)
            if message_response is not None
            else None
        )
        if message_id is None and isinstance(message_response, dict):
            message_id = message_response.get("id")
        try:
            await self._executor._send_event(
                content=f"subcrew_sent:{key}",
                message_type="task",
                metadata=self._subcrew_envelope(
                    status=CrewAIFlowRunStatus.WAITING,
                    stage=CrewAIFlowStage.WAITING_FOR_REPLIES,
                    side_effect_key=key,
                    message_id=str(message_id) if message_id else None,
                    reserved_event_id=str(getattr(reservation, "id", "")) or None,
                ),
                retry_attempts=self._executor._confirm_retry_attempts,
            )
        except BandToolError as exc:
            logger.warning("Confirmation event for sub-Crew side effect %s failed", key)
            await self._executor._record_indeterminate(side_effect_key=key)
            raise BandToolError(
                f"confirmation failed for sub-Crew side effect {key}"
            ) from exc

    def _subcrew_envelope(
        self,
        *,
        status: CrewAIFlowRunStatus,
        stage: CrewAIFlowStage,
        side_effect_key: str,
        message_id: str | None = None,
        reserved_event_id: str | None = None,
    ) -> dict[str, Any]:
        envelope = self._executor._envelope(status=status, stage=stage)
        payload = envelope[self._executor.metadata_namespace]
        payload["final_side_effect_key"] = side_effect_key
        payload["side_effects"] = [
            CrewAIFlowSideEffectState(
                side_effect_key=side_effect_key,
                reserved_event_id=reserved_event_id,
                message_id=message_id,
            ).model_dump(mode="json", exclude_none=True)
        ]
        if message_id is not None:
            payload["final_message_id"] = message_id
        if reserved_event_id is not None:
            payload["final_reserved_event_id"] = reserved_event_id
        return envelope

    def _existing_side_effect(
        self, side_effect_key: str
    ) -> CrewAIFlowSideEffectState | None:
        run = self._state.runs.get(self._run_id)
        if run is None:
            return None
        for side_effect in run.side_effects:
            if side_effect.side_effect_key == side_effect_key:
                return side_effect
        if run.final_side_effect_key == side_effect_key:
            return CrewAIFlowSideEffectState(
                side_effect_key=side_effect_key,
                reserved_event_id=run.final_reserved_event_id,
                message_id=run.final_message_id,
                sent_event_id=run.final_sent_event_id,
            )
        return None

    async def report_call(
        self,
        tools: AgentToolsProtocol,
        tool_name: str,
        input_data: dict[str, Any],
    ) -> None:
        return None

    async def report_result(
        self,
        tools: AgentToolsProtocol,
        tool_name: str,
        result: Any,
        is_error: bool = False,
    ) -> None:
        return None
