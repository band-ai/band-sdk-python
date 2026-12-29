"""CrewAI Flow adapter: one local Flow execution per inbound room message."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
from collections.abc import Callable
from typing import Any

from pydantic import (
    BaseModel,
    ValidationError,
)
from typing_extensions import Unpack

from band.adapters.crewai_flow.config import (
    CrewAIFlowAdapterConfig,
    CrewAIFlowTaggedPeerPolicy,
)
from band.adapters.crewai_flow.decisions import (
    DelegateDecision,
    DirectResponseDecision,
    FailedDecision,
    SynthesizeDecision,
    WaitingDecision,
    validate_decision,
)
from band.adapters.crewai_flow.runtimetools import (
    CrewAIFlowRuntimeTools,
    current_flow_runtime,
)
from band.adapters.crewai_flow.sideeffects import SideEffectExecutor
from band.adapters.crewai_flow.statesource import (
    CrewAIFlowStateSource,
    RestCrewAIFlowStateSource,
)
from band.converters.crewai_flow import (
    CrewAIFlowAmbiguousIdentityError,
    CrewAIFlowDelegationStatus,
    CrewAIFlowError,
    CrewAIFlowJoinPolicy,
    CrewAIFlowMetadata,
    CrewAIFlowParticipantSnapshot,
    CrewAIFlowRunStatus,
    CrewAIFlowSessionState,
    CrewAIFlowStateConverter,
    CrewAIFlowTextOnlyBehavior,
    normalize_participant_key,
)
from band.core.exceptions import BandConfigError, BandToolError
from band.core.protocols import AgentToolsProtocol
from band.core.simple_adapter import SimpleAdapter
from band.core.types import (
    Capability,
    Emit,
    FeatureKwargs,
    PlatformMessage,
)
from band.integrations.crewai.flow import kickoff_flow
from band.integrations.crewai.turn import ToolTurn, settle_tool_turns, tool_turn
from band.runtime.custom_tools import (
    CustomToolDef,
    get_custom_tool_name,
)

logger = logging.getLogger(__name__)


class RoomLockEntry:
    __slots__ = ("active", "cleanup_requested", "lock")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.active = 0
        self.cleanup_requested = False


class AmbiguousReply:
    def __init__(
        self,
        *,
        run_id: str,
        parent_message_id: str,
        reason: str,
    ) -> None:
        self.run_id = run_id
        self.parent_message_id = parent_message_id
        self.reason = reason


class CrewAIFlowAdapter(SimpleAdapter[CrewAIFlowSessionState]):
    """Message-scoped CrewAI Flow adapter.

    Each inbound room message runs one local CrewAI Flow execution. Durable
    orchestration state is reconstructed from task events on every turn, while
    visible writes use reserve-send-confirm task events for idempotency.
    """

    SUPPORTED_EMIT = frozenset({Emit.TOOL_CALLS})
    SUPPORTED_CAPABILITIES = frozenset(
        {Capability.MEMORY, Capability.CONTACTS, Capability.TASKS, Capability.FILES}
    )
    # The Flow, not a model prompt, consumes the message: its run id, its reply
    # matching to pending delegations and its ``message``/``requester`` inputs
    # are all keyed to one original, so a batch is refused.
    supports_batch_input = False

    @property
    def judges_turns(self) -> bool:
        """The Flow owns its visible writes (reserve-send-confirm), and a turn
        that only advances orchestration state owes no reply."""
        return False

    def __init__(
        self,
        config: CrewAIFlowAdapterConfig | None = None,
        *,
        history_converter: CrewAIFlowStateConverter | None = None,
        additional_tools: list[CustomToolDef] | None = None,
        flow_factory: Callable[[], Any],
        state_source: CrewAIFlowStateSource | None = None,
        **features: Unpack[FeatureKwargs],
    ) -> None:
        """Initialize the adapter.

        Args:
            config: Orchestration policy; defaults to
                ``CrewAIFlowAdapterConfig()``.
            history_converter: Converter rebuilding session state from
                history; defaults to a ``CrewAIFlowStateConverter`` honoring
                ``config.max_run_age``.
            additional_tools: Custom tools as ``(InputModel, callable)``
                tuples.
            flow_factory: Builds a fresh CrewAI Flow for each turn. Not
                called until the first turn.
            state_source: Where durable task events are loaded from;
                defaults to ``RestCrewAIFlowStateSource()``.
        """
        config = config or CrewAIFlowAdapterConfig()

        # ---- flow_factory -------------------------------------------------
        if not callable(flow_factory):
            raise BandConfigError("flow_factory must be callable")

        # ---- state_source -------------------------------------------------
        if state_source is None:
            state_source = RestCrewAIFlowStateSource()
        load_task_events = getattr(state_source, "load_task_events", None)
        if not callable(load_task_events) or not inspect.iscoroutinefunction(
            load_task_events
        ):
            raise BandConfigError(
                "state_source must implement an awaitable "
                "load_task_events(*, room_id, metadata_namespace, tools, history) method"
            )
        required_state_source_params = {
            "room_id",
            "metadata_namespace",
            "tools",
            "history",
        }
        try:
            state_source_params = set(inspect.signature(load_task_events).parameters)
        except (TypeError, ValueError) as exc:
            raise BandConfigError(
                "state_source must expose an inspectable load_task_events signature"
            ) from exc
        if not required_state_source_params.issubset(state_source_params):
            raise BandConfigError(
                "state_source.load_task_events must accept keyword arguments "
                "room_id, metadata_namespace, tools, and history"
            )

        # ---- additional_tools ----------------------------------------------
        custom_tools_by_name: dict[str, CustomToolDef] = {}
        for tool in additional_tools or []:
            if not isinstance(tool, tuple) or len(tool) != 2:
                raise BandConfigError(
                    "additional_tools must be a list of (InputModel, callable) tuples"
                )
            input_model, handler = tool
            if not isinstance(input_model, type) or not issubclass(
                input_model, BaseModel
            ):
                raise BandConfigError(
                    "additional_tools InputModel values must be Pydantic BaseModel subclasses"
                )
            if not callable(handler):
                raise BandConfigError("additional_tools handlers must be callable")
            tool_name = get_custom_tool_name(input_model)
            if tool_name in custom_tools_by_name:
                raise BandConfigError(f"Duplicate custom tool name: {tool_name}")
            custom_tools_by_name[tool_name] = tool

        # ---- history_converter --------------------------------------------
        # Default converter picks up max_run_age and the namespace once
        # on_started resolves the namespace.
        converter = history_converter or CrewAIFlowStateConverter(
            max_run_age=config.max_run_age
        )

        super().__init__(history_converter=converter, **features)

        self.config = config
        self._flow_factory = flow_factory
        self._state_source = state_source
        self.metadata_namespace: str = config.metadata_namespace or ""
        self._custom_tools = custom_tools_by_name

        self._tool_loop: asyncio.AbstractEventLoop | None = None
        self._tool_turns: dict[str, set[ToolTurn]] = {}

        # Per-room async locks and transient caches. Cleared on on_cleanup.
        self._room_locks: dict[str, RoomLockEntry] = {}
        self._room_locks_guard = asyncio.Lock()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def on_started(self, agent_name: str, agent_description: str) -> None:
        await super().on_started(agent_name, agent_description)
        self._tool_loop = asyncio.get_running_loop()
        if self.config.metadata_namespace is None:
            agent_id = self.platform.agent_id if self.platform else agent_name
            self.metadata_namespace = f"crewai_flow:{agent_id}"
        else:
            self.metadata_namespace = self.config.metadata_namespace
        # Propagate namespace to the converter so it filters by it.
        if isinstance(self.history_converter, CrewAIFlowStateConverter):
            self.history_converter.metadata_namespace = self.metadata_namespace

    async def on_cleanup(self, room_id: str) -> None:
        entry = await self._acquire_room_lock_entry(room_id, cleanup_requested=True)
        try:
            async with entry.lock:
                await settle_tool_turns(self._tool_turns, room_id=room_id)
                clear_room = getattr(self._state_source, "clear_room", None)
                if callable(clear_room):
                    clear_room(room_id, self.metadata_namespace)
        finally:
            await self._release_room_lock_entry(room_id, entry)

    async def cleanup_all(self) -> None:
        """Retain native Flow and tool work until cleanup can safely finish."""
        await settle_tool_turns(self._tool_turns)

    # ------------------------------------------------------------------
    # Internal accessors
    # ------------------------------------------------------------------

    async def _acquire_room_lock_entry(
        self,
        room_id: str,
        *,
        cleanup_requested: bool = False,
    ) -> RoomLockEntry:
        async with self._room_locks_guard:
            entry = self._room_locks.get(room_id)
            if entry is None:
                entry = RoomLockEntry()
                self._room_locks[room_id] = entry
            entry.active += 1
            entry.cleanup_requested = entry.cleanup_requested or cleanup_requested
            return entry

    async def _release_room_lock_entry(
        self,
        room_id: str,
        entry: RoomLockEntry,
    ) -> None:
        async with self._room_locks_guard:
            if entry.active > 0:
                entry.active -= 1
            if (
                entry.active == 0
                and entry.cleanup_requested
                and self._room_locks.get(room_id) is entry
            ):
                del self._room_locks[room_id]

    # ------------------------------------------------------------------
    # Message handling
    # ------------------------------------------------------------------

    async def on_message(
        self,
        msg: PlatformMessage,
        tools: AgentToolsProtocol,
        history: CrewAIFlowSessionState,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> None:
        if not self.metadata_namespace:
            # on_started has not run yet — fail closed.
            raise BandConfigError(
                "CrewAIFlowAdapter.on_message called before on_started; "
                "metadata_namespace is unresolved."
            )

        entry = await self._acquire_room_lock_entry(room_id)
        try:
            async with entry.lock:
                await settle_tool_turns(self._tool_turns, room_id=room_id)
                async with tool_turn(self._tool_turns, room_id, tools) as turn:
                    await self._process_one_turn(
                        msg=msg,
                        tools=tools,
                        history=history,
                        participants_msg=participants_msg,
                        contacts_msg=contacts_msg,
                        room_id=room_id,
                        tool_turn=turn,
                    )
        finally:
            await self._release_room_lock_entry(room_id, entry)

    async def _process_one_turn(
        self,
        *,
        msg: PlatformMessage,
        tools: AgentToolsProtocol,
        history: CrewAIFlowSessionState,
        participants_msg: str | None,
        contacts_msg: str | None,
        room_id: str,
        tool_turn: ToolTurn,
    ) -> None:
        run_id = msg.id
        executor = SideEffectExecutor(
            tools=tools,
            room_id=room_id,
            run_id=run_id,
            parent_message_id=msg.id,
            metadata_namespace=self.metadata_namespace,
            join_policy=self.config.join_policy,
            text_only_behavior=self.config.text_only_behavior,
        )

        # Load durable state via the configured state source.
        try:
            raw_events = await self._state_source.load_task_events(
                room_id=room_id,
                metadata_namespace=self.metadata_namespace,
                tools=tools,
                history=history,
            )
        except BandToolError as exc:
            logger.warning("State source unavailable: %s", exc)
            await self._safe_record_failed(
                executor,
                CrewAIFlowError(
                    code="state_source_unavailable",
                    message=str(exc)[:500],
                ),
            )
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("State source raised unexpectedly")
            await self._safe_record_failed(
                executor,
                CrewAIFlowError(
                    code="state_source_error",
                    message=f"{type(exc).__name__}: {exc}"[:500],
                ),
            )
            return

        converter = self.history_converter
        if not isinstance(converter, CrewAIFlowStateConverter):
            converter = CrewAIFlowStateConverter(
                metadata_namespace=self.metadata_namespace,
                max_run_age=self.config.max_run_age,
            )
        state = converter.convert(raw_events)

        # Idempotency: if this run is already terminal, do nothing.
        if state.is_terminal(run_id):
            existing = state.runs.get(run_id)
            logger.debug(
                "Run %s is terminal (%s); skipping",
                run_id,
                existing.status if existing else "unknown",
            )
            return

        # Build the participant snapshot for input + runtime tools.
        participants = self._snapshot_participants(tools)
        current_run = state.runs.get(run_id)
        if current_run is not None:
            executor._tagged_peer_keys = list(current_run.tagged_peer_keys)
            executor._delegation_rounds = current_run.delegation_rounds
        else:
            executor._tagged_peer_keys = self._extract_tagged_peer_keys(
                content=msg.content,
                participants=participants,
            )

        # ------------------------------------------------------------------
        # Reply matching: if this inbound message matches a pending delegation
        # in another run, record the reply, update the in-memory snapshot, and
        # continue into Flow execution for that run.
        # ------------------------------------------------------------------
        matched = self._match_reply_to_delegation(
            msg=msg,
            state=state,
            participants=participants,
        )
        if isinstance(matched, AmbiguousReply):
            ambiguous_executor = SideEffectExecutor(
                tools=tools,
                room_id=room_id,
                run_id=matched.run_id,
                parent_message_id=matched.parent_message_id,
                metadata_namespace=self.metadata_namespace,
                join_policy=(
                    state.runs[matched.run_id].join_policy
                    if matched.run_id in state.runs
                    else self.config.join_policy
                ),
                text_only_behavior=self.config.text_only_behavior,
            )
            ambiguous_run = state.runs.get(matched.run_id)
            if ambiguous_run is not None:
                ambiguous_executor._tagged_peer_keys = list(
                    ambiguous_run.tagged_peer_keys
                )
                ambiguous_executor._delegation_rounds = ambiguous_run.delegation_rounds
            await ambiguous_executor.record_reply_ambiguous(
                run_id=matched.run_id,
                reason=matched.reason,
            )
            return

        if matched is not None:
            other_run_id, delegation_id, run_meta = matched
            run_executor = SideEffectExecutor(
                tools=tools,
                room_id=room_id,
                run_id=other_run_id,
                parent_message_id=run_meta.parent_message_id,
                metadata_namespace=self.metadata_namespace,
                join_policy=run_meta.join_policy,
                text_only_behavior=self.config.text_only_behavior,
                tagged_peer_keys=run_meta.tagged_peer_keys,
                delegation_rounds=run_meta.delegation_rounds,
            )
            updated_run = await run_executor.record_reply(
                run_id=other_run_id,
                delegation_id=delegation_id,
                reply_message_id=msg.id,
                delegations=run_meta.delegations,
            )
            merged_run = run_meta.model_copy(
                update={
                    "status": updated_run.status,
                    "stage": updated_run.stage,
                    "delegations": updated_run.delegations,
                }
            )
            state = state.model_copy(
                update={
                    "runs": {
                        **state.runs,
                        other_run_id: merged_run,
                    }
                }
            )
            run_id = other_run_id
            executor = run_executor

        # If no delegation matched, User-typed messages start a fresh run.
        # Agent-typed messages can do the same only when this adapter is
        # explicitly configured as a downstream router.
        sender_type = getattr(msg, "sender_type", "User")
        if (
            sender_type == "Agent"
            and matched is None
            and not self.config.accept_agent_initiated
        ):
            logger.debug(
                "Agent-typed sender %s did not match a pending delegation; discarding",
                msg.sender_id,
            )
            return

        # Construct Flow.
        try:
            flow = self._flow_factory()
        except Exception as exc:
            logger.exception("flow_factory raised")
            await self._safe_record_failed(
                executor,
                CrewAIFlowError(
                    code="flow_factory_error",
                    message=f"{type(exc).__name__}: {exc}"[:500],
                ),
            )
            return

        if not callable(getattr(flow, "kickoff_async", None)):
            await self._safe_record_failed(
                executor,
                CrewAIFlowError(
                    code="flow_factory_error",
                    message=(
                        f"flow_factory returned {type(flow).__name__}, "
                        "expected an object with an awaitable kickoff_async method"
                    ),
                ),
            )
            return

        inputs = self._build_inputs(
            msg=msg,
            state=state,
            participants=participants,
            participants_msg=participants_msg,
            contacts_msg=contacts_msg,
            room_id=room_id,
        )

        runtime = CrewAIFlowRuntimeTools(
            room_id=room_id,
            agent_name=self.agent_name,
            agent_description=self.agent_description,
            participants=participants,
            tools=tools,
            executor=executor,
            run_id=run_id,
            state=state,
            features=self.features,
            custom_tools=self._custom_tools,
            fallback_loop=self._tool_loop,
            tool_turn=tool_turn,
        )
        token = current_flow_runtime.set(runtime)
        try:
            try:
                result = await tool_turn.execute(lambda: kickoff_flow(flow, inputs))
            except Exception as exc:
                logger.exception("kickoff_async raised")
                await self._safe_record_failed(
                    executor,
                    CrewAIFlowError(
                        code="flow_runtime_error",
                        message=f"{type(exc).__name__}: {exc}"[:500],
                    ),
                )
                return
        finally:
            current_flow_runtime.reset(token)

        if executor.side_effect_aborted:
            return

        await self._handle_result(
            result=result,
            executor=executor,
            state=state,
            msg=msg,
            participants=participants,
        )

    async def _handle_result(
        self,
        *,
        result: Any,
        executor: SideEffectExecutor,
        state: CrewAIFlowSessionState,
        msg: PlatformMessage,
        participants: list[CrewAIFlowParticipantSnapshot],
    ) -> None:
        # Reject FlowStreamingOutput (string class match avoids the import).
        if type(result).__name__ == "FlowStreamingOutput":
            await self._safe_record_failed(
                executor,
                CrewAIFlowError(
                    code="streaming_output_unsupported",
                    message="FlowStreamingOutput is not supported in v1",
                ),
            )
            return

        # Validate decision shape.
        try:
            decision = validate_decision(result)
        except (ValueError, ValidationError) as exc:
            await self._handle_malformed(
                executor=executor,
                state=state,
                raw=result,
                error=str(exc)[:500],
                msg=msg,
                participants=participants,
            )
            return

        if isinstance(decision, DirectResponseDecision):
            await executor.execute_direct_response(
                content=decision.content,
                mentions=self._final_mentions(decision.mentions, msg, participants),
                state=state,
            )
        elif isinstance(decision, WaitingDecision):
            await executor.record_waiting(decision.reason)
        elif isinstance(decision, FailedDecision):
            await executor.record_failed(decision.error)
        elif isinstance(decision, DelegateDecision):
            run = state.runs.get(executor.run_id)
            current_rounds = run.delegation_rounds if run is not None else 0
            if current_rounds >= self.config.max_delegation_rounds:
                await executor.record_failed(
                    CrewAIFlowError(
                        code="max_delegation_rounds_exceeded",
                        message=(
                            f"Run exceeded max_delegation_rounds="
                            f"{self.config.max_delegation_rounds}"
                        ),
                    )
                )
                return
            executor._delegation_rounds = current_rounds + 1
            await executor.execute_delegations(
                items=decision.delegations,
                state=state,
                participants=participants,
            )
        elif isinstance(decision, SynthesizeDecision):
            await self._handle_synthesize(
                executor=executor,
                state=state,
                decision=decision,
                msg=msg,
                participants=participants,
            )

    async def _handle_synthesize(
        self,
        *,
        executor: SideEffectExecutor,
        state: CrewAIFlowSessionState,
        decision: SynthesizeDecision,
        msg: PlatformMessage,
        participants: list[CrewAIFlowParticipantSnapshot],
    ) -> None:
        """Apply join policy + safety gates.

        - Join policy: ``all`` blocks until every delegation is replied;
          ``first`` requires at least one reply.
        - Tagged peer policy: any ``@handle`` token in the *original parent*
          message that resolves to a participant must have a recorded
          delegation before finalization.
        - Sequential chains: an upstream reply blocks finalization until the
          mapped downstream key has a delegation.
        - Buffered syntheses: when the policy is not satisfied, store the
          partial synthesis content keyed by ``msg.id`` so a future
          finalization can concatenate it.
        """
        run = state.runs.get(executor.run_id)
        pending_count = 0
        replied_count = 0
        if run is not None:
            for d in run.delegations:
                if d.status == CrewAIFlowDelegationStatus.PENDING:
                    pending_count += 1
                elif d.status == CrewAIFlowDelegationStatus.REPLIED:
                    replied_count += 1

        join_policy = run.join_policy if run is not None else self.config.join_policy
        join_satisfied = (
            run is None
            or (join_policy == CrewAIFlowJoinPolicy.FIRST and replied_count >= 1)
            or (join_policy == CrewAIFlowJoinPolicy.ALL and pending_count == 0)
        )

        # Tagged-peer gate.
        tagged_blocked: list[str] = []
        if (
            self.config.tagged_peer_policy
            == CrewAIFlowTaggedPeerPolicy.REQUIRE_DELEGATION_BEFORE_FINAL
        ):
            tagged_keys = (
                run.tagged_peer_keys if run is not None else executor._tagged_peer_keys
            )
            delegated_keys = (
                {d.target.normalized_key for d in run.delegations}
                if run is not None
                else set()
            )
            tagged_blocked = [k for k in tagged_keys if k not in delegated_keys]

        # Sequential-chain gate: if any upstream key has a reply but the
        # mapped downstream key has no delegation, block.
        sequential_blocked: list[str] = []
        if run is not None and self.config.sequential_chains:
            replied_keys = {
                d.target.normalized_key
                for d in run.delegations
                if d.status == CrewAIFlowDelegationStatus.REPLIED
            }
            delegated_keys = {d.target.normalized_key for d in run.delegations}
            participant_dicts = [
                {"id": p.participant_id, "handle": p.handle, "name": p.handle}
                for p in participants
            ]
            for upstream_raw, downstream_raw in self.config.sequential_chains.items():
                upstream_key = normalize_participant_key(
                    upstream_raw,
                    participants=participant_dicts,
                )
                downstream_key = normalize_participant_key(
                    downstream_raw,
                    participants=participant_dicts,
                )
                if (
                    upstream_key in replied_keys
                    and downstream_key not in delegated_keys
                ):
                    sequential_blocked.append(downstream_key)

        if not join_satisfied or tagged_blocked or sequential_blocked:
            # Buffer the partial synthesis for later concatenation.
            await executor.record_buffered(
                source_message_id=msg.id,
                content=decision.content,
            )
            return

        # All gates clear. Concatenate buffered + current and finalize.
        buffered = "\n\n".join(
            b.content for b in (run.buffered_syntheses if run is not None else [])
        )
        final_content = (
            f"{buffered}\n\n{decision.content}".strip()
            if buffered
            else decision.content
        )
        await executor.execute_direct_response(
            content=final_content,
            mentions=self._final_mentions(decision.mentions, msg, participants),
            state=state,
        )

    @staticmethod
    def _final_mentions(
        mentions: list[str],
        msg: PlatformMessage,
        participants: list[CrewAIFlowParticipantSnapshot],
    ) -> list[str]:
        if mentions:
            return mentions
        for participant in participants:
            if participant.participant_id == msg.sender_id:
                return [participant.handle or participant.participant_id]
        return [msg.sender_id]

    @staticmethod
    def _extract_tagged_peer_keys(
        content: str,
        participants: list[CrewAIFlowParticipantSnapshot],
    ) -> list[str]:
        """Return normalized keys of room participants tagged via @handle."""
        if not content:
            return []
        tokens = re.findall(r"@([A-Za-z0-9_./-]+)", content)
        out: list[str] = []
        seen: set[str] = set()
        for raw in tokens:
            normalized = raw.strip().lower()
            if "/" in normalized:
                normalized = normalized.rsplit("/", 1)[-1]
            for p in participants:
                if p.normalized_key == normalized:
                    if normalized not in seen:
                        out.append(normalized)
                        seen.add(normalized)
                    break
        return out

    async def _handle_malformed(
        self,
        *,
        executor: SideEffectExecutor,
        state: CrewAIFlowSessionState,
        raw: Any,
        error: str,
        msg: PlatformMessage,
        participants: list[CrewAIFlowParticipantSnapshot],
    ) -> None:
        if (
            self.config.text_only_behavior == CrewAIFlowTextOnlyBehavior.FALLBACK_SEND
            and isinstance(raw, str)
        ):
            run = state.runs.get(executor.run_id)
            has_pending = any(
                d.status
                in (
                    CrewAIFlowDelegationStatus.PENDING,
                    CrewAIFlowDelegationStatus.RESERVED,
                )
                for d in (run.delegations if run is not None else [])
            )
            if not has_pending:
                await executor.execute_direct_response(
                    content=raw,
                    mentions=self._final_mentions([], msg, participants),
                    state=state,
                )
                return
        await self._safe_record_failed(
            executor,
            CrewAIFlowError(
                code="malformed_flow_output",
                message=error,
            ),
        )

    async def _safe_record_failed(
        self,
        executor: SideEffectExecutor,
        error: CrewAIFlowError,
    ) -> None:
        try:
            await executor.record_failed(error)
        except Exception:
            logger.exception(
                "Failed to record failed task event for run %s", executor.run_id
            )

    def _match_reply_to_delegation(
        self,
        *,
        msg: PlatformMessage,
        state: CrewAIFlowSessionState,
        participants: list[CrewAIFlowParticipantSnapshot],
    ) -> tuple[str, str, CrewAIFlowMetadata] | AmbiguousReply | None:
        """Try to match an inbound message to a pending delegation.

        Returns ``(run_id, delegation_id, run_metadata)`` on a unique match.
        Returns ``None`` for: known echoes, already-recorded replies, no
        candidate set, ambiguous matches (which also record a
        ``reply_ambiguous`` event side-effect).
        """
        # Compute sender's normalized key against the participant snapshot.
        try:
            sender_key = normalize_participant_key(
                msg.sender_id,
                participants=[
                    {"id": p.participant_id, "handle": p.handle, "name": p.handle}
                    for p in participants
                ],
            )
        except CrewAIFlowAmbiguousIdentityError:
            logger.warning(
                "Ambiguous sender identity for %s; treating as ambiguous", msg.sender_id
            )
            for run_id, run in state.runs.items():
                if run.status in (
                    CrewAIFlowRunStatus.FINALIZED,
                    CrewAIFlowRunStatus.FAILED,
                    CrewAIFlowRunStatus.INDETERMINATE,
                ):
                    continue
                for d in run.delegations:
                    if d.status in (
                        CrewAIFlowDelegationStatus.PENDING,
                        CrewAIFlowDelegationStatus.RESERVED,
                    ):
                        return AmbiguousReply(
                            run_id=run_id,
                            parent_message_id=run.parent_message_id,
                            reason="ambiguous_sender_identity",
                        )
            return None

        # Build candidate set: pending delegations across active runs.
        candidates: list[tuple[str, str, CrewAIFlowMetadata]] = []
        for run_id, run in state.runs.items():
            if run.status in (
                CrewAIFlowRunStatus.FINALIZED,
                CrewAIFlowRunStatus.FAILED,
                CrewAIFlowRunStatus.INDETERMINATE,
            ):
                continue
            for d in run.delegations:
                # Rule 2: ignore the router's own delegation echoing back.
                if d.delegation_message_id == msg.id:
                    return None
                # Rule 3: ignore already-processed replies.
                if d.reply_message_id == msg.id:
                    return None
                if d.status not in (
                    CrewAIFlowDelegationStatus.PENDING,
                    CrewAIFlowDelegationStatus.RESERVED,
                ):
                    continue
                if d.target.normalized_key and d.target.normalized_key == sender_key:
                    candidates.append((run_id, d.delegation_id, run))

        if not candidates:
            return None

        # Rule 5: visible correlation token narrows the candidate set.
        token_hits = self._candidates_matching_token(msg.content, candidates)
        if token_hits is not None:
            if len(token_hits) == 1:
                return token_hits[0]
            run_id, _delegation_id, run = candidates[0]
            return AmbiguousReply(
                run_id=run_id,
                parent_message_id=run.parent_message_id,
                reason="correlation_token_mismatch",
            )

        if len(candidates) == 1:
            return candidates[0]

        # Multiple candidates with no token: ambiguous.
        logger.warning(
            "Sender %s matches %d pending delegations without a correlation token",
            msg.sender_id,
            len(candidates),
        )
        run_id, _delegation_id, run = candidates[0]
        return AmbiguousReply(
            run_id=run_id,
            parent_message_id=run.parent_message_id,
            reason="multiple_pending_delegations",
        )

    @staticmethod
    def _candidates_matching_token(
        content: str,
        candidates: list[tuple[str, str, CrewAIFlowMetadata]],
    ) -> list[tuple[str, str, CrewAIFlowMetadata]] | None:
        if not content:
            return None
        match = re.search(r"\[ref:([0-9a-f]{8})\]", content)
        if not match:
            return None
        token = match.group(1)
        hits: list[tuple[str, str, CrewAIFlowMetadata]] = []
        for run_id, delegation_id, run in candidates:
            for d in run.delegations:
                if d.delegation_id != delegation_id:
                    continue
                expected = hashlib.sha256(d.side_effect_key.encode()).hexdigest()[:8]
                if expected == token:
                    hits.append((run_id, delegation_id, run))
        return hits

    async def _maybe_finalize_after_reply(
        self,
        *,
        tools: AgentToolsProtocol,
        room_id: str,
        run_id: str,
    ) -> None:
        """Keep reply handling explicit; synthesis only runs from Flow output."""
        return

    def _snapshot_participants(
        self, tools: AgentToolsProtocol
    ) -> list[CrewAIFlowParticipantSnapshot]:
        participants_attr = getattr(tools, "participants", None)
        raw = participants_attr() if callable(participants_attr) else participants_attr
        if not isinstance(raw, list):
            return []
        snapshot: list[CrewAIFlowParticipantSnapshot] = []
        for p in raw:
            if not isinstance(p, dict):
                continue
            participant_id = str(p.get("id") or "")
            handle = p.get("handle") or p.get("name") or ""
            if not participant_id:
                continue
            normalized = (handle or "").strip().lower().lstrip("@")
            if "/" in normalized:
                normalized = normalized.rsplit("/", 1)[-1]
            snapshot.append(
                CrewAIFlowParticipantSnapshot(
                    participant_id=participant_id,
                    handle=handle or None,
                    normalized_key=normalized,
                )
            )
        return snapshot

    def _build_inputs(
        self,
        *,
        msg: PlatformMessage,
        state: CrewAIFlowSessionState,
        participants: list[CrewAIFlowParticipantSnapshot],
        participants_msg: str | None,
        contacts_msg: str | None,
        room_id: str,
    ) -> dict[str, Any]:
        current_message = self._message_snapshot(msg)
        return {
            "room_id": room_id,
            "message": current_message,
            "current_message": current_message,
            "requester": {
                "id": msg.sender_id,
                "name": getattr(msg, "sender_name", None),
                "type": getattr(msg, "sender_type", None),
            },
            "state": state.model_dump(mode="json"),
            "agent": {
                "name": self.agent_name,
                "description": self.agent_description,
            },
            "participants": [p.model_dump(mode="json") for p in participants],
            "participants_msg": participants_msg,
            "contacts_msg": contacts_msg,
        }

    @staticmethod
    def _message_snapshot(msg: PlatformMessage) -> dict[str, Any]:
        return {
            "id": msg.id,
            "content": msg.content,
            "sender_id": msg.sender_id,
            "sender_name": getattr(msg, "sender_name", None),
            "sender_type": getattr(msg, "sender_type", None),
            "message_type": getattr(msg, "message_type", None),
            "created_at": (
                msg.created_at.isoformat()
                if getattr(msg, "created_at", None) is not None
                else None
            ),
        }
