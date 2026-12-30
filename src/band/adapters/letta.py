"""Letta adapter using AsyncLetta SDK with MCP tool execution."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any, ClassVar

from band_sdk_core import AgentFailure
from pydantic_core import to_jsonable_python
from typing_extensions import Unpack

from band.converters.letta import LettaHistoryConverter, LettaSessionState
from band.core.content import has_visible_content
from band.core.delivery import (
    DeliveryFailedError,
    automatic_mentions,
    finish_automatic_reply,
    reraise_delivery_cause,
)
from band.core.exceptions import BandToolError
from band.core.protocols import (
    FAILURE_CODE_TIMEOUT,
    GENERIC_PROVIDER_FAILURE_MESSAGE,
    AgentToolsProtocol,
    TurnResultAlreadyReported,
)
from band.core.retention.cleanup import spawn_owned
from band.core.simple_adapter import BatchInputAdapter
from band.core.timestamps import assume_utc
from band.core.turn_lifecycle import PROVIDER_UNAVAILABLE_MESSAGE, BackendTurns
from band.core.types import (
    AdapterFeatures,
    Capability,
    Emit,
    FeatureKwargs,
    PlatformMessage,
    ToolEventKey,
    TurnUsage,
    distinct_sender_ids,
    ids_of,
)
from band.integrations.letta.config import (
    LettaAdapterConfig,
    LettaMCPConfig,
    MCPTransport,
    is_letta_cloud_url,
)
from band.integrations.letta.mcp import LettaMCPBridge, bounded_teardown
from band.integrations.letta.orgscope import resolve_org_scoped_headers
from band.integrations.letta.prompts import render_tool_enforcement
from band.integrations.letta.runresponse import (
    CANCELLED_STOP_REASON,
    RunResponse,
    ends_responses_with_the_worker,
)
from band.runtime.activity.toolactivity import end_activity, start_memory_activity
from band.runtime.formatters import format_current_inputs
from band.runtime.prompts import render_system_prompt
from band.runtime.tools import (
    CHAT_ID_FIELD_NAME,
    redact_tool_call_args,
    selected_tool_definitions,
    turn_effect,
)

__all__ = [
    "LettaAdapter",
    "LettaAdapterConfig",
    "LettaMCPConfig",
    "MCPTransport",
]

logger = logging.getLogger(__name__)

_PROVIDER = "letta"

# What Letta's model reads when its turn was stopped while a Band call ran.
STOPPED_DURING_CALL = (
    "The turn was stopped while this call ran. The action may have taken "
    "effect; its result was discarded."
)

RUN_CANCELLED_MESSAGE = "Letta cancelled the run before it finished."


class LettaRunUncertain(Exception):
    """The stream gave no typed, non-cancellation completion of its run.

    A provider-reported cancellation, a transport failure and an end of stream
    without a stop reason each leave the server-side worker's fate unknown to
    the turn. See ``LettaAdapter._cancel_run`` for what can still settle it.
    """


@dataclass(eq=False)
class LettaRun:
    """One room's run: the tools its MCP calls use, its response, and the
    calls it has in flight in this process."""

    client: Any
    agent_id: str
    conversation_id: str | None
    room_id: str
    tools: AgentToolsProtocol
    response: RunResponse
    calls: int = 0
    calls_returned: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.calls_returned.set()

    @contextmanager
    def counting_call(self) -> Iterator[None]:
        """Hold ``calls_returned`` back while one of the run's calls works."""
        self.calls += 1
        self.calls_returned.clear()
        try:
            yield
        finally:
            self.calls -= 1
            if not self.calls:
                self.calls_returned.set()


@dataclass
class RoomContext:
    """Per-room state for a Letta agent."""

    agent_id: str
    conversation_id: str | None = None
    last_interaction: datetime | None = None
    summary: str | None = None
    # The tools of the turn that may still deliver here: kept past its run, for
    # the automatic reply, and cleared when the run is cancelled.
    tools: AgentToolsProtocol | None = None
    # Replay lines from platform history awaiting injection into the next
    # message — set when a fresh Letta agent is created for a room that
    # already has history (cold boot), cleared once delivered.
    pending_seed: list[str] = field(default_factory=list)
    # Set when the MCP registration is released while this room stays in
    # memory (adapter stop): the next registration carries new tool ids, so
    # the room's agent must re-verify attachment before its next turn.
    stale_tools: bool = False
    # Set when the room is left: if its stopped run may still work, the
    # settlement cleans up in place of ``on_cleanup``.
    left: bool = False


