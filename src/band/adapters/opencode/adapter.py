"""OpenCode server adapter."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Container, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, ClassVar, TypeAlias, TypeVar

import httpx
from band_sdk_core import AgentFailure
from typing_extensions import Unpack

from band.adapters.opencode.approvals.ports import ApprovalPorts
from band.adapters.opencode.approvals.room import RoomApprovals
from band.adapters.opencode.config import OpencodeAdapterConfig
from band.converters.helpers import build_replay_messages
from band.converters.opencode import (
    OPENCODE_RESUME_RECORD,
    OpencodeHistoryConverter,
    OpencodeMetadataKey,
)
from band.core.content import has_visible_content
from band.core.delivery import automatic_mentions, finish_automatic_reply
from band.core.exceptions import (
    RECOVERY_HISTORY_UNAVAILABLE,
    BandConnectionError,
    InputNotAccepted,
)
from band.core.protocols import (
    FAILURE_CODE_TIMEOUT,
    GENERIC_PROVIDER_FAILURE_MESSAGE,
    AgentToolsProtocol,
)
from band.core.retention.cleanup import await_owned_result
from band.core.simple_adapter import BatchInputAdapter
from band.core.turn import detached_turn
from band.core.turn_lifecycle import (
    BACKEND_CANCEL_TIMEOUT_SECONDS,
    BackendTurns,
    bind_turn_task,
    caller_is_cancelled,
)
from band.core.types import (
    AdapterFeatures,
    Capability,
    Emit,
    FeatureKwargs,
    PlatformMessage,
    ToolEventKey,
    TurnUsage,
    distinct_sender_ids,
)
from band.integrations.mcp import (
    BandMCPBackendSettings,
    BandMCPTransport,
    SharedBandMCPBackend,
)
from band.integrations.opencode import (
    HttpOpencodeClient,
    MessagePartDeltaEvent,
    MessagePartUpdatedEvent,
    MessageUpdatedEvent,
    OpencodeClientProtocol,
    OpencodeEvent,
    OpencodeMessageInfo,
    OpencodePart,
    OpencodeRole,
    OpencodeSessionState,
    OpencodeToolState,
    OpencodeToolStatus,
    PermissionAskedEvent,
    QuestionAskedEvent,
    SessionErrorEvent,
    SessionIdleEvent,
    SessionStatusEvent,
    describe_error,
    parse_opencode_event,
)
from band.integrations.opencode.client import SessionReader
from band.integrations.opencode.events import (
    OpencodePermissionRequest,
    OpencodeQuestionRequest,
)
from band.integrations.opencode.identity import MessageIds
from band.runtime.activity.toolactivity import end_activity, start_native_tool_activity
from band.runtime.custom_tools import CustomToolDef, get_custom_tool_name
from band.runtime.formatters import (
    SENDER_METADATA_INSTRUCTION,
    format_current_inputs,
)
from band.runtime.prompts import SYSTEM_UPDATE_PREFIX, render_system_prompt
from band.runtime.sessionresume import (
    OwedUpdates,
    SessionSeed,
    fetch_transcript,
    seeding_roster,
)
from band.runtime.tools import CHAT_ID_FIELD_NAME, selected_tool_definitions

logger = logging.getLogger(__name__)

_PROVIDER = "opencode"

_OPENCODE_SYSTEM_NOTE = """\
Responses are relayed back into the Band room by the adapter.
Use the band_ prefixed tools (e.g. band_send_message) for Band platform actions when available.
When you need approval or clarification, ask clearly and wait for the user's next room message.
"""

_MCP_SERVER_ID_LENGTH = 8
# Leaves the rest of a stop's budget to the abort itself.
_START_WAIT_SECONDS = BACKEND_CANCEL_TIMEOUT_SECONDS / 2
# How long a start that may have been missed can still show itself.
_MISSED_START_SECONDS = BACKEND_CANCEL_TIMEOUT_SECONDS
_RESPONSE_LOST_STATUSES = (HTTPStatus.BAD_GATEWAY, HTTPStatus.GATEWAY_TIMEOUT)
# OpenCode's own registration-result vocabulary; shared with the test double
# (tests/adapters/opencode/helpers.py) so both sides name the same status.
MCP_REGISTRATION_CONNECTED_STATUS = "connected"
MAX_DEFERRED_PARTS = 256
MAX_FINISHED_PROMPTS = 256


class DeferredParts:
    """Tool parts whose message no prompt has claimed yet, newest state only."""

    def __init__(self) -> None:
        self._parts: OrderedDict[str, OpencodePart] = OrderedDict()

    def add(self, part: OpencodePart) -> None:
        """Keep ``part`` within the bound, never replacing a terminal state."""
        if not part.id or not part.message_id:
            return
        previous = self._parts.get(part.id)
        if (
            previous is None
            or previous.state is None
            or not OpencodeToolStatus.is_terminal(previous.state.status)
        ):
            self._parts[part.id] = part
        if len(self._parts) > MAX_DEFERRED_PARTS:
            self._parts.popitem(last=False)

    def claim(self, message_ids: Container[str]) -> list[OpencodePart]:
        """Take the parts belonging to ``message_ids``, in arrival order."""
        claimed = {
            part_id: part
            for part_id, part in self._parts.items()
            if part.message_id is not None and part.message_id in message_ids
        }
        for part_id in claimed:
            del self._parts[part_id]
        return list(claimed.values())


def _proves_refusal(error: Exception) -> bool:
    """Whether OpenCode cannot have taken the prompt. After a lost response, also
    one a gateway reports, it may still run it."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code not in _RESPONSE_LOST_STATUSES
    return isinstance(
        error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
    )


@dataclass
class TurnState:
    """All mutable state belonging to one submitted OpenCode turn."""

    session_id: str
    client: OpencodeClientProtocol
    tools: AgentToolsProtocol
    turn_future: asyncio.Future[None]
    turn_release_future: asyncio.Future[None]
    # Bound after construction in `_begin_turn` so ApprovalPorts can close
    # over this instance (`lambda: turn`) without a late-binding cell.
    approvals: RoomApprovals = field(init=False)
    pending_mentions: list[dict[str, str]] = field(default_factory=list)
    text_parts: OrderedDict[str, str] = field(default_factory=OrderedDict)
    assistant_message_ids: set[str] = field(default_factory=set)
    assistant_part_types: dict[str, str] = field(default_factory=dict)
    reported_tool_calls: set[str] = field(default_factory=set)
    reported_tool_results: set[str] = field(default_factory=set)
    last_error_message: str | None = None
    # Per-assistant-message usage for the current turn (last-write-wins per id,
    # since message.updated streams repeatedly). Summed across messages at turn
    # end — a tool loop produces several assistant messages.
    usage_by_message: dict[str, TurnUsage] = field(default_factory=dict)
    # The task that waits out this turn and posts its result.
    watcher: asyncio.Task[None] | None = None
    # Set once that watcher holds the room's backend turn: before it, nothing
    # serves the turn's tool calls and a stop cannot find it.
    registered: asyncio.Event = field(default_factory=asyncio.Event)
    recovery: asyncio.Task[None] | None = None
    retry_recovery: bool = False
    # Set while that watcher reports a timeout or an error, so the stop it requested
    # aborts the session without cancelling the task that still posts the report.
    reports_failure: bool = False
    prompt_id: str = ""
    # The turn's prompt and the user messages OpenCode added while it ran, as
    # a compaction does to continue it.
    prompt_ids: set[str] = field(default_factory=set)
    # Assistant messages answering any of ``prompt_ids``: their tool parts are
    # this turn's to report.
    answers: set[str] = field(default_factory=set)
    unclaimed_reports: DeferredParts = field(default_factory=DeferredParts)
    # Set as the prompt is sent: before it, no event can be about this turn.
    submitted: bool = False
    # Set by OpenCode's first message for the prompt. One prompt can go idle
    # twice, so until then an idle belongs to the session's previous prompt.
    taken: bool = False
    # Set when the event stream reconnected during the turn. Missed events are
    # not replayed, so evidence this turn waits for may never come.
    missed_events: bool = False
    # Set once a stop need not hold its abort: the prompt runs, or nothing more
    # will show whether it does. OpenCode accepts a prompt before it has a run to
    # cancel; an abort until then only publishes an idle.
    reachable: asyncio.Event = field(default_factory=asyncio.Event)
    # An abort succeeded while ``reachable``, so its idle confirms the stop.
    abort_sent: bool = False
    # Those answering ``prompt_id`` itself, which show as foreground activity.
    attributed_messages: set[str] = field(default_factory=set)
    unclaimed_activity: DeferredParts = field(default_factory=DeferredParts)
    native_calls: dict[str, object | None] = field(default_factory=dict)

    @property
    def running(self) -> bool:
        """The turn owns the room until its watcher has delivered the result."""
        return self.watcher is None or not self.watcher.done()

    def ended_by(self, event: SessionIdleEvent | SessionErrorEvent) -> bool:
        """Whether ``event`` can report the end of this turn's own prompt."""
        if isinstance(event, SessionErrorEvent):
            return self.submitted and event.ends_prompt
        return self.submitted and (self.taken or self.missed_events)

    def observe_progress(self, event: MessageUpdatedEvent | SessionStatusEvent) -> None:
        """Note when OpenCode stores this turn's prompt, and when it runs it."""
        if isinstance(event, SessionStatusEvent):
            if self.taken and event.busy:
                self.reachable.set()
            return
        info = event.properties.info
        if info is None:
            return
        if info.role == OpencodeRole.USER and info.id == self.prompt_id:
            self.taken = True
        elif info.role == OpencodeRole.ASSISTANT and info.parent_id in self.prompt_ids:
            self.taken = True
            self.reachable.set()

    @property
    def failed(self) -> bool:
        return self.last_error_message is not None

    def completed_by(self, event: SessionIdleEvent | SessionErrorEvent) -> bool:
        """Whether ``event`` ends the prompt for good: one that failed is over only
        once its session has been stopped."""
        return (
            isinstance(event, SessionIdleEvent)
            and not self.failed
            and self.ended_by(event)
        )

    def record_error(self, message: str) -> None:
        """Keep the error that ended the turn: stopping its session reports another."""
        if not self.failed or not self.turn_future.done():
            self.last_error_message = message

    def owns_answer(self, info: OpencodeMessageInfo) -> bool:
        """Whether assistant message ``info`` answers this turn's prompt or
        its continuation, whose own message a reconnect can lose."""
        return info.parent_id is not None and (
            info.parent_id in self.prompt_ids or self.missed_events
        )

    async def cancel_recovery(self) -> None:
        if self.recovery is not None:
            self.recovery.cancel()
            await asyncio.gather(self.recovery, return_exceptions=True)
            self.recovery = None

    def mark_tool_call(self, call_id: str) -> bool:
        """Return whether this is the first report for a tool call."""
        if call_id in self.reported_tool_calls:
            return False
        self.reported_tool_calls.add(call_id)
        return True

    def mark_tool_result(self, call_id: str) -> bool:
        """Return whether this is the first report for a tool result."""
        if call_id in self.reported_tool_results:
            return False
        self.reported_tool_results.add(call_id)
        return True


