"""A CrewAI Flow turn's visible writes, under reserve-send-confirm."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any

from band_sdk_core import AgentFailure

from band.adapters.crewai_flow.decisions import DelegateItem
from band.converters.crewai_flow import (
    CrewAIFlowAmbiguousIdentityError,
    CrewAIFlowBufferedSynthesis,
    CrewAIFlowDelegationState,
    CrewAIFlowDelegationStatus,
    CrewAIFlowError,
    CrewAIFlowJoinPolicy,
    CrewAIFlowMetadata,
    CrewAIFlowParticipantSnapshot,
    CrewAIFlowRunStatus,
    CrewAIFlowSessionState,
    CrewAIFlowStage,
    CrewAIFlowTextOnlyBehavior,
    normalize_participant_key,
)
from band.core.exceptions import BandToolError
from band.core.protocols import AgentToolsProtocol

logger = logging.getLogger(__name__)


class SideEffectExecutor:
    """Executor for visible writes under the reserve-send-confirm protocol.

    Holds the only reference to ``tools.send_message``. Records reservation
    and confirmation task events under the configured ``metadata_namespace``.
    The executor is created per ``on_message`` turn and discarded when the
    turn returns; it captures ``run_id`` and the active ``CrewAIFlowMetadata``
    builder so all events carry consistent envelope fields.
    """

    def __init__(
        self,
        *,
        tools: AgentToolsProtocol,
        room_id: str,
        run_id: str,
        parent_message_id: str,
        metadata_namespace: str,
        join_policy: CrewAIFlowJoinPolicy,
        text_only_behavior: CrewAIFlowTextOnlyBehavior,
        tagged_peer_keys: list[str] | None = None,
        delegation_rounds: int = 0,
        confirm_retry_attempts: int = 2,
    ) -> None:
        self._tools = tools
        self._room_id = room_id
        self._run_id = run_id
        self._parent_message_id = parent_message_id
        self._namespace = metadata_namespace
        self._join_policy = join_policy
        self._text_only_behavior = text_only_behavior
        self._tagged_peer_keys = list(tagged_peer_keys or [])
        self._delegation_rounds = delegation_rounds
        self._confirm_retry_attempts = confirm_retry_attempts
        self._subcrew_counter = 0
        self._side_effect_aborted = False

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def metadata_namespace(self) -> str:
        return self._namespace

    @property
    def side_effect_aborted(self) -> bool:
        return self._side_effect_aborted

    def next_subcrew_key(self) -> str:
        self._subcrew_counter += 1
        return f"{self._run_id}:subcrew:{self._subcrew_counter}"

    def _envelope(
        self,
        *,
        status: CrewAIFlowRunStatus,
        stage: CrewAIFlowStage,
        delegations: list[CrewAIFlowDelegationState] | None = None,
        final_side_effect_key: str | None = None,
        final_message_id: str | None = None,
        final_reserved_event_id: str | None = None,
        final_sent_event_id: str | None = None,
        error: CrewAIFlowError | None = None,
        delegation_rounds: int | None = None,
    ) -> dict[str, Any]:
        meta = CrewAIFlowMetadata(
            room_id=self._room_id,
            run_id=self._run_id,
            parent_message_id=self._parent_message_id,
            status=status,
            stage=stage,
            join_policy=self._join_policy,
            text_only_behavior=self._text_only_behavior,
            delegations=delegations or [],
            tagged_peer_keys=list(self._tagged_peer_keys),
            delegation_rounds=(
                self._delegation_rounds
                if delegation_rounds is None
                else delegation_rounds
            ),
            final_side_effect_key=final_side_effect_key,
            final_message_id=final_message_id,
            final_reserved_event_id=final_reserved_event_id,
            final_sent_event_id=final_sent_event_id,
            error=error,
        )
        return {self._namespace: meta.model_dump(mode="json", exclude_none=True)}

    async def _send_event(
        self,
        *,
        content: str,
        message_type: str,
        metadata: dict[str, Any],
        retry_attempts: int,
    ) -> Any:
        last_exc: Exception | None = None
        for attempt in range(retry_attempts + 1):
            try:
                return await self._tools.send_event(
                    content=content,
                    message_type=message_type,
                    metadata=metadata,
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < retry_attempts:
                    await asyncio.sleep(0.1 * (attempt + 1))
        raise BandToolError(
            f"send_event ({message_type}) failed after {retry_attempts + 1} attempts: {last_exc}"
        ) from last_exc

    async def record_observed(self) -> None:
        await self._send_event(
            content=f"observed:{self._run_id}",
            message_type="task",
            metadata=self._envelope(
                status=CrewAIFlowRunStatus.OBSERVED,
                stage=CrewAIFlowStage.INITIAL,
            ),
            retry_attempts=2,
        )

    async def record_waiting(self, reason: str) -> None:
        await self._send_event(
            content=f"waiting:{reason}"[:500],
            message_type="task",
            metadata=self._envelope(
                status=CrewAIFlowRunStatus.WAITING,
                stage=CrewAIFlowStage.WAITING_FOR_REPLIES,
            ),
            retry_attempts=2,
        )

    async def record_failed(self, error: CrewAIFlowError) -> None:
        # Best-effort failure event for visibility, then the task event. The
        # room-visible message is capped like every other room post in this
        # file (e.g. record_waiting) -- error.message can embed an unbounded
        # value (e.g. a full participant-id list from an ambiguous-identity
        # error) -- so the untruncated text is preserved in detail for
        # structured consumers reading the "error"-typed event.
        message = error.message[:500]
        detail = error.message if message != error.message else None
        await self._tools.send_failure(
            AgentFailure("crewai_flow", message, error.code, detail)
        )
        await self._send_event(
            content=f"failed:{error.code}",
            message_type="task",
            metadata=self._envelope(
                status=CrewAIFlowRunStatus.FAILED,
                stage=CrewAIFlowStage.FAILED,
                error=error,
            ),
            retry_attempts=2,
        )

    async def execute_direct_response(
        self, *, content: str, mentions: list[str], state: CrewAIFlowSessionState
    ) -> None:
        side_effect_key = f"{self._run_id}:final"

        # Idempotency: if already finalized for this run, suppress.
        existing = state.runs.get(self._run_id)
        if existing is not None and existing.status == CrewAIFlowRunStatus.FINALIZED:
            logger.debug("Skipping duplicate finalization for run %s", self._run_id)
            return
        if existing is not None and existing.final_side_effect_key == side_effect_key:
            if existing.final_message_id is not None:
                logger.debug(
                    "Side effect %s already sent; suppressing", side_effect_key
                )
                return
            # reservation without sent: indeterminate
            await self._record_indeterminate(side_effect_key=side_effect_key)
            return

        # Step 4: write reservation.
        reservation = await self._send_event(
            content=f"reserve:{side_effect_key}",
            message_type="task",
            metadata=self._envelope(
                status=CrewAIFlowRunStatus.SIDE_EFFECT_RESERVED,
                stage=CrewAIFlowStage.SYNTHESIZING,
                final_side_effect_key=side_effect_key,
            ),
            retry_attempts=2,
        )

        # Step 5: visible send.
        try:
            message_response = await self._tools.send_message(
                content=content,
                mentions=mentions or None,
            )
        except Exception:
            logger.warning(
                "send_message failed for final side effect %s",
                side_effect_key,
                exc_info=True,
            )
            await self._record_indeterminate(side_effect_key=side_effect_key)
            return
        message_id = (
            getattr(message_response, "id", None)
            if message_response is not None
            else None
        )
        if message_id is None and isinstance(message_response, dict):
            message_id = message_response.get("id")

        # Step 6: confirm with bounded retry (3 attempts total per spec).
        try:
            confirmation_metadata = self._envelope(
                status=CrewAIFlowRunStatus.FINALIZED,
                stage=CrewAIFlowStage.DONE,
                final_side_effect_key=side_effect_key,
                final_message_id=str(message_id) if message_id else None,
                final_reserved_event_id=str(getattr(reservation, "id", "")) or None,
            )
            await self._send_event(
                content=f"finalized:{side_effect_key}",
                message_type="task",
                metadata=confirmation_metadata,
                retry_attempts=self._confirm_retry_attempts,
            )
        except BandToolError:
            logger.warning(
                "Confirmation event for %s failed after retries; recording indeterminate",
                side_effect_key,
            )
            await self._record_indeterminate(side_effect_key=side_effect_key)

    async def _record_indeterminate(self, *, side_effect_key: str) -> None:
        self._side_effect_aborted = True
        try:
            await self._send_event(
                content=f"indeterminate:{side_effect_key}",
                message_type="task",
                metadata=self._envelope(
                    status=CrewAIFlowRunStatus.INDETERMINATE,
                    stage=CrewAIFlowStage.INDETERMINATE,
                    final_side_effect_key=side_effect_key,
                ),
                retry_attempts=1,
            )
        except BandToolError:
            logger.exception(
                "Could not persist indeterminate state for %s after retries",
                side_effect_key,
            )

    # ------------------------------------------------------------------
    # Delegation
    # ------------------------------------------------------------------

    async def execute_delegations(
        self,
        *,
        items: list[DelegateItem],
        state: CrewAIFlowSessionState,
        participants: list[CrewAIFlowParticipantSnapshot],
    ) -> None:
        """Reserve, send, confirm one delegation per item.

        Same-target collision in this batch (or across batch + existing
        pending state) prepends ``[ref:{token}]`` to the visible content
        per the v1 correlation token format.
        """
        participant_dicts = [
            {"id": p.participant_id, "handle": p.handle, "name": p.handle}
            for p in participants
        ]
        existing = state.runs.get(self._run_id)
        existing_delegations = existing.delegations if existing else []

        # Build target counts so duplicates get a correlation token.
        target_counts: dict[str, int] = {}
        normalized_targets: dict[str, str] = {}
        for d in existing_delegations:
            target_counts[d.target.normalized_key] = (
                target_counts.get(d.target.normalized_key, 0) + 1
            )
        for item in items:
            try:
                key = normalize_participant_key(
                    item.target,
                    participants=participant_dicts,
                )
            except CrewAIFlowAmbiguousIdentityError as exc:
                await self.record_failed(
                    CrewAIFlowError(
                        code="ambiguous_participant",
                        message=str(exc),
                    )
                )
                return
            normalized_targets[item.delegation_id] = key
            target_counts[key] = target_counts.get(key, 0) + 1

        # Process items in order.
        accumulated: list[CrewAIFlowDelegationState] = list(existing_delegations)
        for item in items:
            normalized = normalized_targets[item.delegation_id]

            participant_id = ""
            handle: str | None = None
            for p in participants:
                if p.normalized_key == normalized:
                    participant_id = p.participant_id
                    handle = p.handle
                    break
            if not participant_id:
                await self.record_failed(
                    CrewAIFlowError(
                        code="unknown_participant",
                        message=f"Unknown delegation target: {item.target}",
                    )
                )
                return

            side_effect_key = f"{self._run_id}:delegate:{item.delegation_id}"

            # Idempotency: if this delegation_id already has a sent record,
            # suppress the duplicate.
            already = next(
                (
                    d
                    for d in existing_delegations
                    if d.delegation_id == item.delegation_id
                ),
                None,
            )
            if already is not None:
                if already.delegation_message_id is not None:
                    logger.debug(
                        "Delegation %s already sent; suppressing", item.delegation_id
                    )
                    continue
                # Reservation without sent: indeterminate.
                await self._record_indeterminate(side_effect_key=side_effect_key)
                return

            # Reservation event.
            reservation = await self._send_event(
                content=f"reserve:{side_effect_key}",
                message_type="task",
                metadata=self._envelope(
                    status=CrewAIFlowRunStatus.SIDE_EFFECT_RESERVED,
                    stage=CrewAIFlowStage.DELEGATED,
                    delegations=accumulated
                    + [
                        CrewAIFlowDelegationState(
                            delegation_id=item.delegation_id,
                            target=CrewAIFlowParticipantSnapshot(
                                participant_id=participant_id,
                                handle=handle,
                                normalized_key=normalized,
                            ),
                            status=CrewAIFlowDelegationStatus.RESERVED,
                            side_effect_key=side_effect_key,
                        )
                    ],
                ),
                retry_attempts=2,
            )

            # Decide whether to prefix correlation token.
            content = item.content
            if target_counts.get(normalized, 0) > 1:
                token = hashlib.sha256(side_effect_key.encode()).hexdigest()[:8]
                content = f"[ref:{token}] {content}"

            # Visible send.
            try:
                response = await self._tools.send_message(
                    content=content,
                    mentions=item.mentions or None,
                )
            except Exception:
                logger.warning(
                    "send_message failed for delegation %s",
                    item.delegation_id,
                    exc_info=True,
                )
                await self._record_indeterminate(side_effect_key=side_effect_key)
                return
            message_id = getattr(response, "id", None) if response is not None else None
            if message_id is None and isinstance(response, dict):
                message_id = response.get("id")

            # Confirmation event.
            try:
                sent_event = await self._send_event(
                    content=f"delegated:{side_effect_key}",
                    message_type="task",
                    metadata=self._envelope(
                        status=CrewAIFlowRunStatus.DELEGATED_PENDING,
                        stage=CrewAIFlowStage.DELEGATED,
                        delegations=accumulated
                        + [
                            CrewAIFlowDelegationState(
                                delegation_id=item.delegation_id,
                                target=CrewAIFlowParticipantSnapshot(
                                    participant_id=participant_id,
                                    handle=handle,
                                    normalized_key=normalized,
                                ),
                                status=CrewAIFlowDelegationStatus.PENDING,
                                side_effect_key=side_effect_key,
                                reserved_event_id=str(getattr(reservation, "id", ""))
                                or None,
                                delegation_message_id=str(message_id)
                                if message_id
                                else None,
                            )
                        ],
                    ),
                    retry_attempts=self._confirm_retry_attempts,
                )
                accumulated.append(
                    CrewAIFlowDelegationState(
                        delegation_id=item.delegation_id,
                        target=CrewAIFlowParticipantSnapshot(
                            participant_id=participant_id,
                            handle=handle,
                            normalized_key=normalized,
                        ),
                        status=CrewAIFlowDelegationStatus.PENDING,
                        side_effect_key=side_effect_key,
                        reserved_event_id=str(getattr(reservation, "id", "")) or None,
                        delegation_message_id=str(message_id) if message_id else None,
                        sent_event_id=str(getattr(sent_event, "id", "")) or None,
                    )
                )
            except BandToolError:
                logger.warning(
                    "Confirmation event for delegation %s failed; recording indeterminate",
                    item.delegation_id,
                )
                await self._record_indeterminate(side_effect_key=side_effect_key)
                return

    # ------------------------------------------------------------------
    # Reply matching
    # ------------------------------------------------------------------

    async def record_reply(
        self,
        *,
        run_id: str,
        delegation_id: str,
        reply_message_id: str,
        delegations: list[CrewAIFlowDelegationState],
    ) -> CrewAIFlowMetadata:
        # Build updated delegations list with this one set to replied.
        updated: list[CrewAIFlowDelegationState] = []
        for d in delegations:
            if d.delegation_id == delegation_id:
                updated.append(
                    d.model_copy(
                        update={
                            "status": CrewAIFlowDelegationStatus.REPLIED,
                            "reply_message_id": reply_message_id,
                        }
                    )
                )
            else:
                updated.append(d)
        metadata = self._envelope(
            status=CrewAIFlowRunStatus.REPLY_RECORDED,
            stage=CrewAIFlowStage.WAITING_FOR_REPLIES,
            delegations=updated,
        )
        await self._send_event(
            content=f"reply_recorded:{delegation_id}",
            message_type="task",
            metadata=metadata,
            retry_attempts=2,
        )
        return CrewAIFlowMetadata.model_validate(metadata[self._namespace])

    async def record_reply_ambiguous(
        self,
        *,
        run_id: str,
        reason: str,
    ) -> None:
        await self._send_event(
            content=f"reply_ambiguous:{reason}"[:500],
            message_type="task",
            metadata=self._envelope(
                status=CrewAIFlowRunStatus.REPLY_AMBIGUOUS,
                stage=CrewAIFlowStage.WAITING_FOR_REPLIES,
            ),
            retry_attempts=2,
        )

    async def record_buffered(
        self,
        *,
        source_message_id: str,
        content: str,
    ) -> None:
        """Record a buffered synthesis snippet under the run.

        Stored as a task event with status=waiting and a single
        ``buffered_syntheses`` entry. The converter merges entries by
        ``source_message_id``, so multiple turns accumulate into one list.
        """
        envelope = self._envelope(
            status=CrewAIFlowRunStatus.WAITING,
            stage=CrewAIFlowStage.WAITING_FOR_REPLIES,
        )
        envelope[self._namespace]["buffered_syntheses"] = [
            CrewAIFlowBufferedSynthesis(
                source_message_id=source_message_id,
                content=content,
            ).model_dump(mode="json")
        ]
        await self._send_event(
            content=f"buffered:{source_message_id}",
            message_type="task",
            metadata=envelope,
            retry_attempts=2,
        )