class LettaAdapter(BatchInputAdapter[LettaSessionState]):
    """
    Letta adapter using the Letta Python SDK (letta-client).

    Uses MCP tools for platform tool execution — the Letta server calls a Band
    MCP server directly, keeping the adapter out of the tool execution path.
    By default the adapter self-hosts that MCP server in-process (see
    ``LettaMCPConfig``); pointing ``mcp`` at an external band-mcp is the
    Letta Cloud topology.  Supports two modes:

    - **per_room** (default): Each room gets its own Letta agent with isolated
      memory.
    - **shared**: One Letta agent shared across all rooms, with per-room
      isolation via the Conversations API.

    Example (self-hosted Letta, self-hosted MCP — the default):
        adapter = LettaAdapter(
            config=LettaAdapterConfig(
                base_url="http://localhost:8283",
                model="openai/gpt-5.4-mini",
            ),
        )

    Example (Letta Cloud + external band-mcp):
        adapter = LettaAdapter(
            config=LettaAdapterConfig(
                provider_key="your-letta-api-key",
                model="openai/gpt-6-luna",
                mcp=LettaMCPConfig(
                    mode="external",
                    server_url="https://your-band-mcp.example.com/sse",
                ),
            ),
        )
        agent = Agent.create(adapter=adapter, agent_id="...", api_key="...")
        await agent.run()

    ``Emit.TASK_EVENTS`` is more than narration here: the room's Letta
    ``agent_id`` is persisted in task event metadata and read back by
    LettaHistoryConverter to resume the server-side agent. Narrowing
    ``emit`` to exclude it doesn't just silence updates, it also stops
    resumption -- every restart creates a fresh Letta agent instead of
    reattaching. Leave it in ``emit`` unless that's intended.
    """

    SUPPORTED_EMIT: ClassVar[frozenset[Emit]] = frozenset(
        {Emit.TOOL_CALLS, Emit.TASK_EVENTS, Emit.USAGE}
    )
    SUPPORTED_CAPABILITIES: ClassVar[frozenset[Capability]] = frozenset(
        {Capability.MEMORY, Capability.CONTACTS, Capability.TASKS, Capability.FILES}
    )

    def __init__(
        self,
        config: LettaAdapterConfig | None = None,
        *,
        history_converter: LettaHistoryConverter | None = None,
        **features: Unpack[FeatureKwargs],
    ) -> None:
        """
        Initialize the Letta adapter.

        Args:
            config: Adapter settings; defaults to ``LettaAdapterConfig()``,
                which also reads ``LETTA_``-prefixed environment variables.
            history_converter: Custom history converter (optional)
        """
        super().__init__(
            history_converter=history_converter or LettaHistoryConverter(),
            **features,
        )
        self.config = config or LettaAdapterConfig()

        # Letta SDK async client (shared across rooms)
        self._client: Any = None

        # Per-room state
        self._rooms: dict[str, RoomContext] = {}
        self._backend_turns = BackendTurns[LettaRun](
            self._cancel_run, provider=_PROVIDER, requires_confirmation=True
        )
        # One task per stopped run whose room waits for its worker to end.
        self._settling: set[asyncio.Task[None]] = set()

        # Shared mode: single agent ID used across all rooms
        self._shared_agent_id: str | None = None

        # The Band MCP tool path: self-hosted server + Letta registration.
        self._mcp = self._build_mcp_bridge()

        # Protects agent creation and MCP (re)registration only — not held
        # during message handling, so concurrent rooms process in parallel.
        self._rpc_lock = asyncio.Lock()

        # Built during on_started
        self._system_prompt: str = ""

    def _build_mcp_bridge(self) -> LettaMCPBridge:
        return LettaMCPBridge(
            self.config.mcp,
            tool_definitions=selected_tool_definitions(self.features),
            get_tools=self._get_room_tools,
            call_scope=self._room_call,
            teardown_timeout_s=self.config.teardown_timeout_s,
        )

    def apply_effective_features(self, features: AdapterFeatures) -> None:
        """Rebuild the unstarted MCP bridge with negotiated features."""
        super().apply_effective_features(features)
        self._mcp = self._build_mcp_bridge()

    def _get_room_tools(self, room_id: str) -> AgentToolsProtocol | None:
        """The running run's tools, for the self-hosted MCP server.

        A call names only its room, so once the run ends or its cancel is asked
        for, calls are refused even while the turn still delivers its reply.
        """
        run = self.backend_turns.active_handle(room_id)
        return None if run is None else run.tools

    @contextmanager
    def _room_call(self, room_id: str) -> Iterator[None]:
        """Tie a Band tool call to the run it was made for.

        The result of a call that outlives its run's stop is withheld, or the
        room's Letta agent would remember it in the next turn.
        """
        run = self.backend_turns.active_handle(room_id)
        if run is None:
            raise BandToolError(STOPPED_DURING_CALL)
        with run.counting_call():
            yield
        if not self.backend_turns.is_active(room_id, run):
            raise BandToolError(STOPPED_DURING_CALL)

    async def on_started(self, agent_name: str, agent_description: str) -> None:
        """Build system prompt, create Letta SDK client, wire the MCP tool path."""
        await super().on_started(agent_name, agent_description)

        self._system_prompt = render_system_prompt(
            agent_name=agent_name,
            agent_description=agent_description,
            custom_section=self.config.custom_section,
            include_base_instructions=self.config.include_base_instructions,
            features=self.features,
        )

        self._client = await self._build_client(agent_name)

        # Fail loud at startup if the tool path cannot be wired — the adapter
        # is useless without it.
        await self._mcp.ensure_ready(self._client)

        logger.info(
            "Letta adapter started for agent: %s (mode=%s, mcp=%s)",
            agent_name,
            self.config.mode,
            self.config.mcp.mode,
        )

    async def _build_client(self, agent_name: str) -> Any:
        """Construct the AsyncLetta SDK client, org-scoped for self-hosted servers.

        Self-hosted Letta dedupes MCP-discovered Tool rows by
        (name, organization_id): with no user_id header, every instance
        resolves to the same default org, and a second instance's MCP
        registration silently re-points the first instance's tool row to
        its own server. Scoping each instance to its own org+user closes
        that collision. Cloud is never scoped (org_scoped=True against it
        is already rejected at config construction — see LettaAdapterConfig).
        """
        try:
            from letta_client import (  # type: ignore[import-not-found]  # optional dependency  # noqa: PLC0415
                AsyncLetta,
            )
        except ImportError:
            raise ImportError(
                "letta-client is required for LettaAdapter. "
                "Install with: pip install band-sdk[letta]"
            )

        client_kwargs: dict[str, Any] = {
            "base_url": self.config.base_url,
        }
        if self.config.provider_key:
            client_kwargs["api_key"] = self.config.provider_key
        if self.config.project:
            client_kwargs["project"] = self.config.project

        org_scoped = (
            self.config.org_scoped
            if self.config.org_scoped is not None
            else not is_letta_cloud_url(self.config.base_url)
        )
        if org_scoped:
            client_kwargs["default_headers"] = await resolve_org_scoped_headers(
                base_url=self.config.base_url,
                agent_name=agent_name,
                bearer_token=self.config.provider_key,
            )

        client = AsyncLetta(**client_kwargs)
        if org_scoped:
            # A fresh org has zero Tool rows; base tools (send_message, etc.)
            # are seeded lazily only by this list call (GET /v1/tools/ with
            # upsert_base_tools). Nothing else in this adapter's flow reaches
            # it, so the first agents.create(include_base_tools=True) in a
            # fresh org would otherwise raise before the agent exists.
            await client.tools.list()
        return client

    # ------------------------------------------------------------------
    # Message handling
    # ------------------------------------------------------------------

    @property
    def backend_turns(self) -> BackendTurns[LettaRun]:
        return self._backend_turns

    async def on_turn(
        self,
        messages: Sequence[PlatformMessage],
        tools: AgentToolsProtocol,
        history: LettaSessionState,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> None:
        """Handle one turn over its original messages via Letta API with MCP tools."""
        if not self._client:
            logger.error(
                "Letta client not initialized, dropping messages %s",
                ids_of(messages),
            )
            message = "Letta adapter not initialized"
            await tools.send_failure(AgentFailure(_PROVIDER, message))
            raise RuntimeError(message)

        # Before anything is bound or created: a room whose last run could not
        # be proven stopped fails this input terminally.
        await self.backend_turns.require_admission(room_id, tools)

        # Lock only protects MCP/agent setup, not the full message path.
        # This allows concurrent rooms to process messages in parallel. Both
        # ensures are idempotent; the outer check just avoids the lock on the
        # established-room fast path. The MCP path may need re-registering
        # after cleanup_all released it — retained rooms then carry
        # stale_tools so their agents re-sync against the new registration.
        try:
            room_ctx = self._rooms.get(room_id)
            if not self._mcp.ready or room_ctx is None or room_ctx.stale_tools:
                async with self._rpc_lock:
                    await self._mcp.ensure_ready(self._client)
                    await self._ensure_agent(room_id, history, tools)
        except Exception:
            logger.exception("Room %s: Failed to prepare Letta session", room_id)
            await tools.send_failure(
                AgentFailure(_PROVIDER, GENERIC_PROVIDER_FAILURE_MESSAGE)
            )
            raise

        await self._handle_turn(
            messages=messages,
            tools=tools,
            history=history,
            participants_msg=participants_msg,
            contacts_msg=contacts_msg,
            is_session_bootstrap=is_session_bootstrap,
            room_id=room_id,
        )

    async def _handle_turn(
        self,
        messages: Sequence[PlatformMessage],
        tools: AgentToolsProtocol,
        history: LettaSessionState,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> None:
        """Run one Letta turn: resolve the room, compose the message, send."""
        if (room_ctx := await self._room_context(room_id, history, tools)) is None:
            logger.error("Room %s: No Letta agent context, dropping message", room_id)
            message = "Letta agent context unavailable"
            await tools.send_failure(AgentFailure(_PROVIDER, message))
            raise RuntimeError(message)

        content = self._compose_turn_content(
            messages,
            room_ctx,
            participants_msg,
            contacts_msg,
            is_session_bootstrap=is_session_bootstrap,
            room_id=room_id,
        )
        await self._run_turn(messages, tools, room_ctx, content, room_id)

    async def _room_context(
        self,
        room_id: str,
        history: LettaSessionState,
        tools: AgentToolsProtocol,
    ) -> RoomContext | None:
        """The room's context — normally pre-created by ``on_message``; falls
        back to creating the agent when a racing cleanup popped the room."""
        if (room_ctx := self._rooms.get(room_id)) is not None:
            return room_ctx
        async with self._rpc_lock:
            if (room_ctx := self._rooms.get(room_id)) is not None:
                return room_ctx
            await self._ensure_agent(room_id, history, tools)
        return self._rooms.get(room_id)

    def _compose_turn_content(
        self,
        messages: Sequence[PlatformMessage],
        room_ctx: RoomContext,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> str:
        """Assemble the turn's single user-message body.

        Letta's API takes one user message per call, so system context rides
        inline as ``[System]:`` lines: the one-shot cold-boot history seed, a
        rejoin note after absence, the shared-mode room-id hint (a shared
        instruction block cannot carry a per-room id), participants/contacts
        updates, then the turn's current inputs.
        """
        parts: list[str] = []

        if seed := room_ctx.pending_seed:
            parts.append(
                "[System]: You are joining an ongoing conversation. Earlier "
                "messages in this room, oldest first (prior context only — "
                "do not answer them again):\n" + "\n".join(seed)
            )

        if is_session_bootstrap and room_ctx.last_interaction:
            rejoin = (
                "[System]: You have rejoined this room after "
                f"{self._format_time_ago(room_ctx.last_interaction)}."
            )
            if room_ctx.summary:
                rejoin += f" Previous topic: {room_ctx.summary}"
            parts.append(rejoin)

        if self.config.mcp.mode == "self_host" and self.config.mode == "shared":
            parts.append(
                f"[System]: Current {CHAT_ID_FIELD_NAME}: {room_id} — pass it as "
                f"the `{CHAT_ID_FIELD_NAME}` argument in every tool call."
            )

        if participants_msg:
            parts.append(f"[System]: {participants_msg}")
        if contacts_msg:
            parts.append(f"[System]: {contacts_msg}")

        parts.append(format_current_inputs(messages))
        return "\n\n".join(parts)

    async def _run_turn(
        self,
        messages: Sequence[PlatformMessage],
        tools: AgentToolsProtocol,
        room_ctx: RoomContext,
        content: str,
        room_id: str,
    ) -> None:
        """Send one turn to Letta and record its outcome on the room context."""
        logger.info(
            "Room %s: Sending message to Letta agent %s", room_id, room_ctx.agent_id
        )
        try:
            final_text_parts = await self._send_message(
                agent_id=room_ctx.agent_id,
                content=content,
                tools=tools,
                room_ctx=room_ctx,
                room_id=room_id,
                reply_to_sender_ids=distinct_sender_ids(messages),
            )
        except DeliveryFailedError as e:
            reraise_delivery_cause(e)
        except TurnResultAlreadyReported:
            raise
        except Exception:
            logger.exception("Room %s: Error during Letta turn", room_id)
            await tools.send_failure(
                AgentFailure(_PROVIDER, GENERIC_PROVIDER_FAILURE_MESSAGE)
            )
            raise
        else:
            if final_text_parts:
                room_ctx.summary = self._extract_summary(
                    final_text_parts, self.config.summary_max_length
                )

    async def _send_message(
        self,
        agent_id: str,
        content: str,
        tools: AgentToolsProtocol,
        room_ctx: RoomContext,
        room_id: str,
        reply_to_sender_ids: Sequence[str] = (),
    ) -> list[str]:
        """Send message to Letta and observe tool execution events.

        With MCP tools, the Letta server calls the MCP server directly.
        The adapter only observes tool_call_message / tool_return_message
        events in the response for execution reporting and auto-relay detection.

        Returns the list of assistant text parts collected during the turn.
        """
        messages = [{"role": "user", "content": content}]
        # Per-turn token usage. Reachable only on the per_room path, where the
        # non-streamed LettaResponse carries an aggregate .usage; the shared-mode
        # Conversations stream exposes no such aggregate, so it stays empty (N-A).
        # Emitted on every exit via the finally.
        turn_usage = TurnUsage()

        conversation_id = self._shared_conversation(room_ctx)
        run = LettaRun(
            self._client,
            agent_id,
            conversation_id,
            room_id,
            tools,
            RunResponse(
                partial(
                    self._open_stream, self._client, agent_id, conversation_id, messages
                )
            ),
        )
        try:
            try:
                # turn_timeout_s bounds only the round-trip to Letta -- response
                # processing (including deliver_reply, below) runs unbounded so a
                # slow Band-side delivery is never mislabeled as a Letta timeout.
                async with self.backend_turns.running(room_id, run):
                    room_ctx.tools = tools
                    run.response.start()
                    try:
                        async with asyncio.timeout(self.config.turn_timeout_s):
                            response_messages, turn_usage = await self._call_provider(
                                run
                            )
                    except (TimeoutError, LettaRunUncertain):
                        await self.backend_turns.stop(room_id)
                        raise
                room_ctx.pending_seed = []
                room_ctx.last_interaction = datetime.now(UTC)
            except LettaRunUncertain as uncertain:
                logger.error(
                    "Room %s: Letta run did not complete: %s",
                    room_id,
                    uncertain,
                    exc_info=uncertain,
                )
                await tools.send_failure(
                    AgentFailure(
                        _PROVIDER,
                        RUN_CANCELLED_MESSAGE
                        if run.response.cancelled
                        and not self.backend_turns.unavailable(room_id)
                        else PROVIDER_UNAVAILABLE_MESSAGE,
                    )
                )
                raise TurnResultAlreadyReported("Letta run did not complete") from None
            except TimeoutError:
                # Caught and reported here, at the exact call this timeout
                # bounds -- a TimeoutError surfacing from anywhere else in
                # this method (e.g. tool-event reporting below) is a
                # genuine unrelated failure, not a Letta provider timeout,
                # and must reach _run_turn's generic exception handler
                # instead of being conflated with this one.
                logger.error(
                    "Room %s: Letta turn timed out after %ss",
                    room_id,
                    self.config.turn_timeout_s,
                )
                await tools.send_failure(
                    AgentFailure(
                        _PROVIDER,
                        f"Letta agent response timed out after {self.config.turn_timeout_s}s",
                        FAILURE_CODE_TIMEOUT,
                    )
                )
                raise TurnResultAlreadyReported(
                    "Letta provider call timed out"
                ) from None

            return await self._process_response_messages(
                response_messages,
                tools,
                room_id,
                reply_to_sender_ids,
            )
        finally:
            if self.backend_turns.unconfirmed_handle(room_id) is not run:
                run.response.close()
            # No-op unless Emit.USAGE is on; best-effort, never raises.
            await self.emit_usage(tools, turn_usage)

    def _shared_conversation(self, room_ctx: RoomContext) -> str | None:
        """The room's conversation when turns go through the Conversations API."""
        return room_ctx.conversation_id if self.config.mode == "shared" else None

    async def _call_provider(self, run: LettaRun) -> tuple[list[Any], TurnUsage]:
        """Consume live provider phases; buffer durable output outside its timeout."""
        response_messages: list[Any] = []
        usage = TurnUsage()
        compaction: tuple[object, object, object] | None = None
        completed = False
        incoming = run.response.messages()
        try:
            while True:
                try:
                    message = await anext(incoming)
                except StopAsyncIteration:
                    break
                except Exception as error:
                    if not run.response.opened:
                        raise
                    if completed:
                        # A typed completion already settled the run; trailing
                        # transport noise must not latch the room unavailable.
                        logger.warning(
                            "Ignoring trailing Letta stream error after completion (%s)",
                            type(error).__name__,
                        )
                        break
                    # Any transport failure leaves the run's fate unknown.
                    raise LettaRunUncertain(
                        f"stream failed ({type(error).__name__})"
                    ) from error
                identity = (
                    getattr(message, "run_id", None),
                    getattr(message, "step_id", None),
                )
                match getattr(message, "message_type", None):
                    case "error_message":
                        raise RuntimeError("Letta stream reported a provider failure")
                    case "event_message" if (
                        getattr(message, "event_type", None) == "compaction"
                    ):
                        if getattr(message, "is_err", False):
                            raise RuntimeError("Letta compaction failed")
                        if compaction is None:
                            token = object()
                            compaction = (*identity, token)
                            await start_memory_activity(run.tools, token)
                    case "summary_message":
                        if compaction is not None and compaction[:2] == identity:
                            await end_activity(run.tools, compaction[2])
                            compaction = None
                    case "usage_statistics":
                        if not run.conversation_id:
                            usage = self._usage_from_statistics(message)
                    case "stop_reason":
                        if message.stop_reason == CANCELLED_STOP_REASON:
                            raise LettaRunUncertain("provider reported cancellation")
                        completed = True
                        response_messages.append(message)
                    case _:
                        response_messages.append(message)
            if not completed:
                raise LettaRunUncertain("stream ended without a stop reason")
            return response_messages, usage
        finally:
            if compaction is not None:
                await end_activity(run.tools, compaction[2])

    @staticmethod
    async def _open_stream(
        client: Any,
        agent_id: str,
        conversation_id: str | None,
        messages: list[dict[str, str]],
    ) -> Any:
        options = {
            "messages": messages,
            "streaming": True,
            "stream_tokens": False,
            "include_compaction_messages": True,
        }
        if conversation_id:
            return await client.conversations.messages.create(
                conversation_id=conversation_id, **options
            )
        return await client.agents.messages.create(agent_id=agent_id, **options)

    async def _cancel_run(self, run: LettaRun) -> None:
        """Abandon the room's run: revoke its origin, then ask Letta to cancel.

        The cancel only shortens the wait. Letta answers it, and marks the run
        cancelled, while the worker may still be inside a tool, so the room
        reopens on the run's own end instead: see ``_settle``.
        """
        if (room_ctx := self._rooms.get(run.room_id)) is not None:
            # The abandoned turn may not deliver its reply either.
            room_ctx.tools = None
        settling = spawn_owned(
            self._settle(run), label=f"Letta run settlement for room {run.room_id}"
        )
        self._settling.add(settling)
        settling.add_done_callback(self._settling.discard)
        # Shielded: the stop's budget bounds this wait, never the settlement.
        await asyncio.shield(settling)

    async def _request_cancel(self, run: LettaRun) -> None:
        """Ask Letta to cancel exactly this run.

        Without the id it cancels whatever the agent runs when the request
        lands, which may be the room's next turn.
        """
        if (run_id := await run.response.run_id()) is None:
            return
        try:
            await run.client.agents.messages.cancel(run.agent_id, run_ids=[run_id])
        except Exception as error:  # noqa: BLE001 -- the run's own end decides, not this answer
            logger.warning(
                "Room %s: Letta did not accept the run cancel: %r", run.room_id, error
            )

    async def _settle(self, run: LettaRun) -> None:
        """Reopen the room once its stopped run provably ended, else close it."""
        cancelling = asyncio.create_task(self._request_cancel(run))
        ended = False
        try:
            unproven = await self._why_unproven(run)
            if ended := unproven is None:
                # Before reopening: a rejoined room must not share the agent
                # with its own cleanup.
                await self._forget_if_left(run.room_id)
            else:
                logger.warning(
                    "Room %s: cannot prove that the stopped Letta run ended: %s",
                    run.room_id,
                    unproven,
                )
                self.backend_turns.mark_unavailable(run.room_id)
                # The response stays open until it names the run to cancel.
                await cancelling
        finally:
            cancelling.cancel()
            run.response.close()
            if ended:
                self.backend_turns.confirm_stopped(run.room_id, run)
            else:
                self.backend_turns.mark_unavailable(run.room_id)

    async def _why_unproven(self, run: LettaRun) -> str | None:
        """Wait for the run's end; why nothing here can prove it, if so.

        An external Band MCP server's calls are invisible here, so nothing
        shows that the last one returned.
        """
        if self.config.mcp.is_external:
            return "an external MCP server runs its Band calls"
        if not await ends_responses_with_the_worker(run.client, self.config.base_url):
            return "the Letta server is not a verified one"
        if (unproven := await run.response.why_unproven()) is not None:
            return unproven
        await run.calls_returned.wait()
        return None

    async def _process_response_messages(
        self,
        response_messages: list[Any],
        tools: AgentToolsProtocol,
        room_id: str,
        reply_to_sender_ids: Sequence[str],
    ) -> list[str]:
        """Observe Letta response messages: report tool events, auto-relay text.

        Returns the list of assistant text parts collected during the turn.
        """
        final_text_parts: list[str] = []
        calls_awaiting_return: dict[str, Any] = {}
        stop_reason: str | None = None
        for resp_msg in response_messages:
            match getattr(resp_msg, "message_type", None):
                case "assistant_message":
                    if text := (getattr(resp_msg, "content", "") or ""):
                        final_text_parts.append(text)
                case "stop_reason":
                    stop_reason = resp_msg.stop_reason
                case "tool_call_message":
                    # MCP tool calls executed server-side — observe only.
                    # tool_call alone holds only the first parallel call.
                    for call in resp_msg.tool_calls or [resp_msg.tool_call]:
                        calls_awaiting_return[call.tool_call_id] = call
                        await self._report_tool_call(tools, call)
                case "tool_return_message":
                    # A server that sends no tool_returns puts its one
                    # result on the message itself.
                    for result in resp_msg.tool_returns or [resp_msg]:
                        call = calls_awaiting_return.pop(result.tool_call_id, None)
                        tool_name = call.name if call else "unknown"
                        self._record_external_tool_return(tools, tool_name, result)
                        await self._report_execution_event(
                            tools,
                            "tool_result",
                            tool_name,
                            {
                                ToolEventKey.NAME: tool_name,
                                ToolEventKey.OUTPUT: result.tool_return,
                            },
                        )

        # If the agent already settled its reply through an MCP tool (a message on
        # the platform, or band_no_reply) — nothing to relay.  Otherwise fall back
        # to relaying the assistant text so the user still sees a response —
        # loudly, because a turn landing here means the MCP tool path went unused
        # (a dead tool path would otherwise hide behind green relays).  With
        # auto_relay disabled the text is dropped and the turn verdict decides.
        if tools.turn.replied:
            logger.debug(
                "Room %s: Agent settled its reply via a Band tool, skipping auto-relay",
                room_id,
            )
        elif not final_text_parts:
            # The stop reason tells an empty model answer apart from a
            # provider-side stop when the turn is then judged missing a reply.
            logger.log(
                logging.DEBUG if tools.turn.complete else logging.WARNING,
                "Room %s: Letta turn produced no reply or text (stop_reason=%s)",
                room_id,
                stop_reason,
            )
        elif not self.config.auto_relay:
            logger.error(
                "Room %s: Agent did not call %s and auto-relay is disabled; "
                "dropping assistant text",
                room_id,
                self._mcp.send_message_tool,
            )
        else:
            logger.warning(
                "Room %s: Agent did not call %s — auto-relaying assistant text",
                room_id,
                self._mcp.send_message_tool,
            )

        reply = "\n\n".join(final_text_parts) if self.config.auto_relay else None
        if not tools.turn.replied and (
            has_visible_content(reply or "") or not tools.turn.complete
        ):
            mentions = await automatic_mentions(tools, reply_to_sender_ids)
            room_ctx = self._rooms.get(room_id)
            if room_ctx is None or room_ctx.tools is not tools:
                raise asyncio.CancelledError
            await finish_automatic_reply(tools, reply, mentions)

        return final_text_parts

    def _record_external_tool_return(
        self, tools: AgentToolsProtocol, tool_name: str, result: Any
    ) -> None:
        """Record an external band-mcp call's effect on the turn.

        A self-hosted call runs on this room's own tools, which record it
        themselves; an external server's call is visible only in the stream.
        """
        if self.config.mcp.is_external and result.status == "success":
            tools.turn.record(turn_effect(tool_name))

    async def _report_tool_call(self, tools: AgentToolsProtocol, call: Any) -> None:
        # ToolCall.arguments is a JSON string (letta_client's own wire shape);
        # parse it so redact_tool_call_args can replace band_send_room_file's
        # content field -- reporting the raw string would put real file bytes
        # in this event.
        try:
            arguments = json.loads(call.arguments)
        except (TypeError, ValueError):
            arguments = call.arguments
        if isinstance(arguments, dict):
            arguments = redact_tool_call_args(call.name, arguments)
        await self._report_execution_event(
            tools,
            "tool_call",
            call.name,
            {ToolEventKey.NAME: call.name, ToolEventKey.ARGS: arguments},
        )

    async def _report_execution_event(
        self,
        tools: AgentToolsProtocol,
        event_type: str,
        tool_name: str,
        payload: dict[str, Any],
    ) -> None:
        """Emit a tool_call/tool_result event when EXECUTION reporting is on.

        The send tools stay silent — their execution already produces visible
        platform output, so reporting them would be duplicate noise.
        """
        if Emit.TOOL_CALLS not in self.features.emit:
            return
        if tool_name in self._mcp.silent_reporting_tools:
            return
        # A multimodal tool return is a list of letta_client content models.
        content = json.dumps(payload, default=to_jsonable_python)
        await tools.send_event(content=content, message_type=event_type)

    # ------------------------------------------------------------------
    # Letta agent lifecycle
    # ------------------------------------------------------------------

    async def _ensure_agent(
        self,
        room_id: str,
        history: LettaSessionState,
        tools: AgentToolsProtocol,
    ) -> str:
        """Ensure a Letta agent exists for this room, creating or resuming."""
        # Already have an agent for this room; if the MCP registration
        # rotated since it was wired (release + re-register), its old tool
        # ids died with the old registration — re-verify attachment first.
        if (room_ctx := self._rooms.get(room_id)) is not None:
            if room_ctx.stale_tools:
                if await self._verify_mcp_tools_attached(room_ctx.agent_id):
                    room_ctx.stale_tools = False
                else:
                    raise RuntimeError(
                        "MCP tools are not attached to the Letta agent after "
                        "registration rotation"
                    )
            return room_ctx.agent_id

        if self.config.mode == "shared":
            return await self._ensure_shared_agent(room_id, history, tools)
        return await self._ensure_per_room_agent(room_id, history, tools)

    async def _resume_agent(self, agent_id: str, room_id: str) -> bool:
        """Resume an existing Letta agent: retrieve it, refresh its instruction
        block, and re-attach any missing MCP tools.  False when it cannot be
        resumed (deleted agent, unreachable server) — callers then create fresh.
        """
        try:
            await self._client.agents.retrieve(agent_id)
            await self._update_instruction_block(agent_id, room_id)
            await self._verify_mcp_tools_attached(agent_id)
            return True
        except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
            logger.warning(
                "Room %s: Failed to resume agent %s: %s", room_id, agent_id, e
            )
            return False

    def _resume_candidate(self, history: LettaSessionState) -> str | None:
        """The agent id to try resuming.

        Per-room mode only resumes from persisted room history — never from
        ``config.agent_id``, which would converge unrelated rooms onto one
        Letta agent and clobber each other's persona blocks.  Shared mode also
        accepts ``config.agent_id`` as a bootstrap hint for the lone agent.
        """
        if history.has_agent():
            return history.agent_id
        if self.config.mode == "shared":
            return self.config.agent_id
        return None

    async def _ensure_shared_agent(
        self,
        room_id: str,
        history: LettaSessionState,
        tools: AgentToolsProtocol,
    ) -> str:
        """Ensure a shared agent and per-room conversation exist."""
        # Create or resume the shared agent (once)
        if not self._shared_agent_id:
            resume_agent_id = self._resume_candidate(history)
            if resume_agent_id and await self._resume_agent(resume_agent_id, room_id):
                self._shared_agent_id = resume_agent_id
                logger.info("Shared mode: Resumed agent %s", resume_agent_id)
            else:
                self._shared_agent_id = await self._create_agent()
                logger.info("Shared mode: Created agent %s", self._shared_agent_id)
        else:
            # The MCP registration (and its tool ids) may have rotated since
            # the agent was wired — e.g. a self-hosted server restart after a
            # full room cleanup — so re-verify attachment for each new room.
            await self._verify_mcp_tools_attached(self._shared_agent_id)

        # Resume the room's persisted conversation when one exists — a fresh
        # conversation would silently drop the room's conversational context.
        conversation_id = None
        if history.conversation_id:
            try:
                conversation = await self._client.conversations.retrieve(
                    history.conversation_id
                )
                conv_agent_id = getattr(conversation, "agent_id", None)
                if conv_agent_id and conv_agent_id != self._shared_agent_id:
                    logger.warning(
                        "Room %s: Conversation %s belongs to agent %s, not "
                        "shared agent %s — creating a fresh conversation",
                        room_id,
                        history.conversation_id,
                        conv_agent_id,
                        self._shared_agent_id,
                    )
                else:
                    conversation_id = history.conversation_id
                    logger.info(
                        "Room %s: Resumed conversation %s", room_id, conversation_id
                    )
            except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
                logger.warning(
                    "Room %s: Failed to resume conversation %s: %s",
                    room_id,
                    history.conversation_id,
                    e,
                )

        room_ctx = RoomContext(agent_id=self._shared_agent_id)
        if conversation_id is None:
            conversation = await self._client.conversations.create(
                agent_id=self._shared_agent_id,
            )
            conversation_id = conversation.id
            # A brand-new conversation for a room with history: seed it (the
            # shared agent's other conversations never saw this room's messages).
            if history.replay_messages:
                room_ctx.pending_seed = list(history.replay_messages)
            logger.info(
                "Room %s: Created conversation %s for shared agent %s",
                room_id,
                conversation_id,
                self._shared_agent_id,
            )
        room_ctx.conversation_id = conversation_id
        self._rooms[room_id] = room_ctx

        await self._emit_task_event(
            tools, room_id, self._shared_agent_id, conversation_id
        )
        return self._shared_agent_id

    async def _ensure_per_room_agent(
        self,
        room_id: str,
        history: LettaSessionState,
        tools: AgentToolsProtocol,
    ) -> str:
        """Ensure a per-room Letta agent exists."""
        # Try to resume: prefer history agent_id, fall back to config agent_id
        resume_agent_id = self._resume_candidate(history)
        if resume_agent_id and await self._resume_agent(resume_agent_id, room_id):
            self._rooms[room_id] = RoomContext(
                agent_id=resume_agent_id,
                conversation_id=history.conversation_id or None,
            )
            logger.info("Room %s: Resumed Letta agent %s", room_id, resume_agent_id)
            await self._emit_task_event(tools, room_id, resume_agent_id)
            return resume_agent_id

        # Create new agent; seed it from platform history when the room
        # already has some (no live agent to resume — the cold-boot case).
        agent_id = await self._create_agent(room_id)

        room_ctx = RoomContext(agent_id=agent_id)
        if history.replay_messages:
            room_ctx.pending_seed = list(history.replay_messages)
            logger.info(
                "Room %s: Seeding new Letta agent %s with %d history lines",
                room_id,
                agent_id,
                len(history.replay_messages),
            )
        self._rooms[room_id] = room_ctx
        logger.info("Room %s: Created Letta agent %s", room_id, agent_id)

        await self._emit_task_event(tools, room_id, agent_id)
        return agent_id

    def _instruction_text(self, room_id: str | None) -> str:
        """The instruction block content: tool enforcement + system prompt.

        The room id is rendered into the enforcement only when the tool
        schemas require it per call (self-hosted MCP) and the agent serves
        exactly one room (per_room mode) — shared agents get the room id as a
        per-message [System] line instead.
        """
        base = self.config.persona or self._system_prompt
        include_room = (
            room_id
            if self.config.mcp.mode == "self_host" and self.config.mode == "per_room"
            else None
        )
        return (
            render_tool_enforcement(
                self._mcp.send_message_tool,
                self._mcp.send_event_tool,
                room_id=include_room,
            )
            + base
        )

    async def _create_agent(self, room_id: str | None = None) -> str:
        """Create a new Letta agent with MCP tools attached."""
        # The persona block (tool enforcement + system prompt) leads.
        persona = {"label": "persona", "value": self._instruction_text(room_id)}
        create_kwargs: dict[str, Any] = {
            "memory_blocks": [persona, *self.config.memory_blocks],
            "include_base_tools": True,
        }
        if self.config.model:
            create_kwargs["model"] = self.config.model
        # Letta's Docker server requires an embedding model on agent create.
        if self.config.embedding:
            create_kwargs["embedding"] = self.config.embedding
        if self.config.model_settings:
            create_kwargs["model_settings"] = self.config.model_settings

        agent = await self._client.agents.create(**create_kwargs)
        agent_id = agent.id

        # Attach MCP tools to the agent
        await self._attach_mcp_tools(agent_id)

        return agent_id

    @staticmethod
    def _is_stale_tool_error(error: Exception) -> bool:
        """Whether an attach failure means the tool id is gone from the org.

        A 404 "tool not found in organization" says the cached id died with its
        registration's tool rows (deleted out from under us) — recoverable by
        re-registering.  Other errors (transient network, auth) are not.
        """
        if getattr(error, "status_code", None) == 404:
            return True
        return "not found in organization" in str(error)

    async def _attach_tools(self, agent_id: str, tool_ids: list[str]) -> bool:
        """Attach each tool id to the agent.

        Returns False if an attach failed because the id is stale (a 404) — the
        caller should re-register and retry, since the remaining ids share the
        same dead registration.  Other failures are logged and tolerated.
        """
        for tool_id in tool_ids:
            try:
                await self._client.agents.tools.attach(
                    agent_id=agent_id, tool_id=tool_id
                )
            except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
                if self._is_stale_tool_error(e):
                    logger.warning(
                        "Agent %s: MCP tool %s is gone from the org "
                        "(registration's tool rows deleted)",
                        agent_id,
                        tool_id,
                    )
                    return False
                logger.warning(
                    "Failed to attach MCP tool %s to agent %s: %s",
                    tool_id,
                    agent_id,
                    e,
                )
        return True

    async def _reregister_and_mark_stale(self, *, wired_agent_id: str) -> None:
        """Re-register the MCP path and flag other rooms to re-sync their tools.

        Re-registration can mint new tool ids; any other room whose agent was
        wired to the now-dead ids must re-verify attachment on its next turn
        (its early-return fast path would otherwise run with dead tools).
        ``wired_agent_id`` is the agent the caller re-attaches inline, so it is
        left unmarked.
        """
        await self._mcp.reregister(self._client)
        for room_ctx in self._rooms.values():
            if room_ctx.agent_id != wired_agent_id:
                room_ctx.stale_tools = True

    async def _attach_mcp_tools(self, agent_id: str) -> None:
        """Attach all discovered MCP tools to a Letta agent.

        Self-heals once from stale ids: a 404 means the cached ids died in the
        org, so re-register to re-sync fresh ones and retry.
        """
        if not await self._attach_tools(agent_id, self._mcp.tool_ids):
            logger.warning(
                "Agent %s: MCP tool ids stale; re-registering the Band MCP path",
                agent_id,
            )
            await self._reregister_and_mark_stale(wired_agent_id=agent_id)
            await self._attach_tools(agent_id, self._mcp.tool_ids)
        logger.debug(
            "Attached %d MCP tools to agent %s",
            len(self._mcp.tool_ids),
            agent_id,
        )

    async def _list_attached_tool_ids(self, agent_id: str) -> set[str]:
        """The ids of tools currently attached to a Letta agent."""
        result = await self._client.agents.tools.list(agent_id=agent_id)
        if isinstance(result, list):
            tools = result
        elif hasattr(result, "items"):
            tools = list(result.items)
        else:
            tools = [t async for t in result]
        return {t.id for t in tools if getattr(t, "id", None)}

    async def _verify_mcp_tools_attached(self, agent_id: str) -> bool:
        """Verify MCP tools are attached to an existing agent, re-attach if needed.

        Best-effort: failures are logged, not raised.  Returns False when the
        agent may still be missing tools, so callers tracking staleness can
        retry on the next turn instead of considering the agent synced.  Recovers
        once from stale ids (a 404) by re-registering and re-attaching the fresh
        set — mirrors ``_attach_mcp_tools``.
        """
        try:
            attached_ids = await self._list_attached_tool_ids(agent_id)
        except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
            logger.warning("Failed to verify MCP tools for agent %s: %s", agent_id, e)
            return False

        missing = [tid for tid in self._mcp.tool_ids if tid not in attached_ids]
        if not missing:
            return True
        logger.info(
            "Agent %s missing %d MCP tools, re-attaching", agent_id, len(missing)
        )
        if await self._attach_tools(agent_id, missing):
            return True
        # Stale ids — re-register for a fresh set, then re-attach all of them.
        logger.warning(
            "Agent %s: MCP tool ids stale during verify; re-registering", agent_id
        )
        await self._reregister_and_mark_stale(wired_agent_id=agent_id)
        return await self._attach_tools(agent_id, self._mcp.tool_ids)

    # Labels tried (in order) when injecting the system prompt into a
    # pre-existing agent's memory.  "persona" is the Letta default; others
    # are common alternatives created by Letta Cloud templates.
    _INSTRUCTION_BLOCK_LABELS: tuple[str, ...] = (
        "persona",
        "custom_instructions",
        "system_instructions",
    )

    async def _update_instruction_block(self, agent_id: str, room_id: str) -> None:
        """Update (or create) a memory block with the Band system prompt."""
        value = self._instruction_text(room_id)

        # Try known instruction-block labels in priority order
        for label in self._INSTRUCTION_BLOCK_LABELS:
            try:
                await self._client.agents.blocks.update(
                    label,
                    agent_id=agent_id,
                    value=value,
                )
                logger.debug(
                    "Room %s: Updated %r block for agent %s",
                    room_id,
                    label,
                    agent_id,
                )
                return
            except Exception:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
                # Label not found on this agent, try next
                logger.debug(
                    "Room %s: Block %r not found for agent %s, trying next",
                    room_id,
                    label,
                    agent_id,
                )
                continue

        # None of the known labels exist — create a "persona" block
        try:
            block = await self._client.blocks.create(
                label="persona",
                value=value,
            )
            await self._client.agents.blocks.attach(
                block.id,
                agent_id=agent_id,
            )
            logger.debug(
                "Room %s: Created and attached persona block for agent %s",
                room_id,
                agent_id,
            )
        except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
            logger.warning(
                "Room %s: Could not update or create instruction block: %s",
                room_id,
                e,
            )

    async def _emit_task_event(
        self,
        tools: AgentToolsProtocol,
        room_id: str,
        agent_id: str,
        conversation_id: str | None = None,
    ) -> None:
        """Emit a task event with agent/room mapping metadata."""
        if Emit.TASK_EVENTS not in self.features.emit:
            return
        try:
            if conversation_id is None:
                room_ctx = self._rooms.get(room_id)
                conversation_id = room_ctx.conversation_id if room_ctx else None
            metadata: dict[str, Any] = {
                "letta_agent_id": agent_id,
                "letta_room_id": room_id,
                "letta_created_at": datetime.now(UTC).isoformat(),
            }
            if conversation_id:
                metadata["letta_conversation_id"] = conversation_id
            await tools.send_event(
                content=f"Letta agent {agent_id} active for room {room_id}",
                message_type="task",
                metadata=metadata,
            )
        except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
            logger.warning("Failed to emit task event: %s", e)

    # ------------------------------------------------------------------
    # Cleanup / shutdown
    # ------------------------------------------------------------------

    async def on_cleanup(self, room_id: str) -> None:
        """Clean up per-room state.

        Letta agents are kept by default so resume-by-id works across
        restarts; ``delete_agents_on_cleanup`` opts into deleting them
        (per_room mode).  The self-hosted MCP server and its registration are
        adapter-scoped, not room-scoped — they persist across room churn (see
        ``LettaMCPBridge.release`` for why the server is never stopped).  Only
        the state mutation holds the lock — the consolidation LLM turn must
        not block other rooms' setup.
        """
        if (room_ctx := self._rooms.get(room_id)) is not None:
            room_ctx.left = True
        # Leaving cannot settle remote work or authorize another inference.
        if await self.backend_turns.ready_to_forget(room_id):
            await self._forget_room(room_id)

    async def _forget_if_left(self, room_id: str) -> None:
        room_ctx = self._rooms.get(room_id)
        if room_ctx is not None and room_ctx.left:
            await self._forget_room(room_id)

    async def _forget_room(self, room_id: str) -> None:
        async with self._rpc_lock:
            room_ctx = self._rooms.pop(room_id, None)

        if room_ctx and self._client:
            if self.config.delete_agents_on_cleanup and self.config.mode == "per_room":
                await self._delete_agent(room_ctx.agent_id, room_id)
            elif (
                self.config.consolidate_memory_on_cleanup
                and self.config.mode == "per_room"
            ):
                # Shared agents serve other rooms — an agent-level consolidation
                # turn would run against the wrong context and leak across rooms.
                await self._consolidate_memory(room_ctx.agent_id, room_id)
        logger.debug("Room %s: Cleaned up Letta adapter state", room_id)

    async def cleanup_all(self) -> None:
        """Release the MCP tool path on agent shutdown.

        ``release`` keeps the Letta registration alive (see
        ``LettaMCPBridge.release``): the org shares MCP tool rows by name, so
        deregistering would strip tools from sibling agents.  Nothing rotates,
        so retained rooms keep their valid tool attachments — no ``stale_tools``
        marking needed here.  (A runtime re-registration triggered by a stale
        404 is what marks rooms stale; see ``_reregister_and_mark_stale``.)
        """
        await self.backend_turns.drain()
        for settling in self._settling:
            settling.cancel()
        await asyncio.gather(*self._settling, return_exceptions=True)
        await self._mcp.release(self._client)

    async def _delete_agent(self, agent_id: str, room_id: str) -> None:
        """Delete the room's Letta agent (opt-in hygiene). Best-effort."""
        ok = await bounded_teardown(
            self._client.agents.delete(agent_id),
            timeout_s=self.config.teardown_timeout_s,
            action=f"delete Letta agent {agent_id} for room {room_id}",
        )
        if ok:
            logger.info("Room %s: Deleted Letta agent %s", room_id, agent_id)

    async def _consolidate_memory(self, agent_id: str, room_id: str) -> None:
        """Send a consolidation prompt so the agent saves key context to memory.

        Best-effort: failures are logged but do not propagate.
        """
        ok = await bounded_teardown(
            self._client.agents.messages.create(
                agent_id=agent_id,
                messages=[
                    {
                        "role": "user",
                        "content": (
                            "[System]: You are leaving this room. Consolidate key "
                            "decisions, action items, and important context into "
                            "your memory now."
                        ),
                    }
                ],
            ),
            timeout_s=self.config.teardown_timeout_s,
            action=f"consolidate memory for room {room_id}",
        )
        if ok:
            logger.debug(
                "Room %s: Sent memory consolidation prompt to agent %s",
                room_id,
                agent_id,
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _usage_from_statistics(statistics: Any) -> TurnUsage:
        """Map terminal stream usage statistics onto TurnUsage."""
        return TurnUsage.from_object(
            statistics,
            input="prompt_tokens",
            output="completion_tokens",
            cache_read="cached_input_tokens",
            cache_write="cache_write_tokens",
        )

    @staticmethod
    def _format_time_ago(dt: datetime) -> str:
        """Format a datetime as a human-readable time-ago string."""
        delta = datetime.now(UTC) - assume_utc(dt)
        total_seconds = int(delta.total_seconds())
        if total_seconds < 60:
            return f"{total_seconds}s"
        minutes = total_seconds // 60
        if minutes < 60:
            return f"{minutes}m"
        hours = minutes // 60
        if hours < 24:
            return f"{hours}h" if hours > 1 else "1 hour"
        days = hours // 24
        return f"{days}d" if days > 1 else "1 day"

    @staticmethod
    def _extract_summary(parts: list[str], max_length: int = 150) -> str:
        """A bounded prefix of the turn's text, used as the rejoin topic hint.

        Deliberately not sentence-aware: delimiter heuristics misfire on
        decimals, abbreviations, and code ("pi is 3.14" -> "pi is 3."), and an
        LLM-facing hint only needs a stable prefix.  Truncates on a word
        boundary with an ellipsis.
        """
        text = " ".join(parts).strip()
        if len(text) <= max_length:
            return text
        return text[:max_length].rsplit(" ", 1)[0] + "..."