# Resolves to the TurnState an ApprovalPorts bundle acts on -- either pinned
# to one specific turn (a per-turn RoomApprovals, see _begin_turn) or tracking
# whichever turn is currently live on the room (the bootstrap RoomApprovals
# built before any turn exists, see _get_or_create_room_state).
TurnOwner: TypeAlias = Callable[[], TurnState | None]
_OwnerT = TypeVar("_OwnerT")


@dataclass
class RoomState:
    room_id: str
    session_id: str | None = None
    turn: TurnState | None = None
    # Bound in _get_or_create_room_state at construction, and rebound by
    # _begin_turn on every subsequent turn.
    approvals: RoomApprovals = field(init=False)
    seed: SessionSeed = field(default_factory=SessionSeed)
    updates: OwedUpdates = field(default_factory=OwedUpdates)
    # The session the room's latest resume record names, so it is posted once.
    recorded: str | None = None
    # Request ids ever asked in this room, kept at room (not turn) scope so a
    # reply naming one still gets "no longer pending" feedback even after
    # _begin_turn has replaced the RoomApprovals that originally asked it.
    known_permission_ids: set[str] = field(default_factory=set)
    known_question_ids: set[str] = field(default_factory=set)
    # User messages no later turn owns: the latest ``prompt_ids`` of finished
    # turns, and those OpenCode added while no turn ran.
    finished_prompts: deque[str] = field(
        default_factory=lambda: deque(maxlen=MAX_FINISHED_PROMPTS)
    )

    def begin_turn(
        self,
        *,
        session_id: str,
        client: OpencodeClientProtocol,
        tools: AgentToolsProtocol,
        sender_ids: Sequence[str],
    ) -> TurnState:
        """Reset reply state and create the futures for one new turn."""
        loop = asyncio.get_running_loop()
        self.turn = TurnState(
            session_id=session_id,
            client=client,
            tools=tools,
            turn_future=loop.create_future(),
            turn_release_future=loop.create_future(),
            pending_mentions=[{"id": sender_id} for sender_id in sender_ids],
        )
        return self.turn

    def record_message(
        self, info: OpencodeMessageInfo | None, *, emit_usage: bool
    ) -> None:
        """Record the message metadata relevant to the current turn."""
        if info is None:
            return
        if info.role == OpencodeRole.USER and info.id:
            self._record_user_message(info.id)
        turn = self.turn
        if (
            turn is None
            or info.role != OpencodeRole.ASSISTANT
            or info.parent_id in self.finished_prompts
        ):
            return
        if info.id and turn.owns_answer(info):
            turn.answers.add(info.id)
        if info.id:
            if not info.compacts:
                turn.assistant_message_ids.add(info.id)
            if emit_usage and info.tokens is not None:
                usage = info.tokens.to_turn_usage()
                if not usage.is_empty:
                    turn.usage_by_message[info.id] = usage
        if info.error is not None and not info.error.is_empty:
            turn.record_error(info.error.describe())

    def _record_user_message(self, message_id: str) -> None:
        """Give a user message to the running turn, or to no later one."""
        if message_id in self.finished_prompts:
            return
        if (turn := self.turn) is None:
            self.finished_prompts.append(message_id)
        elif message_id not in turn.prompt_ids:
            turn.prompt_ids.add(message_id)
            if not turn.turn_future.done():
                # OpenCode carried on past the error it compacted for.
                turn.last_error_message = None

    def track_assistant_part(self, part: OpencodePart) -> None:
        """Remember text and reasoning parts belonging to the assistant reply."""
        turn = self.turn
        if not turn or not part.id or part.message_id not in turn.assistant_message_ids:
            return
        turn.assistant_part_types[part.id] = part.type
        if part.type == "text":
            turn.text_parts[part.id] = part.text or ""

    def append_text_delta(self, event: MessagePartDeltaEvent) -> None:
        """Append a text delta only after its assistant text part is known."""
        props = event.properties
        turn = self.turn
        if turn is None or (
            props.field != "text"
            or not props.part_id
            or props.message_id not in turn.assistant_message_ids
            or turn.assistant_part_types.get(props.part_id) != "text"
        ):
            return
        turn.text_parts[props.part_id] = (
            turn.text_parts.get(props.part_id, "") + props.delta
        )


@dataclass(frozen=True)
class McpRegistration:
    """Where OpenCode was told to find our Band MCP server: on which client,
    at which URL, with which headers. A replaced server serves a new URL, so
    it no longer matches."""

    client: OpencodeClientProtocol
    url: str
    # Kept out of repr: it carries the Band MCP server's bearer token.
    headers: dict[str, str] = field(repr=False)


class OpencodeAdapter(BatchInputAdapter[OpencodeSessionState]):
    """Band adapter for the OpenCode HTTP server.

    Maps each Band room to an OpenCode session. Messages from the room
    are forwarded as prompts; SSE events from OpenCode are relayed back as
    room messages, tool-call/result reports, and error events. Band platform
    tools and `additional_tools` are served together by one in-process MCP
    server, registered with OpenCode over SSE.

    Approval lifecycle (``approval_mode``):
      * ``manual`` -- permission prompts are forwarded to the room; the user
        replies with ``approve``, ``always``, or ``reject`` before a
        configurable timeout (``approval_wait_timeout_s``).
      * ``auto_accept`` -- every permission is approved with ``once``.
      * ``auto_decline`` -- every permission is rejected immediately.

    Exception, in every mode: a permission ask naming one of the adapter's
    OWN registered tools (band platform tools + ``additional_tools``) is
    auto-approved with ``always`` -- platform plumbing must never stall on a
    human approval, matching the codex adapter, which executes band tools
    with no approval gate. Non-tool asks such as OpenCode's ``doom_loop``
    heuristic still follow ``approval_mode``; headless deployments (no human
    in the room) should run ``auto_accept``.

    Question lifecycle (``question_mode``):
      * ``manual`` -- questions are forwarded to the room; the user replies
        with answers or ``reject`` before ``question_wait_timeout_s``.
      * ``auto_reject`` -- questions are rejected immediately.

    Session resume follows ``band.runtime.sessionresume``: once its seeding
    prompt completes, the room's OpenCode session is recorded in a task event,
    once per session, whatever the ``emit`` setting. A session counts as
    seeded only once its first prompt completes; one whose first prompt fails,
    times out, is stopped or cancelled, or goes without the room transcript is
    forgotten, not deleted, so the room's next turn seeds a new one.
    """

    # Emit.TASK_EVENTS is accepted for compatibility and has no effect.
    SUPPORTED_EMIT: ClassVar[frozenset[Emit]] = frozenset(
        {Emit.TOOL_CALLS, Emit.TASK_EVENTS, Emit.USAGE}
    )
    SUPPORTED_CAPABILITIES: ClassVar[frozenset[Capability]] = frozenset(
        {Capability.MEMORY, Capability.CONTACTS, Capability.TASKS, Capability.FILES}
    )

    def __init__(
        self,
        config: OpencodeAdapterConfig | None = None,
        *,
        additional_tools: list[CustomToolDef] | None = None,
        history_converter: OpencodeHistoryConverter | None = None,
        client_factory: Callable[[OpencodeAdapterConfig], OpencodeClientProtocol]
        | None = None,
        **features: Unpack[FeatureKwargs],
    ) -> None:
        self._config = config or OpencodeAdapterConfig()

        super().__init__(
            history_converter=history_converter or OpencodeHistoryConverter(),
            **features,
        )
        self.config = self._config
        # Set in ``on_started`` from the agent identity. OpenCode keys MCP
        # registrations globally by name, so this must stay stable across an
        # agent restart (to refresh the same registration) yet differ for
        # concurrent agents sharing one serve.
        self._mcp_server_name = self._config.mcp_server_name
        self._custom_tools: list[CustomToolDef] = list(additional_tools or [])
        # Startup reachability check only makes sense against a real server;
        # an injected factory fakes that boundary (tests, custom transports).
        self._preflight_enabled = client_factory is None
        self._client_factory = client_factory or self._default_client_factory
        self._client: OpencodeClientProtocol | None = None
        self._event_task: asyncio.Task[None] | None = None
        self._message_ids = MessageIds()
        self._mcp = SharedBandMCPBackend(self._mcp_settings)
        self._rooms: dict[str, RoomState] = {}
        self._backend_turns = BackendTurns[TurnState](
            self._stop_turn, provider=_PROVIDER, requires_confirmation=True
        )
        self._room_by_session: dict[str, str] = {}
        self._outwaiting: dict[asyncio.Task[None], OpencodeClientProtocol] = {}
        self._state_lock = asyncio.Lock()
        self._mcp_lifecycle_lock = asyncio.Lock()
        self._registration: McpRegistration | None = None
        self._system_prompt: str = ""
        # Platform + custom tool names for MCP registration and auto-approve.
        # Refreshed again from apply_effective_features after capability
        # negotiation; deriving them eagerly still keeps the "is this our own
        # band tool?" check independent of MCP-registration timing so a second
        # room's first turn can't race an empty set.
        self._refresh_tool_definitions()

    def _refresh_tool_definitions(self) -> None:
        self._tool_definitions = selected_tool_definitions(self.features)
        self._own_tool_names = frozenset(
            {definition.name for definition in self._tool_definitions}
            | {get_custom_tool_name(model) for model, _fn in self._custom_tools}
        )

    def apply_effective_features(self, features: AdapterFeatures) -> None:
        """Refresh tool defs after negotiation (before the first MCP ensure)."""
        super().apply_effective_features(features)
        self._refresh_tool_definitions()

    async def on_started(self, agent_name: str, agent_description: str) -> None:
        await super().on_started(agent_name, agent_description)

        self._mcp_server_name = self._agent_mcp_server_name(agent_name)

        self._system_prompt = render_system_prompt(
            agent_name=agent_name,
            agent_description=agent_description,
            custom_section=self.config.custom_section,
            include_base_instructions=self.config.include_base_instructions,
            features=self.features,
        ).strip()
        self._system_prompt = (
            f"{self._system_prompt}\n\n{_OPENCODE_SYSTEM_NOTE}".strip()
        )

        await self._preflight_server()
        self._log_startup_config(agent_name)

    async def _preflight_server(self) -> None:
        """Fail fast at startup when no OpenCode server answers at base_url.

        The working client stays lazy (built on the first turn), so the probe
        uses a transient one. Without this, an unreachable server surfaces as
        a per-turn error event in every room instead of one clear startup
        failure naming the fix.
        """
        if not self._preflight_enabled:
            return
        probe = self._client_factory(self.config)
        try:
            await probe.health()
        except httpx.HTTPError as exc:
            raise BandConnectionError(
                f"OpenCode server not reachable at {self.config.base_url}: {exc}. "
                "Start one with `opencode serve --hostname 127.0.0.1 --port 4096` "
                "or point OpencodeAdapterConfig.base_url at a running server."
            ) from exc
        finally:
            await probe.close()

    def _agent_mcp_server_name(self, agent_identity: str) -> str:
        """Return a stable, serve-global MCP name for one Band identity."""
        digest = hashlib.sha256(agent_identity.encode()).hexdigest()[
            :_MCP_SERVER_ID_LENGTH
        ]
        return f"{self.config.mcp_server_name}_{digest}"

    def _mcp_tool_visibility(self) -> dict[str, bool]:
        """Expose this agent's MCP tools while hiding sibling registrations."""
        namespace = f"{self.config.mcp_server_name}_*"
        current_registration = f"{self._mcp_server_name}_*"
        # OpenCode applies the last matching rule, so the narrow allow follows
        # the namespace-wide deny.
        return {namespace: False, current_registration: True}

    def _build_turn_system(self, room_id: str) -> str:
        """Per-turn system prompt: the static base plus this room's context.

        The band MCP tools' schemas require a ``chat_id`` argument (the shared
        backend dispatches tool calls by room), so the model must be told the
        current room id every turn or the platform tools are uncallable —
        the same per-turn room context the ACP client adapter injects.
        """
        room_context = (
            "## Room Context\n"
            f"Current {CHAT_ID_FIELD_NAME}: {room_id}\n"
            "\n"
            "Use each MCP tool's schema for its argument names. When a tool "
            f"needs the current room, use the Current {CHAT_ID_FIELD_NAME} "
            "value above.\n"
            f"{SENDER_METADATA_INSTRUCTION}\n"
        )
        return f"{self._system_prompt}\n\n{room_context}".strip()

    def _log_startup_config(self, agent_name: str) -> None:
        logger.info(
            "OpenCode adapter started: agent=%s, base_url=%s, "
            "provider=%s, model=%s, approval_mode=%s, "
            "question_mode=%s, execution_reporting=%s, custom_tools=%d",
            agent_name,
            self.config.base_url,
            self.config.provider_id or "default",
            self.config.model_id or "default",
            self.config.approval_mode,
            self.config.question_mode,
            Emit.TOOL_CALLS in self.features.emit,
            len(self._custom_tools),
        )

    def is_control_message(self, msg: PlatformMessage) -> bool:
        # A room that was never seen has no ask to answer; looking it up must
        # not create its state the way handling a control does.
        room_state = self._rooms.get(msg.room_id)
        return room_state is not None and room_state.approvals.recognizes_reply(
            msg.content
        )

    async def try_handle_control(
        self, msg: PlatformMessage, tools: AgentToolsProtocol
    ) -> bool:
        room_state = await self._get_or_create_room_state(msg.room_id)
        if not await room_state.approvals.try_handle_reply(
            msg.content, msg.sender_id, tools
        ):
            return False
        tools.turn.settle()
        return True

    @property
    def backend_turns(self) -> BackendTurns[TurnState]:
        return self._backend_turns

    async def on_turn(
        self,
        messages: Sequence[PlatformMessage],
        tools: AgentToolsProtocol,
        history: OpencodeSessionState,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> None:
        """Handle one turn over its original messages, in one OpenCode prompt."""
        room_state = await self._get_or_create_room_state(room_id)
        async with room_state.updates.owing(contacts_msg):
            # The room's previous turn may still be aborting its session; nothing
            # of this turn is bound, and no prompt is sent, until that settles.
            await self.backend_turns.require_admission(room_id, tools)

            if self._client is None:
                agent_id = getattr(tools, "agent_id", None)
                self._mcp_server_name = self._agent_mcp_server_name(
                    agent_id or self.agent_name
                )

            if room_state.turn and room_state.turn.running:
                raise InputNotAccepted(
                    "The room already has an active OpenCode turn",
                    ready=room_state.turn.watcher,
                )

            await self._prompt_room(
                room_state,
                messages,
                tools,
                history,
                participants_msg,
                is_session_bootstrap=is_session_bootstrap,
            )

    async def _prompt_room(
        self,
        room_state: RoomState,
        messages: Sequence[PlatformMessage],
        tools: AgentToolsProtocol,
        history: OpencodeSessionState,
        participants_msg: str | None,
        *,
        is_session_bootstrap: bool,
    ) -> None:
        """Prompt the room's session and wait until its turn ends or is released."""
        room_id = room_state.room_id
        await self._ensure_client_started()
        client = self._client
        if client is None:
            raise RuntimeError("OpenCode client is not initialized")

        turn: TurnState | None = None
        try:
            session_id = await self._ensure_session(room_state, history)
            replay = await self._seed_replay(
                room_state,
                tools,
                history,
                messages=messages,
                is_session_bootstrap=is_session_bootstrap,
            )
            participants_msg = seeding_roster(
                room_state.seed,
                tools,
                participants_msg,
                is_session_bootstrap=is_session_bootstrap,
            )

            turn = self._begin_turn(
                room_state,
                session_id=session_id,
                client=client,
                tools=tools,
                sender_ids=distinct_sender_ids(messages),
            )
            # The watcher owns the turn's backend work, so it is registered
            # before the prompt can start any.
            turn_task = asyncio.create_task(
                self._watch_turn_completion(room_state, room_id, turn)
            )
            turn.watcher = turn_task
            bind_turn_task(tools, turn_task)
            await self._registered(room_id, turn, turn_task)
            try:
                # Turn-phase diagnostics (classify a stuck turn from CI logs):
                # if 'returned' never follows 'start', prompt_async is blocking
                # (submission/scheduling) and the watcher, already running, ends
                # the turn at its timeout -- see the note below.
                logger.info(
                    "OpenCode turn: prompt_async start room=%s session=%s",
                    room_id,
                    session_id,
                )
                submission = client.prompt_async(
                    session_id,
                    message_id=turn.prompt_id,
                    parts=self._build_prompt_parts(
                        messages,
                        participants_msg,
                        room_state.updates.carry(),
                        replay_messages=replay,
                    ),
                    system=self._build_turn_system(room_id),
                    model=self._build_model_payload(),
                    agent=self.config.agent,
                    variant=self.config.variant,
                    tools=self._mcp_tool_visibility(),
                )
                turn.submitted = True
                # A dropped request would leave unknown whether OpenCode took
                # the prompt, so it finishes even when its turn is stopped.
                await await_owned_result(
                    self._submit(room_id, turn, submission),
                    timeout=None,
                    label=f"OpenCode prompt for room {room_id}",
                )
                logger.info(
                    "OpenCode turn: prompt_async returned room=%s session=%s",
                    room_id,
                    session_id,
                )
            except Exception:
                self._clear_turn_state(room_state, expected_turn=turn)
                raise

            await turn.turn_release_future
            if turn.turn_future.done():
                await turn_task
        # NOTE: the turn timeout is owned solely by _watch_turn_completion (via
        # _await_turn), which aborts the session and emits the error event.
        # Nothing awaited here re-raises asyncio.TimeoutError, so the input handler has no
        # timeout handler of its own.
        except asyncio.CancelledError:
            # The runtime interrupts a turn by cancelling this coroutine, but the
            # watcher runs detached; left alone it would post the very reply the
            # user stopped. Cancelling it stops the session through backend_turns.
            if turn is not None and turn.watcher is not None:
                turn.watcher.cancel()
            raise
        except InputNotAccepted:
            raise
        except httpx.HTTPStatusError as exc:
            logger.exception("OpenCode request failed for room %s", room_id)
            await tools.send_failure(
                AgentFailure(
                    _PROVIDER,
                    self._format_http_error(exc),
                    str(exc.response.status_code),
                )
            )
            raise
        except Exception:
            logger.exception("Unexpected OpenCode adapter failure in room %s", room_id)
            await tools.send_failure(
                AgentFailure(_PROVIDER, GENERIC_PROVIDER_FAILURE_MESSAGE)
            )
            raise

    async def on_cleanup(self, room_id: str) -> None:
        room_state: RoomState | None = None
        should_shutdown = False

        self.backend_turns.cancel(room_id)
        async with self._state_lock:
            room_state = self._rooms.pop(room_id, None)
            if (
                room_state
                and room_state.session_id
                and self.backend_turns.unconfirmed_handle(room_id) is None
            ):
                self._room_by_session.pop(room_state.session_id, None)
            should_shutdown = not self._rooms

        try:
            if room_state:
                try:
                    await self.backend_turns.stop(room_id)
                    await room_state.approvals.abandon()
                finally:
                    self._clear_turn_state(room_state)
        finally:
            if should_shutdown:
                await self._shutdown_client()

    async def cleanup_all(self) -> None:
        """Release local resources without treating teardown as remote confirmation."""
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self._shutdown_client, final=True)
            for room in tuple(self._rooms):
                cleanup.push_async_callback(self.on_cleanup, room)

    def _default_client_factory(
        self, config: OpencodeAdapterConfig
    ) -> OpencodeClientProtocol:
        return HttpOpencodeClient(
            base_url=config.base_url,
            directory=config.directory,
            workspace=config.workspace,
            timeout_s=config.turn_timeout_s,
        )

    def _get_room_tools(self, room_id: str) -> AgentToolsProtocol | None:
        """The running turn's tools, for the shared MCP backend.

        A call names only its room, so once the turn's prompt ends or its stop
        is asked for, calls are refused until the next turn's prompt.
        """
        turn = self.backend_turns.active_handle(room_id)
        return None if turn is None else turn.tools

    def _canonical_tool_name(self, name: str) -> str:
        """Strip OpenCode's ``{server}_`` MCP prefix off one of our own tools.

        OpenCode registers a remote MCP server's tools under
        ``{server}_{tool}`` (verified live: the band server's
        ``band_store_memory`` surfaces as ``band_band_store_memory``). Room
        ``tool_call``/``tool_result`` events must carry the canonical band
        tool name like every other adapter's, so consumers match on one
        vocabulary. Names that aren't ours pass through untouched.
        """
        stripped = name.removeprefix(f"{self._mcp_server_name}_")
        return stripped if stripped in self._own_tool_names else name

    def _is_own_band_tool(self, permission: str) -> bool:
        """Whether a permission ask names a tool this adapter registered.

        The ask's ``permission`` field is the flat registered tool name, which
        for an MCP tool carries OpenCode's ``{server}_{tool}`` prefix (see
        ``_canonical_tool_name``); a bare name is accepted too. Non-matches
        are logged at debug so any OpenCode naming drift shows up in live
        logs instead of silently regressing.
        """
        if (
            permission in self._own_tool_names
            or self._canonical_tool_name(permission) in self._own_tool_names
        ):
            return True
        logger.debug(
            "OpenCode permission %r does not name a registered band tool",
            permission,
        )
        return False

    async def _get_or_create_room_state(self, room_id: str) -> RoomState:
        async with self._state_lock:
            state = self._rooms.get(room_id)
            if state is None:
                state = RoomState(room_id=room_id)
                state.approvals = self._new_approvals(state, lambda: state.turn)
                self._rooms[room_id] = state
            return state

    def _new_approvals(self, state: RoomState, owner: TurnOwner) -> RoomApprovals:
        return RoomApprovals(
            self.config,
            ApprovalPorts(
                room_id=state.room_id,
                client=lambda: self._if_owner(owner, lambda t: t.client, None),
                tools=lambda: self._if_owner(owner, lambda t: t.tools, None),
                turn_mentions=lambda: self._if_owner(
                    owner, lambda t: t.pending_mentions, []
                ),
                release_turn_wait=lambda: self._release_turn_wait_for_owner(owner),
                fail_turn=lambda message: self._fail_turn_for_owner(
                    state.room_id, owner, message
                ),
                abort_session=lambda: self._abort_owner_turn(
                    owner, "approval abandoned"
                ),
                is_own_band_tool=self._is_own_band_tool,
            ),
            known_permission_ids=state.known_permission_ids,
            known_question_ids=state.known_question_ids,
        )

    @staticmethod
    def _if_owner(
        owner: TurnOwner,
        pick: Callable[[TurnState], _OwnerT],
        default: _OwnerT,
    ) -> _OwnerT:
        turn = owner()
        return pick(turn) if turn else default

    async def _ensure_client_started(self) -> None:
        async with self._state_lock:
            if self._client is None:
                self._client = self._client_factory(self.config)
            if self._event_task is None or self._event_task.done():
                self._event_task = asyncio.create_task(self._run_event_loop())
            client = self._client
        await self._register_mcp_backend(client)

    def _mcp_settings(self) -> BandMCPBackendSettings:
        return BandMCPBackendSettings(
            tool_definitions=self._tool_definitions,
            get_tools=self._get_room_tools,
            additional_tools=self._custom_tools,
        )

    async def _register_mcp_backend(self, client: OpencodeClientProtocol) -> None:
        """Start the shared MCP backend and register it with OpenCode."""
        async with self._mcp_lifecycle_lock:
            backend = await self._mcp.ensure()
            registration = McpRegistration(
                client=client,
                url=backend.endpoint(BandMCPTransport.SSE),
                headers=backend.headers,
            )
            if self._registration == registration:
                return
            try:
                result = await client.register_mcp_server(
                    name=self._mcp_server_name,
                    url=registration.url,
                    headers=registration.headers,
                )
            except Exception:
                logger.exception(
                    "Failed to register MCP server %s with OpenCode",
                    self._mcp_server_name,
                )
                return
            status = result.get(self._mcp_server_name, {}).get("status")
            if status != MCP_REGISTRATION_CONNECTED_STATUS:
                logger.warning(
                    "MCP server %s was not connected (status=%s)",
                    self._mcp_server_name,
                    status,
                )
                return
            async with self._state_lock:
                if self._client is client:
                    self._registration = registration
            logger.info(
                "MCP server %s registered with OpenCode (status=%s)",
                self._mcp_server_name,
                status,
            )

    async def _shutdown_client(self, *, final: bool = False) -> None:
        if final:
            # A held stop needs the event stream, which ends with the client.
            await self.backend_turns.drain()
        # _register_mcp_backend registers under this same lock, so an
        # in-flight registration can't land after the disconnect below and
        # leave OpenCode pointing at the server this shutdown stops.
        async with self._mcp_lifecycle_lock:
            async with self._state_lock:
                # ``on_cleanup`` decides to shut down after removing the last
                # room, then releases the lock before stopping network
                # resources. A new room may arrive in that gap; keep the
                # shared client registered for it and let that room's
                # eventual cleanup own shutdown instead.
                if self._rooms and not final:
                    return
                client = self._client
                mcp_backend = await self._mcp.detach(final=False)
                awaiting_terminal = not final and any(
                    self.backend_turns.unconfirmed_handle(room) is not None
                    for room in self._room_by_session.values()
                )
                # A departed room owns no tools, but still needs independent
                # stop evidence before it may safely rejoin.
                event_task = None if awaiting_terminal else self._event_task
                if not awaiting_terminal:
                    self._event_task = None
                    self._client = None

            registration = self._registration
            if registration is not None and registration.client is client:
                self._registration = None
                try:
                    await registration.client.disconnect_mcp_server(
                        self._mcp_server_name
                    )
                except Exception:  # noqa: BLE001 -- best-effort cleanup; OpenCode may already be stopped, and nothing downstream awaits this disconnect
                    logger.debug(
                        "Failed to disconnect MCP server %s (OpenCode may already be stopped)",
                        self._mcp_server_name,
                    )

        # The event task itself gets here, and a stop still awaited may need it.
        if not awaiting_terminal:
            await self.backend_turns.drain()
        # What follows acts only on objects already detached from ``self``, so
        # no successor can be affected — and the lock must not be held across a
        # stop that waits out OpenCode's open SSE read.
        if mcp_backend is not None:
            await mcp_backend.stop()

        if event_task is not None and event_task is not asyncio.current_task():
            event_task.cancel()
            try:
                await event_task
            except asyncio.CancelledError:
                pass

        if client is not None and not awaiting_terminal:
            for task, owner in tuple(self._outwaiting.items()):
                if owner is client:
                    task.cancel()
            try:
                await client.close()
            except Exception:
                logger.exception("Failed to close OpenCode client")

    async def _run_event_loop(self) -> None:
        retry_delay = 1.0
        max_retry_delay = 30.0

        while self._client is not None:
            try:
                client = self._client
                if client is None:
                    return
                async for raw_event in client.iter_events():
                    retry_delay = 1.0  # reset on successful event
                    match raw_event.get("type"):
                        case "server.connected":
                            await self._recover_turns(client, retry=False)
                        case "server.heartbeat":
                            await self._recover_turns(client, retry=True)
                        case _:
                            await self._handle_live_event(
                                parse_opencode_event(raw_event)
                            )
                    if self._client is not client:
                        return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "OpenCode event stream failed; retrying in %.1fs", retry_delay
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, max_retry_delay)
            else:
                await asyncio.sleep(0.25)

    async def _recover_turns(
        self, client: OpencodeClientProtocol, *, retry: bool
    ) -> None:
        # OpenCode subscribes before server.connected, but does not replay
        # events missed while disconnected. Keep reading live events during REST.
        if not retry:
            self._outwait_missed_events(client)
        for room in tuple(self._rooms.values()):
            turn = room.turn
            if turn is None or turn.client is not client or turn.turn_future.done():
                continue
            turn.missed_events = turn.missed_events or not retry
            if not isinstance(client, SessionReader):
                continue
            if retry and not turn.retry_recovery:
                continue
            await turn.cancel_recovery()
            turn.retry_recovery = False
            if room.turn is turn and not turn.turn_future.done():
                turn.recovery = asyncio.create_task(
                    self._recover_reply(room, turn, client)
                )

    def _outwait_missed_events(self, client: OpencodeClientProtocol) -> None:
        """Keep a start or end missed while disconnected from holding a room."""
        for session_id in tuple(self._room_by_session):
            found = self._session_turn(session_id)
            if found is None:
                continue
            room_id, turn = found
            if turn.submitted and turn.client is client:
                self._outwait(room_id, turn, end_missed=turn.reachable.is_set())

    def _outwait(
        self, room_id: str, turn: TurnState, *, end_missed: bool = False
    ) -> None:
        task = asyncio.create_task(
            self._abort_once_outwaited(room_id, turn, end_missed=end_missed)
        )
        self._outwaiting[task] = turn.client
        task.add_done_callback(self._outwaiting.pop)

    async def _abort_once_outwaited(
        self, room_id: str, turn: TurnState, *, end_missed: bool
    ) -> None:
        """Let a stop abort ``turn`` once no event can be expected to do so."""
        # A start still to come shows itself; an abort now could precede it.
        try:
            async with asyncio.timeout(_MISSED_START_SECONDS):
                await turn.reachable.wait()
        except TimeoutError:
            if self.backend_turns.unconfirmed_handle(room_id) is turn:
                logger.info(
                    "OpenCode never showed the stopped prompt running in session %s",
                    turn.session_id,
                )
        turn.reachable.set()
        # An attempt still in flight would swallow the resend.
        await self.backend_turns.settled(room_id)
        if end_missed:
            turn.abort_sent = False
        self._make_reachable(room_id, turn)

    async def _recover_reply(
        self, room: RoomState, turn: TurnState, client: SessionReader
    ) -> None:
        try:
            replies = await client.idle_replies(turn.session_id, turn.prompt_id)
        except Exception as exc:  # noqa: BLE001 -- injected readers may raise transport-specific errors
            # A transient REST failure must not require another SSE disconnect.
            turn.retry_recovery = True
            logger.warning(
                "Could not recover OpenCode completion (%s)",
                type(exc).__name__,
            )
            return
        if room.turn is not turn or turn.turn_future.done() or turn.reports_failure:
            return
        if not replies:
            return
        for message in replies:
            self._apply_message_update(room, message.info)
            for part in message.parts:
                if part.type == "text" and part.message_id == message.info.id:
                    room.track_assistant_part(part)
        logger.info("Recovered OpenCode completion after stream connection")
        self.backend_turns.confirm_stopped(room.room_id, turn)
        await self._claim_deferred_parts(turn)
        await turn.approvals.abandon()
        self._resolve_turn(turn)

    async def _handle_live_event(self, event: OpencodeEvent) -> None:
        """Handle one event, keeping the stream every room shares.

        A stopped turn's tools raise ``CancelledError`` for a post it may no
        longer make, which must end neither the stream nor another room's turn.
        """
        try:
            await self._handle_event(event)
        except asyncio.CancelledError:
            if caller_is_cancelled():
                raise
            logger.info(
                "Dropped an OpenCode %s event: its turn was stopped", event.type
            )

    async def _handle_event(self, event: OpencodeEvent) -> None:
        room_state = await self._room_state_for_session(event.session_id)
        match event:
            case MessageUpdatedEvent() | SessionStatusEvent():
                self._observe_prompt_progress(event)
            case SessionIdleEvent() | SessionErrorEvent():
                self._confirm_session_stopped(event)
                if room_state is None:
                    await self._shutdown_client()
        if room_state is None:
            return

        match event:
            case MessageUpdatedEvent():
                await self._handle_message_update(room_state, event.properties.info)
            case MessagePartUpdatedEvent():
                if event.properties.part is not None:
                    await self._handle_part_update(room_state, event.properties.part)
            case MessagePartDeltaEvent():
                self._apply_part_delta(room_state, event)
            case PermissionAskedEvent():
                await room_state.approvals.on_permission_asked(
                    event.properties,
                    activity_tools=self._permission_tools(room_state, event.properties),
                )
            case QuestionAskedEvent():
                await room_state.approvals.on_question_asked(
                    event.properties,
                    activity_tools=self._permission_tools(room_state, event.properties),
                )
            case SessionErrorEvent():
                # The error class only: its data can carry provider text.
                logger.info(
                    "OpenCode turn: session.error room=%s session=%s error=%s",
                    room_state.room_id,
                    event.session_id,
                    event.properties.error.name if event.properties.error else None,
                )
                if (turn := room_state.turn) is None or not turn.submitted:
                    return
                turn.record_error(describe_error(event.properties.error))
                if turn.ended_by(event):
                    self._fail_turn(room_state.room_id, turn)
            case SessionIdleEvent():
                logger.info(
                    "OpenCode turn: session.idle room=%s session=%s",
                    room_state.room_id,
                    event.session_id,
                )
                # Idle is a terminal path: a permission/question still parked
                # on a human can never be answered on this turn once the
                # session has gone idle, and a later _begin_turn would make
                # it unreachable from the input handler.
                if (turn := room_state.turn) is None:
                    return
                if turn.ended_by(event):
                    if turn.failed:
                        self._fail_turn(room_state.room_id, turn)
                        return
                    await turn.approvals.abandon()
                    self._resolve_turn(turn)
                elif not turn.turn_future.done():
                    logger.info(
                        "Room %s: ignored an idle from before the running prompt "
                        "(submitted=%s)",
                        room_state.room_id,
                        turn.submitted,
                    )

    @staticmethod
    def _permission_tools(
        state: RoomState, request: OpencodePermissionRequest | OpencodeQuestionRequest
    ) -> AgentToolsProtocol | None:
        turn = state.turn
        if (
            turn is not None
            and request.tool is not None
            and request.tool.message_id in turn.attributed_messages
        ):
            return turn.tools
        return None

    async def _room_state_for_session(self, session_id: str | None) -> RoomState | None:
        if not session_id:
            return None

        async with self._state_lock:
            room_id = self._room_by_session.get(session_id)
            if not room_id:
                return None
            state = self._rooms.get(room_id)
            return state if state and state.session_id == session_id else None

    def _session_turn(self, session_id: str | None) -> tuple[str, TurnState] | None:
        """The room and turn ``session_id`` is stopping, or else running."""
        room_id = self._room_by_session.get(session_id or "")
        if room_id is None:
            return None
        turn = self.backend_turns.unconfirmed_handle(
            room_id
        ) or self.backend_turns.active_handle(room_id)
        if turn is None or turn.session_id != session_id:
            return None
        return room_id, turn

    def _observe_prompt_progress(
        self, event: MessageUpdatedEvent | SessionStatusEvent
    ) -> None:
        if (found := self._session_turn(event.session_id)) is None:
            return
        room_id, turn = found
        turn.observe_progress(event)
        if turn.reachable.is_set():
            self._make_reachable(room_id, turn)

    def _confirm_session_stopped(
        self, event: SessionIdleEvent | SessionErrorEvent
    ) -> None:
        """Record that the session's stopped or running prompt has ended."""
        if not event.ends_prompt or (
            (found := self._session_turn(event.session_id)) is None
        ):
            return
        room_id, turn = found
        stopped = self.backend_turns.unconfirmed_handle(room_id) is turn
        if not stopped and not turn.completed_by(event):
            return
        if (
            stopped
            and isinstance(event, SessionIdleEvent)
            and not turn.reachable.is_set()
        ):
            # An earlier run's idle, or one for an abort that stopped nothing.
            # If OpenCode joined the prompt to that run, no start will follow.
            if turn.taken:
                self._outwait(room_id, turn)
            return
        turn.reachable.set()
        self.backend_turns.confirm_stopped(room_id, turn)
        state = self._rooms.get(room_id)
        if state is None or state.session_id != turn.session_id:
            self._room_by_session.pop(turn.session_id, None)
        elif stopped and state.seed.replay_due:
            self._forget_session(state)

    async def _handle_message_update(
        self, room_state: RoomState, info: OpencodeMessageInfo | None
    ) -> None:
        self._apply_message_update(room_state, info)
        if (turn := room_state.turn) is not None:
            await self._claim_deferred_parts(turn)

    async def _claim_deferred_parts(self, turn: TurnState) -> None:
        """Show and report the parts whose messages turned out to be ``turn``'s."""
        for part in turn.unclaimed_activity.claim(turn.attributed_messages):
            await self._observe_native_part(turn, part)
        for part in turn.unclaimed_reports.claim(turn.answers):
            await self._report_tool_part(turn, part)

    def _apply_message_update(
        self, room_state: RoomState, info: OpencodeMessageInfo | None
    ) -> None:
        room_state.record_message(info, emit_usage=Emit.USAGE in self.features.emit)
        turn = room_state.turn
        if (
            turn is not None
            and info is not None
            and info.id
            and info.answers(turn.prompt_id)
        ):
            turn.attributed_messages.add(info.id)

    async def _handle_part_update(
        self, room_state: RoomState, part: OpencodePart
    ) -> None:
        if not part.id:
            return

        match part.type:
            case "text" | "reasoning":
                room_state.track_assistant_part(part)
            case "tool" if (turn := room_state.turn) is not None:
                await self._track_tool_part(turn, part)

    async def _track_tool_part(self, turn: TurnState, part: OpencodePart) -> None:
        """Show and report a tool part for the turn that owns its message.

        Activity does not depend on optional narration. A part whose message
        no prompt has claimed waits, and is never charged to ``turn``.
        """
        if part.message_id in turn.attributed_messages:
            await self._observe_native_part(turn, part)
        else:
            turn.unclaimed_activity.add(part)
        if part.message_id in turn.answers:
            await self._report_tool_part(turn, part)
        else:
            turn.unclaimed_reports.add(part)

    async def _report_tool_part(self, turn: TurnState, part: OpencodePart) -> None:
        if part.state is None or Emit.TOOL_CALLS not in self.features.emit:
            return

        state = part.state
        tool_name = self._canonical_tool_name(part.tool or "unknown")

        match state.status:
            case (
                OpencodeToolStatus.PENDING
                | OpencodeToolStatus.RUNNING
                | OpencodeToolStatus.COMPLETED
                | OpencodeToolStatus.ERROR
            ):
                pass
            case _:
                return

        call_id = part.call_id or part.id
        if call_id is None:
            return

        # OpenCode's first frame for a tool part is always PENDING with
        # input={} -- arguments land on the next frame (RUNNING or later).
        # Waiting past PENDING here is what makes the single report
        # (mark_tool_call fires once) land on a frame that actually carries
        # the arguments, instead of permanently losing them to an empty
        # first snapshot.
        if state.status != OpencodeToolStatus.PENDING and turn.mark_tool_call(call_id):
            await self._report_tool_call(turn, tool_name, state, call_id)

        if OpencodeToolStatus.is_terminal(state.status) and turn.mark_tool_result(
            call_id
        ):
            await self._report_tool_result(turn, tool_name, state, call_id)

    async def _observe_native_part(self, turn: TurnState, part: OpencodePart) -> None:
        if part.state is None or not part.id:
            return
        raw_name = part.tool or "unknown"
        canonical = self._canonical_tool_name(raw_name)
        if raw_name != canonical and canonical in self._own_tool_names:
            return
        key = part.call_id or part.id
        match part.state.status:
            case OpencodeToolStatus.RUNNING if key not in turn.native_calls:
                token = turn.native_calls[key] = object()
                await start_native_tool_activity(turn.tools, token, raw_name)
            case status if OpencodeToolStatus.is_terminal(status):
                if token := turn.native_calls.get(key):
                    await end_activity(turn.tools, token)
                turn.native_calls[key] = None

    def _apply_part_delta(
        self, room_state: RoomState, event: MessagePartDeltaEvent
    ) -> None:
        room_state.append_text_delta(event)

    async def _ensure_session(
        self, room_state: RoomState, history: OpencodeSessionState
    ) -> str:
        """Return the room's live, resumable, or fresh OpenCode session."""
        client = self._client
        if client is None:
            raise RuntimeError("OpenCode client is not initialized")

        if room_state.session_id and await self._session_exists(
            client, room_state.session_id
        ):
            return room_state.session_id

        candidate = self._resumable_session(room_state.room_id, history)
        if candidate and await self._session_exists(client, candidate):
            session_id, seed = candidate, SessionSeed(restored=True)
            room_state.recorded = candidate
        else:
            session = await client.create_session(
                title=self._build_session_title(room_state.room_id),
            )
            session_id, seed = str(session["id"]), SessionSeed()
        logger.info(
            "Room %s: %s OpenCode session %s",
            room_state.room_id,
            "restored" if seed.restored else "created",
            session_id,
        )

        async with self._state_lock:
            self._forget_session(room_state)
            room_state.session_id = session_id
            room_state.seed = seed
            self._room_by_session[session_id] = room_state.room_id
        return session_id

    async def _session_exists(
        self, client: OpencodeClientProtocol, session_id: str
    ) -> bool:
        try:
            await client.get_session(session_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            logger.info("OpenCode session %s no longer exists", session_id)
            return False
        return True

    def _resumable_session(
        self, room_id: str, history: OpencodeSessionState
    ) -> str | None:
        """Return the room's recorded session unless another registration owns it."""
        session = history.room_to_session.get(room_id)
        if session is None:
            return None
        registration = history.session_registrations.get(session)
        if registration == self._mcp_server_name:
            return session
        logger.info(
            "OpenCode session %s belongs to MCP registration %s; "
            "creating a new session for %s",
            session,
            registration,
            self._mcp_server_name,
        )
        return None

    def _forget_session(self, room_state: RoomState) -> None:
        if room_state.session_id:
            self._room_by_session.pop(room_state.session_id, None)
        room_state.session_id = None

    async def _seed_replay(
        self,
        room_state: RoomState,
        tools: AgentToolsProtocol,
        history: OpencodeSessionState,
        *,
        messages: Sequence[PlatformMessage],
        is_session_bootstrap: bool,
    ) -> list[str] | None:
        """Return the room transcript owed to a session that does not hold it yet.

        The runtime hands history to the adapter only on session bootstrap, so
        a session seeded later (an earlier seed failed, or the live session
        vanished) re-fetches it, formatted as bootstrap history is. A prompt
        sent without it seeds nothing.
        """
        if not room_state.seed.replay_due:
            return None
        if is_session_bootstrap:
            return history.replay_messages
        try:
            raw = await fetch_transcript(
                tools, room_id=room_state.room_id, messages=messages
            )
        except Exception:
            logger.warning(
                "Room %s: could not fetch history to seed the new OpenCode session",
                room_state.room_id,
                exc_info=True,
            )
            raise InputNotAccepted(RECOVERY_HISTORY_UNAVAILABLE) from None
        return build_replay_messages(raw)

    async def _record_session(self, room_state: RoomState, turn: TurnState) -> None:
        """Post the room's resume record once per seeded session."""
        if turn.session_id == room_state.recorded:
            return
        if await OPENCODE_RESUME_RECORD.post(
            turn.tools,
            room_id=room_state.room_id,
            seed=room_state.seed,
            session=turn.session_id,
            details={OpencodeMetadataKey.MCP_SERVER_NAME: self._mcp_server_name},
        ):
            room_state.recorded = turn.session_id

    def _begin_turn(
        self,
        room_state: RoomState,
        *,
        session_id: str,
        client: OpencodeClientProtocol,
        tools: AgentToolsProtocol,
        sender_ids: Sequence[str],
    ) -> TurnState:
        # Pinned to THIS turn specifically, not "whichever turn room_state.turn
        # currently is": an ask that outlives this _begin_turn must keep
        # acting on its own turn's client/session, never a successor's -- an
        # ambient lookup would silently misroute a reply or abort onto the
        # wrong turn.
        turn = room_state.begin_turn(
            session_id=session_id, client=client, tools=tools, sender_ids=sender_ids
        )
        turn.prompt_id = self._message_ids.next()
        turn.prompt_ids.add(turn.prompt_id)
        room_state.approvals = self._new_approvals(room_state, lambda: turn)
        turn.approvals = room_state.approvals
        return turn

    async def _watch_turn_completion(
        self,
        room_state: RoomState,
        room_id: str,
        turn: TurnState,
    ) -> None:
        # 'prompt_async returned' but no later 'session.idle' points at a
        # lost/late SSE terminal event, not a slow model -- distinct from the
        # 'timed out' branch below firing at 300s. 'watcher started' only says
        # the watcher is running: it starts before the prompt is sent.
        logger.info(
            "OpenCode turn: watcher started room=%s session=%s timeout=%ss",
            room_id,
            turn.session_id,
            self.config.turn_timeout_s,
        )
        # The timeout abort stays inside running(), so a STOP during that
        # HTTP call still finds the turn and the abort keeps running in the
        # owned stop task after this watcher is cancelled.
        try:
            async with self.backend_turns.running(room_id, turn):
                turn.registered.set()
                try:
                    await self._await_turn(turn)
                except TimeoutError:
                    logger.warning(
                        "OpenCode turn timed out for room %s (session=%s)",
                        room_id,
                        turn.session_id,
                    )
                    turn.reports_failure = True
                    await self.backend_turns.stop(room_id)
                    await self._report_timeout(room_id, turn)
                    return
                if turn.failed:
                    await self._end_failed_prompt(room_id, turn)
            # A prompt completes when its session goes idle without an error; a
            # stopped or cancelled one never gets here, so it seeds nothing.
            completed = not turn.failed
            if completed:
                room_state.seed.confirm()
                room_state.updates.settle()
            try:
                async with detached_turn(turn.tools, room_id=room_state.room_id):
                    await self._deliver_fallback_text(room_state.room_id, turn)
                await self._emit_turn_usage(room_id, turn)
            except Exception:
                logger.exception(
                    "Failed to deliver the OpenCode turn result for room %s", room_id
                )
                await self._report_delivery_failure(turn)
            if completed:
                await self._record_session(room_state, turn)
        finally:
            await turn.cancel_recovery()
            for token in turn.native_calls.values():
                if token is not None:
                    await end_activity(turn.tools, token)
            # Release the input handler waiter even if delivering the reply or
            # emitting usage raised (e.g. a sender-less turn has no one to
            # @mention, which the platform rejects) — otherwise the input handler
            # waits on turn_release_future forever.
            self._release_turn_wait_for(turn)
            self._clear_turn_state(
                room_state,
                expected_turn=turn,
                expected_task=asyncio.current_task(),
            )

    async def _registered(
        self, room_id: str, turn: TurnState, watcher: asyncio.Task[None]
    ) -> None:
        """Wait until ``turn`` holds the room, so its prompt may be sent.

        Raises the watcher's own failure when it could not register, and
        cancels when a stop came first.
        """
        registering = asyncio.create_task(turn.registered.wait())
        try:
            await asyncio.wait(
                {registering, watcher}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            registering.cancel()
        if watcher.done():
            await watcher
        if not self.backend_turns.is_active(room_id, turn):
            raise asyncio.CancelledError

    async def _submit(
        self, room_id: str, turn: TurnState, submission: Awaitable[None]
    ) -> None:
        try:
            await submission
        except Exception as error:
            if _proves_refusal(error):
                turn.reachable.set()
            self._outwait(room_id, turn)
            raise

    def _make_reachable(self, room_id: str, turn: TurnState) -> None:
        """Let a stop abort ``turn``, sending one that gave up waiting for this."""
        turn.reachable.set()
        if not turn.abort_sent:
            self.backend_turns.resend_stop(room_id, turn)

    async def _stop_turn(self, turn: TurnState) -> None:
        """Stop a cancelled turn's backend work, posting nothing for it.

        The watcher goes first, so the abort's ``session.idle`` cannot make it
        post fallback text. A watcher that is itself reporting a failure asked
        for this stop; cancelling it would drop the report.
        """
        if turn.watcher is not None and not turn.reports_failure:
            turn.watcher.cancel()
        if not turn.submitted:
            turn.reachable.set()
        reason = "failed" if turn.reports_failure else "stopped"
        try:
            async with asyncio.timeout(_START_WAIT_SECONDS):
                await turn.reachable.wait()
        except TimeoutError:
            # It may be running unseen, as when the event stream is down.
            logger.info(
                "OpenCode has not shown the %s prompt running; aborting session %s",
                reason,
                turn.session_id,
            )
            await self._abort_turn(turn, reason)
            await turn.reachable.wait()
        if not await turn.approvals.abandon():
            await self._abort_turn(turn, reason)

    async def _end_failed_prompt(self, room_id: str, turn: TurnState) -> None:
        """Wait until OpenCode can take the session's next prompt.

        It reports an error before its runner has cleaned up, and drops a prompt
        sent until then. It answers an abort only once that runner has ended.
        """
        try:
            await self.backend_turns.stop(room_id)
        finally:
            # Neither a failed abort nor a user's stop meanwhile may close the
            # room: this prompt is already over.
            self.backend_turns.confirm_stopped(room_id, turn)
            if room_id not in self._rooms:
                self._room_by_session.pop(turn.session_id, None)

    async def _report_timeout(self, room_id: str, turn: TurnState) -> None:
        try:
            if turn.tools:
                await turn.tools.send_failure(
                    AgentFailure(
                        _PROVIDER,
                        "OpenCode timed out before completing the turn.",
                        FAILURE_CODE_TIMEOUT,
                    )
                )
            # Tokens spent before the timeout were still spent — emit them,
            # same as the success path (best-effort; no-op if none captured).
            await self._emit_turn_usage(room_id, turn)
        except Exception:
            logger.exception(
                "Failed to report the OpenCode timeout for room %s", room_id
            )
            await self._report_delivery_failure(turn)

    async def _abort_turn(self, turn: TurnState, reason: str) -> None:
        """Best-effort: tell OpenCode to stop working on this room's session."""
        reachable = turn.reachable.is_set()
        try:
            await turn.client.abort_session(turn.session_id)
        except Exception:
            logger.exception(
                "Failed to abort %s OpenCode session %s",
                reason,
                turn.session_id,
            )
        else:
            # An abort that failed or was cut off must be sent again.
            turn.abort_sent = reachable

    async def _abort_owner_turn(self, owner: TurnOwner, reason: str) -> None:
        if turn := owner():
            await self._abort_turn(turn, reason)

    @staticmethod
    async def _report_delivery_failure(turn: TurnState) -> None:
        """Tell the room the turn finished but its result could not be posted.

        A failure event needs no mentions, so it still lands when the reply
        itself was rejected for having none, and it marks the turn reported.
        """
        await turn.tools.send_failure(
            AgentFailure(
                _PROVIDER,
                "OpenCode finished the turn but the result could not be posted "
                "to the room.",
            )
        )

    async def _await_turn(self, turn: TurnState) -> None:
        """Await turn completion, but don't charge human-approval time to the
        compute budget.

        A manual permission/question parks the turn on a human reply, which is
        bounded by the ask's own expiry timer -- not by ``turn_timeout_s``. So
        the deadline is ``turn_timeout_s`` of *compute*: it moves out by however
        long the turn sat on a human, which is why the budget is recomputed each
        slice rather than fixed when the watcher started -- an approval that
        arrives before the deadline still has to leave the resumed work its full
        budget. ``shield`` keeps a timed-out slice from cancelling the
        still-running turn.
        """
        loop = asyncio.get_running_loop()
        approvals = turn.approvals
        started = loop.time()

        def deadline() -> float:
            return started + self.config.turn_timeout_s + approvals.human_wait_seconds

        while True:
            try:
                # Not wait_for: on Python 3.11 it drops a user's stop that lands
                # just as the turn ends.
                async with asyncio.timeout_at(deadline()):
                    await asyncio.shield(turn.turn_future)
                return
            except TimeoutError:
                # Genuinely out of compute budget with nobody deliberating.
                if not approvals.awaiting_human() and deadline() <= loop.time():
                    raise
                # Otherwise wait out any parked ask (a no-op if none) and retry
                # against the extended deadline.
                await approvals.wait_until_idle()

    def _release_turn_wait_for(self, turn: TurnState) -> None:
        self._resolve_future(turn.turn_release_future)

    def _release_turn_wait_for_owner(self, owner: TurnOwner) -> None:
        """Release ``on_message`` early while the turn waits on a human."""
        if turn := owner():
            turn.tools.turn.detach()
            self._release_turn_wait_for(turn)

    def _resolve_turn(self, turn: TurnState) -> None:
        """Mark a turn done and release whoever is waiting on it."""
        self._resolve_future(turn.turn_future)
        self._release_turn_wait_for(turn)

    def _fail_turn(self, room_id: str, turn: TurnState) -> None:
        """End a turn whose error is recorded, stopping its session.

        The stop is asked for before anything awaits, so from here on the turn
        serves no tool call and a user's stop leaves the room open. It also
        abandons an ask still parked on a human.
        """
        if self.backend_turns.is_active(room_id, turn):
            turn.reports_failure = True
            # Its error may come before any run, so no start need follow.
            turn.reachable.set()
            self.backend_turns.cancel(room_id)
        self._resolve_turn(turn)

    def _fail_turn_for_owner(
        self, room_id: str, owner: TurnOwner, message: str
    ) -> None:
        if turn := owner():
            turn.record_error(message)
            self._fail_turn(room_id, turn)

    def _clear_turn_state(
        self,
        room_state: RoomState,
        *,
        expected_turn: TurnState | None = None,
        expected_task: asyncio.Task[None] | None = None,
    ) -> None:
        if expected_turn is not None and room_state.turn is not expected_turn:
            return

        if room_state.turn is not None:
            watcher = room_state.turn.watcher
            if watcher is not None and watcher is not expected_task:
                self.backend_turns.cancel(room_state.room_id)
                watcher.cancel()
            room_state.turn.approvals.cancel()
            if (
                room_state.seed.replay_due
                and self.backend_turns.unconfirmed_handle(room_state.room_id) is None
            ):
                # The seeding prompt never completed, so the session is not
                # resumable; it stays on the server, unused.
                logger.info(
                    "OpenCode session %s was not seeded; room %s will seed a new one",
                    room_state.session_id,
                    room_state.room_id,
                )
                self._forget_session(room_state)
            room_state.finished_prompts.extend(room_state.turn.prompt_ids)
        room_state.turn = None

    @staticmethod
    def _resolve_future(future: asyncio.Future[None] | None) -> None:
        if future is not None and not future.done():
            future.set_result(None)

    async def _deliver_fallback_text(self, room_id: str, turn: TurnState) -> None:
        text = "\n".join(
            part_text.strip()
            for part_text in turn.text_parts.values()
            if part_text.strip()
        ).strip()

        # If this logs but the room never sees a reply, the fallback REST post
        # (or the test's observer WebSocket) is the fault, not model completion.
        logger.info(
            "OpenCode turn: delivering fallback room=%s "
            "(text=%d chars, error=%s, replied=%s)",
            room_id,
            len(text),
            turn.failed,
            turn.tools.turn.replied,
        )

        # An error is still surfaced after a tool reply -- it is not a text reply.
        try:
            reply = text if self.config.fallback_send_agent_text else None
            relayed = False
            if not turn.tools.turn.replied and (
                has_visible_content(reply or "")
                or (not turn.tools.turn.complete and not turn.last_error_message)
            ):
                mentions = await automatic_mentions(
                    turn.tools, tuple(sender["id"] for sender in turn.pending_mentions)
                )
                room = self._rooms.get(room_id)
                if room is None or room.turn is not turn:
                    raise asyncio.CancelledError
                if mentions or not turn.last_error_message:
                    relayed = (
                        bool(mentions)
                        and has_visible_content(reply or "")
                        and not turn.tools.turn.replied
                    )
                    await finish_automatic_reply(turn.tools, reply, mentions)
            if turn.last_error_message and not relayed:
                await turn.tools.send_failure(
                    AgentFailure(_PROVIDER, turn.last_error_message)
                )
        finally:
            turn.pending_mentions = []

    async def _emit_turn_usage(self, room_id: str, turn: TurnState) -> None:
        """Sum the turn's per-assistant-message usage and emit it.

        A no-op when usage reporting is off (``Emit.USAGE`` absent) or
        nothing was captured: the base ``emit_usage`` skips an empty total.
        Holding ``turn`` keeps the snapshot stable after a later
        ``_begin_turn``. A live OpenCode server reports ``tokens`` on each
        assistant ``info``; mocked/offline runs don't, so the total is
        simply empty there.
        """
        if Emit.USAGE not in self.features.emit:
            return
        total = sum(turn.usage_by_message.values(), TurnUsage())
        logger.info(
            "OpenCode turn: usage room=%s session=%s messages=%s empty=%s",
            room_id,
            turn.session_id,
            len(turn.usage_by_message),
            total.is_empty,
        )
        await self.emit_usage(turn.tools, total)

    async def _report_tool_call(
        self,
        turn: TurnState,
        tool_name: str,
        state: OpencodeToolState,
        call_id: str,
    ) -> None:
        try:
            await turn.tools.send_event(
                json.dumps(
                    {
                        ToolEventKey.NAME: tool_name,
                        ToolEventKey.ARGS: state.input,
                        ToolEventKey.TOOL_CALL_ID: call_id,
                    }
                ),
                "tool_call",
            )
        except Exception:
            logger.exception("Failed to report OpenCode tool_call for %s", call_id)

    async def _report_tool_result(
        self,
        turn: TurnState,
        tool_name: str,
        state: OpencodeToolState,
        call_id: str,
    ) -> None:
        output: Any
        is_error = state.status == OpencodeToolStatus.ERROR
        if is_error:
            output = {"error": state.error or "OpenCode tool failed"}
        else:
            output = state.reported_output

        try:
            await turn.tools.send_event(
                json.dumps(
                    {
                        ToolEventKey.NAME: tool_name,
                        ToolEventKey.OUTPUT: output,
                        ToolEventKey.TOOL_CALL_ID: call_id,
                        ToolEventKey.IS_ERROR: is_error,
                    }
                ),
                "tool_result",
            )
        except Exception:
            logger.exception("Failed to report OpenCode tool_result for %s", call_id)

    def _build_session_title(self, room_id: str) -> str:
        return f"{self.config.session_title_prefix}: {self.agent_name or 'Agent'} / {room_id}"

    def _build_model_payload(self) -> dict[str, str] | None:
        if not self.config.provider_id or not self.config.model_id:
            return None
        return {
            "providerID": self.config.provider_id,
            "modelID": self.config.model_id,
        }

    def _build_prompt_parts(
        self,
        messages: Sequence[PlatformMessage],
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        replay_messages: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        lines: list[str] = []
        if replay_messages:
            lines.append(
                "Previous OpenCode session state was missing. Recovered room history:"
            )
            lines.extend(replay_messages)
        if participants_msg:
            lines.append(f"{SYSTEM_UPDATE_PREFIX}{participants_msg}")
        if contacts_msg:
            lines.append(f"{SYSTEM_UPDATE_PREFIX}{contacts_msg}")

        lines.append(format_current_inputs(messages))
        return [{"type": "text", "text": "\n".join(lines)}]

    def _format_http_error(self, exc: httpx.HTTPStatusError) -> str:
        try:
            payload = exc.response.json()
        except ValueError:
            payload = exc.response.text
        return f"OpenCode request failed ({exc.response.status_code}): {payload}"
