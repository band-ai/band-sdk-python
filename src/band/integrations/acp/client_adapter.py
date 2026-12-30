"""ACP adapter that bridges Band rooms to a remote ACP runtime."""

from __future__ import annotations

import asyncio
import inspect
import logging
import shutil
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from functools import partial
from typing import Any, ClassVar, Generic, TypeAlias, final
from uuid import uuid4

from acp import spawn_agent_process
from acp.exceptions import RequestError
from acp.schema import (
    AcpMcpServer,
    ClientCapabilities,
    HttpHeader,
    HttpMcpServer,
    McpServerStdio,
    NewSessionResponse,
    PermissionOption,
    SetSessionConfigOptionResponse,
    SseMcpServer,
    StopReason,
)
from band_sdk_core import AgentFailure
from pydantic import (
    Field,
    PositiveFloat,
    field_validator,
    model_validator,
)
from typing_extensions import TypeVar, Unpack

from band.converters.acp_client import (
    ACP_CLIENT_RESUME_RECORD,
    ACPClientHistoryConverter,
    retirement_metadata,
)
from band.converters.helpers import (
    HISTORY_REPLAY_HEADER,
    build_replay_messages,
    new_message_marker,
)
from band.core.adapterconfig import BaseAdapterConfig
from band.core.delivery import DeliveryFailedError, reraise_delivery_cause
from band.core.exceptions import (
    BandConfigError,
    InputNotAccepted,
)
from band.core.model_catalog import ModelSelection
from band.core.protocols import (
    FAILURE_CODE_TIMEOUT,
    GENERIC_PROVIDER_FAILURE_MESSAGE,
    AgentToolsProtocol,
    send_event_safe,
)
from band.core.retention import (
    ProviderActivity,
    ReleaseCause,
    ReleaseOutcome,
    RoomRetention,
    RoomRetentionConfig,
    require_disabled_retention,
)
from band.core.retention.cleanup import await_owned_result, spawn_owned
from band.core.simple_adapter import BatchInputAdapter
from band.core.tool_filter import filter_tool_schemas
from band.core.turn_lifecycle import (
    TURN_SETTLE_GRACE_S,
    BackendTurns,
    TurnSettleTimeout,
)
from band.core.types import (
    AdapterFeatures,
    Capability,
    Emit,
    FeatureKwargs,
    MessageType,
    PlatformMessage,
)
from band.integrations.acp.client_profiles import ACPClientProfile
from band.integrations.acp.client_runtime import ACPRuntime
from band.integrations.acp.client_types import (
    ACPClientSessionState,
    ACPRoom,
    ACPTurn,
    BandACPClient,
    PromptBinding,
    RoomSession,
    ToolOrigin,
    ToolRoute,
    is_session_busy,
)
from band.integrations.acp.collecting import ACPCollectingClient
from band.integrations.acp.model_selection import (
    ACPModelOptions,
    apply_model_selection,
    locate_model_options,
)
from band.integrations.acp.permissions import (
    ElicitationHandler,
    ElicitationNarrator,
    PermissionHandler,
    PermissionNarrator,
    allow_permission,
    cancel_permission,
    decline_elicitation,
    permission_option_ids,
    select_allow_option_id,
)
from band.integrations.acp.room_emitter import RoomTurnEmitter
from band.integrations.acp.session_config import (
    CONFIG_FAILURE_PREFIX,
    RESOLVER_CONFIG_OPTION_ID,
    ACPConfigError,
    ACPConfigRequest,
    ACPConfigUnreachableError,
    SessionConfigOption,
    SessionConfigResolver,
    SessionConfigSetter,
    apply_session_config_selections,
)
from band.integrations.acp.sessioninit import SessionSetupObserver
from band.integrations.acp.types import (
    ACP_FAILURE_PROVIDER,
    CANCELLED_STOP,
    REFUSAL_STOP,
    ACPToolActivity,
    ACPToolCall,
)
from band.integrations.mcp import (
    BandMCPBackend,
    BandMCPBackendSettings,
    BandMCPTransport,
    SharedBandMCPBackend,
)
from band.runtime.activity import UNKNOWN_ACTIVITY_TOOL_NAME
from band.runtime.custom_tools import (
    CustomToolDef,
    get_custom_tool_name,
)
from band.runtime.formatters import (
    SENDER_METADATA_INSTRUCTION,
    format_current_inputs,
)
from band.runtime.prompts import (
    COMMUNICATION_INSTRUCTIONS,
    TURN_COMPLETION_GUIDANCE,
    render_system_prompt,
    system_updates,
)
from band.runtime.sessionresume import (
    SessionSeed,
    fetch_transcript,
    seeding_roster,
)
from band.runtime.tools import (
    BAND_MCP_SERVER_NAME,
    CHAT_ID_FIELD_NAME,
    LEGACY_SEND_MESSAGE_TOOL,
    ToolDefinition,
    canonicalize_mcp_tool_name,
    get_band_tool_category,
    iter_tool_definitions,
)
from band.workspaces import (
    RoomWorkspaces,
    WorkspaceResolver,
    workspace_resolver_for,
)

logger = logging.getLogger(__name__)

PermissionOptionValue: TypeAlias = PermissionOption | Mapping[str, object]
PermissionResolver: TypeAlias = Callable[
    ["ACPPermissionRequest"], Awaitable[str | None]
]


@dataclass(frozen=True)
class ACPPermissionRequest:
    """The permission choices advertised for one ACP tool call."""

    room_id: str
    session_id: str
    tool_call: ACPToolCall
    options: tuple[PermissionOptionValue, ...]


@dataclass(frozen=True)
class SessionMcpServers:
    """The MCP servers a session is created or loaded with."""

    external: tuple[object, ...]
    band: LocalMcpServerConfig | None = None
    route: ToolRoute | None = None

    @property
    def servers(self) -> list[object]:
        return [*self.external, *([] if self.band is None else [self.band])]

    @property
    def band_url(self) -> str | None:
        return None if self.band is None else self.band.url


class ACPTurnTimeoutError(TimeoutError):
    """The adapter deadline expired before the ACP prompt completed."""


class ACPNewSessionTimeout(TimeoutError):
    """The setup deadline expired with an unanswered ``session/new``."""


LocalMcpServerConfig = HttpMcpServer | SseMcpServer
# What ACP's session/new takes; YAML/JSON entries validate into these.
SessionMcpServer = HttpMcpServer | SseMcpServer | AcpMcpServer | McpServerStdio
ResolvedMcpServer: TypeAlias = HttpMcpServer | SseMcpServer | McpServerStdio
McpServerResolver: TypeAlias = Callable[[str], Awaitable[Sequence[ResolvedMcpServer]]]


class ACPMcpServerResolutionError(ValueError):
    """The room's resolved MCP servers cannot be used by its ACP agent."""


SESSION_CLOSE_TIMEOUT_SECONDS = 5.0
DEFAULT_TURN_TIMEOUT_SECONDS = 300.0
# One acquisition launches the agent and runs initialize/authenticate, a wake
# also reloads its session, and one session setup resolves its MCP servers,
# loads or creates the session, and applies its configuration.
ACP_TRANSITION_TIMEOUT_S = 30.0
# How a turn reports a room process that did not start or stop within
# ``retention.transition_timeout_s``.
PROCESS_NOT_READY_ERROR = "ACP agent process did not become ready in time"
# Opens the Band context sent with the first prompt of an ACP session.
SYSTEM_CONTEXT_HEADER = "[System Context]"


class SessionCloseReason(StrEnum):
    """Why an ACP session is closed before a room is done with it (for logs)."""

    UNCONFIGURED = "unconfigured"
    STALE_BAND_MCP_URL = "stale Band MCP URL"
    UNSEEDED = "seeding prompt did not complete"
    CANCELLED = "prompt was cancelled"


def _refused_elicitation(request: Mapping[str, Any]) -> object:
    """The answer to a form whose prompt no longer runs."""
    del request
    return decline_elicitation()


def _setup_interrupted(room: ACPRoom) -> bool:
    task = asyncio.current_task()
    return task is not None and (task.cancelling() > 0 or task is room.abandoned_setup)


# The transport seam: a callable matching ACPRuntime's spawn_process contract —
# ``(client, *command, env=..., transport_kwargs=...) -> async CM yielding (conn, _)``.
# The adapter validates the transport boundary, while ACPRuntime retains this seam
# for lower-level runtime tests and direct runtime consumers.
SpawnProcess = Callable[..., object]


def _resolve_launcher(command: list[str]) -> list[str]:
    """Resolve the launcher to its full path so the subprocess spawns on Windows.

    An npm-installed launcher like ``npx`` is ``npx.cmd`` on Windows, and
    ``create_subprocess_exec`` does not apply PATHEXT to a bare name — so it fails
    with ``FileNotFoundError``. ``shutil.which`` finds the ``.cmd`` shim (and the
    plain binary on POSIX). A name that can't be resolved is left as-is, so a
    genuinely missing binary still fails loudly at spawn.
    """
    if not command:
        return command
    resolved = shutil.which(command[0])
    return [resolved, *command[1:]] if resolved else list(command)


def _config_setter(runtime: ACPRuntime) -> SessionConfigSetter:
    """``session/set_config_option`` on ``runtime``, in the applier's shape."""

    async def set_option(
        session_id: str, option_id: str, value: str
    ) -> SetSessionConfigOptionResponse | None:
        return await runtime.set_config_option(
            session_id=session_id, config_id=option_id, value=value
        )

    return set_option


def _to_agent_failure(exc: Exception) -> AgentFailure:
    """Parse a turn-ending exception into the shared provider-failure shape.

    ``RequestError`` is raised for a JSON-RPC error the remote agent
    returned; its numeric ``code``/``data`` carry more than the generic
    message alone.
    """
    if isinstance(exc, RequestError):
        return AgentFailure(ACP_FAILURE_PROVIDER, str(exc), str(exc.code), exc.data)
    return AgentFailure(ACP_FAILURE_PROVIDER, GENERIC_PROVIDER_FAILURE_MESSAGE)


# A TCP endpoint is one shared process, so it cannot serve one room each.
_TCP_SETTINGS = ("host", "port")
_TCP_TRANSPORT_REJECTED = "TCP ACP transport cannot guarantee room process isolation"


class ACPClientAdapterConfig(BaseAdapterConfig):
    """Settings for bridging Band rooms to an ACP agent over stdio.

    Each room gets its own agent subprocess launched in the room's workspace.

    Attributes:
        command: The agent's launch command; a single string is one argv
            element.
        retention: Residency settings; ``transition_timeout_s``
            (``ACP_TRANSITION_TIMEOUT_S`` by default) bounds each start and
            each session setup, so a slower one fails its turn and its room
            recovers.
        env: Extra environment for the agent subprocess.
        cwd: Root under which each room gets its own workspace directory;
            exclusive with the adapter's ``workspace_for_room``.
        mcp_servers: MCP servers passed to each new ACP session.
        inject_band_tools: Serve the Band tools to each session over a
            loopback MCP server. Only served tools refuse the model's calls
            after it declines; an external Band MCP server cannot. Each
            session dials its own opaque endpoint, which serves calls only
            while that session's prompt runs. Cancelling a prompt retires its
            session and endpoint: later calls are refused and the room's next
            prompt starts a fresh session seeded with the transcript. A call
            does not name its prompt, so one that outlives a prompt that ended
            normally counts as the session's next prompt, decline included.
        auth_method: ACP auth method to ``authenticate`` with after
            ``initialize``; ``None`` skips authentication.
        custom_section: Extra instructions added to the session's system
            context.
        use_unstable_protocol: Speak ACP's unstable protocol methods.
        turn_timeout_s: Seconds a prompt may run before the turn is cancelled
            and a ``timeout`` failure is posted to the room.
        model: Model selected from each session's advertised catalog; a value
            the catalog does not offer fails the turn.
        reasoning_effort: Reasoning effort selected the same way.
    """

    retention_unavailable_reason: ClassVar[str] = (
        "ACP end_turn and loadSession do not establish whole-session inactivity "
        "or non-cancelling shutdown"
    )

    command: tuple[str, ...]
    retention: RoomRetentionConfig = Field(
        default_factory=lambda: RoomRetentionConfig(
            transition_timeout_s=ACP_TRANSITION_TIMEOUT_S
        )
    )
    env: dict[str, str] | None = None
    cwd: str | None = None
    mcp_servers: tuple[SessionMcpServer, ...] = ()
    inject_band_tools: bool = True
    auth_method: str | None = None
    custom_section: str = ""
    use_unstable_protocol: bool = False
    turn_timeout_s: PositiveFloat = DEFAULT_TURN_TIMEOUT_SECONDS
    turn_settle_timeout_s: TurnSettleTimeout = TURN_SETTLE_GRACE_S
    model: str | None = None
    reasoning_effort: str | None = None

    @field_validator("retention")
    @classmethod
    def _require_safe_retention(
        cls, retention: RoomRetentionConfig
    ) -> RoomRetentionConfig:
        return require_disabled_retention(
            retention,
            reason=f"Idle retention is unavailable: {cls.retention_unavailable_reason}.",
        )

    @model_validator(mode="before")
    @classmethod
    def _reject_tcp_transport(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and any(name in data for name in _TCP_SETTINGS):
            raise ValueError(_TCP_TRANSPORT_REJECTED)
        return data

    @field_validator("command", mode="before")
    @classmethod
    def _split_command(cls, command: Any) -> Any:
        if isinstance(command, str):
            return (command,) if command else ()
        return command

    @field_validator("command")
    @classmethod
    def _require_command(cls, command: tuple[str, ...]) -> tuple[str, ...]:
        if not command:
            raise ValueError("ACP stdio transport requires a command")
        return command


# Lets each backend subclass type ``self.config`` as its own config class.
ACPClientAdapterConfigT = TypeVar(
    "ACPClientAdapterConfigT",
    bound=ACPClientAdapterConfig,
    default=ACPClientAdapterConfig,
)


class ACPClientAdapter(
    BatchInputAdapter[ACPClientSessionState], Generic[ACPClientAdapterConfigT]
):
    """Adapter that forwards Band messages to a remote ACP agent.

    The adapter owns Band bridge concerns such as room-to-session mapping,
    session rehydration, system-context bootstrapping, Band MCP injection,
    and emitting replies back to the platform. ACP subprocess lifecycle,
    prompt delivery, and session-update buffering live in ``ACPRuntime``.

    Sessions follow the resume rule in ``band.runtime.sessionresume``; how
    a seeding prompt settles is in ``_settle_session``.
    """

    SUPPORTED_EMIT: ClassVar[frozenset[Emit]] = frozenset(
        {Emit.TOOL_CALLS, Emit.THOUGHTS, Emit.TASK_EVENTS}
    )
    SUPPORTED_CAPABILITIES: ClassVar[frozenset[Capability]] = frozenset(
        {Capability.MEMORY, Capability.CONTACTS, Capability.TASKS, Capability.FILES}
    )
    # Default ACP: an answered prompt settles the stop. Adapters whose native
    # work can outlive that answer override this to False so only process
    # release reopens the room.
    PROMPT_ANSWER_CONFIRMS_STOP: ClassVar[bool] = True

    def __init__(
        self,
        config: ACPClientAdapterConfigT,
        *,
        additional_tools: list[CustomToolDef] | None = None,
        workspace_for_room: WorkspaceResolver | None = None,
        profile: ACPClientProfile | None = None,
        resolve_session_config: SessionConfigResolver | None = None,
        resolve_permission: PermissionResolver | None = None,
        client_capabilities: ClientCapabilities | None = None,
        resolve_mcp_servers: McpServerResolver | None = None,
        spawn_process: SpawnProcess | None = None,
        **features: Unpack[FeatureKwargs],
    ) -> None:
        """Bridge Band rooms to the ACP agent ``config`` launches.

        Args:
            config: The agent command and the bridge's plain settings.
            additional_tools: Custom tools served next to the Band tools.
            workspace_for_room: Maps a room id to its absolute workspace;
                defaults to ``./.band-workspaces/<room-id>``.
            profile: Handles a backend's ACP extension methods.
            resolve_session_config: Picks session config options after each
                new or restored session; exclusive with ``config.model`` and
                ``config.reasoning_effort``.
            resolve_permission: Chooses a permission option per tool call;
                ``None`` approves with the agent's allow option.
            client_capabilities: Capabilities advertised at ``initialize``.
            resolve_mcp_servers: Returns native MCP descriptors for the room's
                workspace once per session setup, after initialize. Replaces
                configured external servers, keeping Band routing. Stdio is
                always accepted; HTTP/SSE require explicit agent support.
            spawn_process: Rejected: a custom transport cannot guarantee one
                process per room.
        """
        super().__init__(
            history_converter=ACPClientHistoryConverter(),
            **features,
        )
        self.config = config
        if not self.model_selection.is_empty and resolve_session_config is not None:
            raise ValueError(
                "set either model/reasoning_effort or resolve_session_config, not both"
            )
        if spawn_process is not None:
            raise ValueError(
                "custom ACP transports cannot guarantee room process isolation"
            )
        self._workspace_for_room = workspace_resolver_for(
            config.cwd, workspace_for_room
        )
        self._custom_tools: list[CustomToolDef] = list(additional_tools or [])
        self._tool_definitions, self._own_tool_names = self._registered_tools()
        self._profile = profile
        self._resolve_session_config = resolve_session_config
        self._resolve_permission = resolve_permission
        self._client_capabilities = client_capabilities
        self._resolve_mcp_servers = resolve_mcp_servers
        self._workspaces = RoomWorkspaces(self._workspace_for_room)
        self._retention = RoomRetention(
            config.retention, settle_grace_s=config.turn_settle_timeout_s
        )
        self._rooms: dict[str, ACPRoom] = {}
        self._routes: dict[str, ToolRoute] = {}
        self._backend_turns = BackendTurns[ACPTurn](
            self._cancel_agent_turn,
            provider=ACP_FAILURE_PROVIDER,
            requires_confirmation=True,
        )
        # Outlives the room's sessions; see apply_model_selection.
        self._room_selections: dict[str, ModelSelection] = {}
        self._mcp = SharedBandMCPBackend(self._mcp_settings)

    @property
    def backend_turns(self) -> BackendTurns[ACPTurn]:
        return self._backend_turns

    @property
    def model_selection(self) -> ModelSelection:
        """Applied per session from its live catalog, not checked at start."""
        return ModelSelection(
            model=self.config.model, reasoning_effort=self.config.reasoning_effort
        )

    async def apply_model_selection(
        self, selection: ModelSelection, *, room_id: str
    ) -> None:
        """Switch ``room_id``'s ACP session, checked against its catalog when applied.

        The switch queues behind the room's running and queued prompts, as one
        more turn would; other rooms never wait on it. A live session switches
        now and raises ``BandConfigError`` (an ``ACPConfigError`` naming what
        the session offers, when it rejects ``selection``). A room whose
        process is up without a session or one being set up keeps ``selection``
        for its next session, whose turn fails if its catalog refuses it.
        Only a switch that returns counts: the room keeps that selection for
        the adapter's lifetime, and every
        later session for it starts there until one refuses it. A switch that
        raises may leave the live session partly switched, but later sessions
        start where they would have before it. Other rooms keep the configured
        selection. Refused when ``resolve_session_config`` configures sessions
        instead. An empty ``selection`` changes nothing.
        """
        if self._resolve_session_config is not None:
            raise BandConfigError(
                "a runtime model switch cannot be combined with resolve_session_config"
            )
        if selection.is_empty:
            return
        room = self._rooms.get(room_id)
        if room is None:
            raise _no_live_session(room_id)
        # Owned by the room, so its disposal settles and joins the switch
        # instead of closing the process under it. A closing room refuses the
        # switch here, before it ever runs.
        session = room.live_record
        switch = room.retained.start_owned(
            partial(
                self._switch_room,
                room,
                selection,
                queued_during_seed=session is not None and session.seed.replay_due,
            )
        )
        try:
            await switch
        except (asyncio.CancelledError, RuntimeError) as error:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            if not room.retained.closing:
                raise
            raise _session_ended_mid_switch(room_id) from error

    async def _switch_room(
        self, room: ACPRoom, selection: ModelSelection, *, queued_during_seed: bool
    ) -> None:
        async with room.reservation:
            room.retained.require_admission()
            # A stopped seed can lose both session and process before an
            # already accepted switch gets the room. Never restart it here.
            if room.awaits_session or (
                queued_during_seed and room.session is None and room.runtime is None
            ):
                self._queue_room_selection(room.room_id, selection)
                return
            await self._switch_live_session(room, selection)

    async def _switch_live_session(
        self, room: ACPRoom, selection: ModelSelection
    ) -> None:
        async def require_live_session() -> None:
            if room.live_session is None:
                raise _no_live_session(room.room_id)

        async with room.retained.use(prepare=require_live_session):
            session = room.live_session
            if session is None:
                raise _no_live_session(room.room_id)
            session_id, runtime = session
            async with runtime.config_lock:
                try:
                    await self._apply_model_selection(runtime, session_id, selection)
                except ACPConfigError:
                    # A session replaced while this switch queued or ran fails
                    # it however the old one answered; that is the cause.
                    self._ensure_session_live(room, session)
                    logger.warning(
                        "Switching room %s to %s failed; its session runs %s",
                        room.room_id,
                        selection,
                        self._running_selection(runtime, session_id),
                    )
                    raise
                self._ensure_session_live(room, session)
                self._remember_room_selection(room.room_id, session_id, runtime)

    @staticmethod
    def _ensure_session_live(room: ACPRoom, session: tuple[str, ACPRuntime]) -> None:
        if room.live_session != session:
            raise _session_ended_mid_switch(room.room_id)

    def _running_selection(
        self, runtime: ACPRuntime, session_id: str
    ) -> ModelSelection:
        return self.locate_model_options(
            runtime.config_options(session_id)
        ).current_selection()

    def _remember_room_selection(
        self, room_id: str, session_id: str, runtime: ACPRuntime
    ) -> None:
        running = self._running_selection(runtime, session_id)
        self._room_selections[room_id] = running
        logger.info(
            "ACP session %s for room %s now runs %s", session_id, room_id, running
        )

    def _queue_room_selection(self, room_id: str, selection: ModelSelection) -> None:
        """Start the room's next session at ``selection``, checked when applied."""
        current = self._room_selection(room_id)
        # Efforts belong to a model, so a new model drops the current effort.
        base = current if selection.model in (None, current.model) else ModelSelection()
        queued = base.model_copy(update=selection.model_dump(exclude_none=True))
        self._room_selections[room_id] = queued
        logger.info("Room %s's next ACP session will run %s", room_id, queued)

    def _room_selection(self, room_id: str) -> ModelSelection:
        return self._room_selections.get(room_id, self.model_selection)

    def locate_model_options(
        self, options: Sequence[SessionConfigOption]
    ) -> ACPModelOptions:
        """Find the session's model and effort selects.

        The default reads the spec-reserved categories; agents that publish
        them under other ids or categories override this.
        """
        return locate_model_options(options)

    def apply_effective_features(self, features: AdapterFeatures) -> None:
        """Rebuild the lazy MCP registration after capability negotiation."""
        super().apply_effective_features(features)
        self._tool_definitions, self._own_tool_names = self._registered_tools()

    def _registered_tools(self) -> tuple[list[ToolDefinition], frozenset[str]]:
        """The tools this adapter registers on the loopback MCP server.

        Band platform tools plus custom tools, computed once at construction
        so MCP registration and tool-name canonicalization share one
        vocabulary.
        """
        definitions = list(
            iter_tool_definitions(
                # Memory is an opt-in enterprise capability; contacts are not
                # gated on Capability.CONTACTS despite the same flag shape —
                # every existing caller (the ACP examples) builds this adapter
                # with no features= and expects contacts to just work, so
                # gating them would silently drop band_list_contacts et al.
                # with no warning (SUPPORTED_CAPABILITIES already covers
                # CONTACTS, so the base class's unsupported-capability warning
                # never fires either way).
                capabilities=self.features.capabilities | {Capability.CONTACTS},
            )
        )
        definitions = filter_tool_schemas(
            definitions,
            self.features,
            get_name=lambda definition: definition.name,
            get_category=lambda definition: get_band_tool_category(definition.name),
        )
        # Resembles OpenCodeAdapter's equivalent vocabulary block but isn't
        # extracted into a shared helper: the two sets serve different
        # consumers (opencode's gates auto-approve/permission matching; this
        # one gates narration canonicalization and includes the legacy alias
        # below) and no longer share the same gating rule either.
        names = frozenset(
            {definition.name for definition in definitions}
            | {get_custom_tool_name(model) for model, _fn in self._custom_tools}
            # The legacy band-mcp <=1.3.1 message-send spelling (band_send_message
            # is already covered via iter_tool_definitions). Without it, an
            # external band-mcp's MCP-prefixed legacy call
            # (band-create_agent_chat_message) would canonicalize to nothing and
            # narrate under the raw prefixed name (turn_effect would still
            # resolve its effect).
            | {LEGACY_SEND_MESSAGE_TOOL}
        )
        return definitions, names

    def _build_runtime(self, room: ACPRoom, generation: int) -> ACPRuntime:
        """The process and connection for one residency of ``room``."""
        return ACPRuntime(
            command=_resolve_launcher(self._spawn_command(room.workspace)),
            env=self._spawn_env(room.room_id),
            cwd=self._spawn_cwd(room.workspace),
            auth_method=self.config.auth_method,
            client_factory=partial(self._runtime_client_factory, room, generation),
            spawn_process=spawn_agent_process,
            client_capabilities=self._client_capabilities,
            use_unstable_protocol=self.config.use_unstable_protocol,
        )

    def _spawn_command(self, workspace: str | None) -> list[str]:
        """The argv to launch the ACP agent subprocess with, for this room's workspace."""
        del workspace
        return list(self.config.command)

    def _spawn_env(self, room_id: str) -> dict[str, str] | None:
        """The configured env over the backend's credentials, or ``None``.

        A backend whose agent keeps state per process environment overrides
        this to give each room its own.
        """
        del room_id
        env = {**self._credential_env(), **(self.config.env or {})}
        return env or None

    def _credential_env(self) -> dict[str, str]:
        """Environment a backend derives from its credential settings."""
        return {}

    def _spawn_cwd(self, workspace: str | None) -> str | None:
        """The subprocess-level cwd to launch the ACP agent with, for this room's workspace."""
        return workspace

    def _runtime_client_factory(
        self, room: ACPRoom, generation: int
    ) -> ACPCollectingClient:
        return BandACPClient(
            profile=self._client_profile(room, generation),
            canonicalize_tool_name=self._canonical_tool_name,
        )

    def _client_profile(
        self, room: ACPRoom, generation: int
    ) -> ACPClientProfile | None:
        """The extension profile for one residency's client."""
        del room, generation
        return self._profile

    async def on_started(self, agent_name: str, agent_description: str) -> None:
        # Agent.start() reuses this instance after cleanup_all(); a stop is
        # terminal for its owner and MCP server, so only a start reopens them.
        if self._retention.stopping:
            await self.cleanup_all()
        self._retention = self._retention.renewed()
        await self._mcp.reopen()
        await super().on_started(agent_name, agent_description)

    def _room(self, room_id: str) -> ACPRoom:
        """The room's holder, registered with the residency owner on first use."""
        room = self._rooms.get(room_id)
        if room is not None:
            return room
        self._retention.require_admission()
        with self._workspaces.claiming(room_id) as workspace:
            room = ACPRoom(room_id=room_id, workspace=workspace)
            room.retained = self._retention.register(
                room_id,
                acquire=partial(self._acquire_room, room),
                release=partial(self._release_room, room),
                dispose=partial(self._dispose_room, room),
            )
        self._rooms[room_id] = room
        return room

    async def _acquire_room(self, room: ACPRoom, generation: int, resume: bool) -> None:
        """Start the room's process; a deliberate wake also restores its
        session exactly.

        The runtime is held before its first await, so a failed or abandoned
        start leaves it for the owner's recovery to close.
        """
        # Unreachable while the owner keeps its contract: it acquires only after
        # a confirmed release. Guards against replacing an unclosed process.
        if room.runtime is not None:
            raise RuntimeError(
                f"Room {room.room_id}'s previous ACP process is not confirmed closed"
            )
        runtime = room.runtime = self._build_runtime(room, generation)
        await runtime.start()
        room.retained.observe(
            ProviderActivity.UNKNOWN,
            generation=generation,
            reason=self.config.retention_unavailable_reason,
        )
        if resume and (session := room.session) is not None:
            await self._restore_retained_session(room, runtime, session)

    async def _release_room(self, room: ACPRoom, cause: ReleaseCause) -> ReleaseOutcome:
        """Close the room's process and keep its session identity."""
        await asyncio.gather(*room.session_closes, return_exceptions=True)
        await self.backend_turns.settled(room.room_id)
        if (runtime := room.runtime) is not None:
            await runtime.stop()
            room.runtime = None
        if (session := room.session) is not None:
            session.live = False
            self._discard_route(session.route)
        return ReleaseOutcome.RELEASED

    async def _dispose_room(self, room: ACPRoom) -> None:
        """Erase the room's session and workspace after its final release."""
        if room.session is not None:
            self._discard_route(room.session.route)
        room.session = None
        self._workspaces.release(room.room_id)
        if self._rooms.get(room.room_id) is room:
            del self._rooms[room.room_id]
        self.backend_turns.confirm_disposed(room.room_id)

    @asynccontextmanager
    async def _using_room(
        self, room: ACPRoom, tools: AgentToolsProtocol
    ) -> AsyncIterator[ACPRuntime]:
        """Reserve the room, lease it, and yield its process.

        The reservation serializes the room's prompts from session setup to
        their actual end. ``tools`` report a process that is not ready.
        """
        room.retained.require_admission()
        room.session_waiters += 1
        try:
            async with room.reservation, AsyncExitStack() as lease:
                try:
                    await lease.enter_async_context(room.retained.use())
                except TimeoutError as error:
                    await self._report_not_ready(room, tools, error)
                    raise
                if room.runtime is None:
                    raise RuntimeError(f"Room {room.room_id} has no ACP process")
                yield room.runtime
        finally:
            room.session_waiters -= 1
            setup = room.session_setup
            if not room.session_waiters and room.setup_observer is not None:
                room.setup_observer.abandon()
            if (
                not room.session_waiters
                and not room.retained.closing
                and setup is not None
                and not setup.done()
                and setup is not room.abandoned_setup
            ):
                # A setup already settling its own cancellation is abandoned
                # too: the callback's timeout may clear that request later.
                room.abandoned_setup = setup
                if not setup.cancelling():
                    setup.cancel()

    @staticmethod
    async def _report_not_ready(
        room: ACPRoom, tools: AgentToolsProtocol, error: TimeoutError
    ) -> None:
        """Fail the turn by name: the room's process did not start or stop
        within the owner's bound, and recovery owns what is left of it. The
        turn's own error log carries the traceback."""
        logger.warning("Room %s: ACP agent process not ready: %s", room.room_id, error)
        await tools.send_failure(
            AgentFailure(ACP_FAILURE_PROVIDER, PROCESS_NOT_READY_ERROR)
        )

    async def on_turn(
        self,
        messages: Sequence[PlatformMessage],
        tools: AgentToolsProtocol,
        history: ACPClientSessionState,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> None:
        room = self._room(room_id)

        async def prompt_room() -> None:
            async with self._using_room(room, tools) as runtime:
                await self._prompt_room(
                    room,
                    runtime,
                    messages,
                    tools,
                    history,
                    participants_msg,
                    is_session_bootstrap=is_session_bootstrap,
                )

        async with room.updates.owing(contacts_msg):
            # Park on an in-flight cancel before the unconfirmed/unavailable check so
            # a successor turn waits for the previous stop send the way settled does.
            await self.backend_turns.settled(room_id)
            await self.backend_turns.require_admission(room_id, tools)
            await room.retained.start_owned(prompt_room)

    async def _prompt_room(
        self,
        room: ACPRoom,
        runtime: ACPRuntime,
        messages: Sequence[PlatformMessage],
        tools: AgentToolsProtocol,
        history: ACPClientSessionState,
        participants_msg: str | None,
        *,
        is_session_bootstrap: bool,
        retry_new_session_timeout: bool = False,
    ) -> None:
        """Prompt the room's session under the caller's lease; a failure that
        leaves the process unusable requests its recovery."""
        room_id, generation = room.room_id, room.generation
        try:
            session_id = await self._get_or_create_session(
                room,
                runtime,
                history if is_session_bootstrap else None,
            )
        except ACPConfigError as error:
            # An unanswered set may have left a dead connection; only a fresh
            # process lets the next turn retry.
            if isinstance(error, ACPConfigUnreachableError):
                room.retained.recover(generation=generation, reason=str(error))
            await self._report_config_error(tools, error)
            return
        except Exception as error:
            if retry_new_session_timeout and isinstance(error, ACPNewSessionTimeout):
                room.retained.recover(generation=generation, reason=str(error))
                logger.warning(
                    "ACP session/new timed out (room=%s, generation=%s); "
                    "retrying after process recovery",
                    room_id,
                    generation,
                )
                raise
            await self._fail_turn(room, generation, tools, error)
            raise
        runtime.reset_session(session_id)

        # A just-created session holds no remote context (a restored one does),
        # so seed it with the Band room's transcript. On bootstrap the converter
        # carried it; a session minted later (the previous process was torn down
        # mid-run) re-fetches it.
        session = self._live_room_session(room)
        await self._record_retirement(room, tools)
        replay: list[str] | None = None
        if session.seed.replay_due and is_session_bootstrap:
            replay = history.replay_messages
        elif session.seed.replay_due:
            replay = await self._fetch_replay(tools, room_id=room_id, messages=messages)
            # Answered without it, the room gets another fresh session next turn.
            session.seed.carried = replay is not None
        participants_msg = seeding_roster(
            session.seed,
            tools,
            participants_msg,
            is_session_bootstrap=is_session_bootstrap,
        )

        prompt_text = self._build_prompt_text(
            room_id=room_id,
            session=session,
            messages=messages,
            replay=replay,
            participants_msg=participants_msg,
            contacts_msg=room.updates.carry(),
        )

        # The emitter posts the turn's events live, in the order the ACP stream
        # delivers them (see RoomTurnEmitter), so narration stays interleaved with
        # the permission pair and any in-room tool post. On failure it drops
        # the text it holds and the error is handled below.
        accepted = True
        backend_turn = ACPTurn(runtime, session_id, room, generation)
        try:
            async with RoomTurnEmitter(
                tools,
                emit=self.features.emit,
                # Injected Band tools record their own effects in process.
                records_tool_effects=not self.config.inject_band_tools,
                activity_name=self._activity_tool_name,
            ) as emitter:
                self._install_turn_handlers(backend_turn, emitter=emitter)
                turn_deadline = asyncio.timeout(self.config.turn_timeout_s)
                async with self.backend_turns.running(
                    room_id, backend_turn, generation=generation
                ):
                    try:
                        async with turn_deadline:
                            with self._serving(backend_turn, session, tools):
                                stop_reason = await self._run_prompt(
                                    backend_turn,
                                    prompt_text=prompt_text,
                                    sink=emitter,
                                )
                            if stop_reason == REFUSAL_STOP:
                                logger.warning(
                                    "Room %s: ACP agent refused the prompt",
                                    room_id,
                                )
                                emitter.refused()
                            elif stop_reason != CANCELLED_STOP:
                                session.seed.confirm()
                                if not session.seed.replay_due:
                                    room.updates.settle()
                    except RequestError as error:
                        if is_session_busy(error):
                            raise InputNotAccepted("ACP session is busy") from error
                        raise
                    except TimeoutError:
                        if not turn_deadline.expired():
                            raise
                        await self._await_shielded(
                            asyncio.create_task(
                                self._handle_turn_timeout(
                                    room,
                                    generation=generation,
                                    session_id=session_id,
                                    tools=tools,
                                )
                            )
                        )
                        raise ACPTurnTimeoutError(
                            f"ACP turn timed out after {self.config.turn_timeout_s}s"
                        ) from None
        except DeliveryFailedError as e:
            # The turn's reply is what failed to post -- Band-side delivery,
            # never an ACP provider failure, so the connection stays up.
            reraise_delivery_cause(e)
        except InputNotAccepted:
            # The agent took none of the prompt; its session awaits the seed.
            accepted = False
            raise
        except ACPTurnTimeoutError:
            raise
        except Exception as error:
            await self._fail_turn(room, generation, tools, error)
            raise
        finally:
            if accepted:
                self._settle_session(backend_turn, session)
        if room.session is not session:
            return
        await ACP_CLIENT_RESUME_RECORD.post(
            tools,
            room_id=room_id,
            seed=session.seed,
            session=session_id,
        )

    @final
    @contextmanager
    def _serving(
        self, turn: ACPTurn, session: RoomSession, tools: AgentToolsProtocol
    ) -> Iterator[None]:
        """Serve the session's Band tool calls for ``turn``'s prompt only, and
        note whether that prompt was cancelled."""
        route = session.route
        if route is not None:
            route.binding = PromptBinding(
                origin=ToolOrigin(
                    room_id=turn.room.room_id,
                    generation=turn.generation,
                    session_id=turn.session_id,
                    prompt_id=uuid4().hex,
                ),
                turn=turn,
                tools=tools,
            )
        try:
            yield
        except asyncio.CancelledError:
            turn.cancelled = True
            raise
        finally:
            if not self.backend_turns.is_active(turn.room.room_id, turn):
                turn.cancelled = True
            if route is not None:
                route.binding = None

    def _settle_session(self, turn: ACPTurn, session: RoomSession) -> None:
        """Drop the session of an accepted prompt that was cancelled, or that
        did not complete a fresh session's seed.

        A cancelled prompt's delayed calls and approvals still name its
        session, so the room's next prompt must not share it. Applies on every
        accepted prompt's exit, including cancellation during timeout recovery
        or stream flushing.
        """
        if turn.room.session is not session:
            return
        if turn.cancelled:
            reason = SessionCloseReason.CANCELLED
        elif session.seed.replay_due:
            reason = SessionCloseReason.UNSEEDED
        else:
            return
        self._retire_session(turn.room, turn.runtime, session, reason=reason)

    @staticmethod
    async def _fail_turn(
        room: ACPRoom,
        generation: int,
        tools: AgentToolsProtocol,
        error: Exception,
    ) -> None:
        """Report an agent failure and retire the residency it left unusable."""
        logger.exception(
            "ACP agent error (room=%s, generation=%s); recovering its process",
            room.room_id,
            generation,
        )
        room.retained.recover(generation=generation, reason=f"ACP agent error: {error}")
        await tools.send_failure(_to_agent_failure(error))

    @staticmethod
    def _live_room_session(room: ACPRoom) -> RoomSession:
        session = room.live_record
        if session is None:
            raise RuntimeError(f"Room {room.room_id} has no live ACP session")
        return session

    async def _handle_turn_timeout(
        self,
        room: ACPRoom,
        *,
        generation: int,
        session_id: str,
        tools: AgentToolsProtocol,
    ) -> None:
        """Cancel and report a prompt that exceeded the adapter timeout; its
        process is recovered once the turn unwinds."""
        logger.error(
            "ACP turn timed out after %ss (room=%s, session=%s)",
            self.config.turn_timeout_s,
            room.room_id,
            session_id,
        )
        await self.backend_turns.stop(room.room_id)
        room.retained.recover(generation=generation, reason="ACP turn timed out")
        await tools.send_failure(
            AgentFailure(
                ACP_FAILURE_PROVIDER,
                f"ACP agent response timed out after {self.config.turn_timeout_s}s",
                FAILURE_CODE_TIMEOUT,
            )
        )

    @staticmethod
    async def _await_shielded(task: asyncio.Task[None]) -> None:
        """Wait for ``task`` through outer cancels without cancelling it."""
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            raise

    async def _run_prompt(
        self, turn: ACPTurn, *, prompt_text: str, sink: RoomTurnEmitter
    ) -> StopReason:
        """Run the turn's prompt and record whether the agent answered it."""
        try:
            stop_reason = await turn.runtime.prompt_turn(
                session_id=turn.session_id, prompt_text=prompt_text, sink=sink
            )
            turn.prompt_answered = True
            turn.cancelled = turn.cancelled or stop_reason == CANCELLED_STOP
            return stop_reason
        finally:
            turn.prompt_ended = True
            if turn.cancel_attempted:
                self._resolve_stop(turn)

    async def _cancel_agent_turn(self, turn: ACPTurn) -> None:
        """Send ``session/cancel`` for this room's prompt, then settle its stop.

        The cancel is only a request. An unsent or unanswered one, including
        one this wait abandons, leaves the process under recovery.
        """
        sent = False
        try:
            await turn.runtime.cancel_turn(turn.session_id)
            sent = True
        except asyncio.CancelledError:
            # Stop budget abandoned this wait after the notification may already
            # have been sent; treat as a failed cancel so recovery owns the room.
            turn.cancel_attempted = True
            self._resolve_stop(turn, cancel_failed=True)
            raise
        except Exception:
            logger.exception(
                "ACP turn cancellation failed (session=%s)", turn.session_id
            )
        finally:
            if not turn.cancel_attempted:
                turn.cancel_attempted = True
                self._resolve_stop(turn, cancel_failed=not sent)

    def _resolve_stop(self, turn: ACPTurn, *, cancel_failed: bool = False) -> None:
        """Confirm the stop once the agent answered the prompt, or recover the
        process once nothing more can answer it.

        A cancel that is sent while the prompt's wait is still open waits for
        that wait's end; the turn deadline bounds it. A backend whose answer
        does not prove its work ended recovers as soon as the cancel is tried.
        """
        if turn.stop_resolved:
            return
        confirming = self.PROMPT_ANSWER_CONFIRMS_STOP
        if confirming and turn.prompt_answered:
            turn.stop_resolved = True
            self.backend_turns.confirm_stopped(turn.room.room_id, turn)
        elif cancel_failed or turn.prompt_ended or not confirming:
            turn.stop_resolved = True
            self._recover_stopped_turn(turn)

    def _recover_stopped_turn(self, turn: ACPTurn) -> None:
        """Keep the room blocked until the process the turn ran on is released.

        Bound to the turn's own residency, so a stop that outlives it never
        retires a successor.
        """
        self.backend_turns.recovering(
            turn.room.room_id,
            turn,
            turn.room.retained,
            generation=turn.generation,
        )

    @final
    def _install_turn_handlers(
        self, turn: ACPTurn, *, emitter: RoomTurnEmitter
    ) -> None:
        """Answer the prompt's approval requests, whichever handler a preset
        builds, only while that prompt runs."""
        room_id, session_id = turn.room.room_id, turn.session_id
        turn.runtime.set_permission_handler(
            session_id,
            self._while_prompting(
                turn,
                self._make_permission_handler(emitter, room_id),
                narrator="narrate_permission",
                refuse=self._refused_permission,
            ),
        )
        elicitation_handler = self._make_elicitation_handler(
            emitter, room_id, session_id
        )
        if elicitation_handler is not None:
            turn.runtime.set_elicitation_handler(
                session_id,
                self._while_prompting(
                    turn,
                    elicitation_handler,
                    narrator="narrate_elicitation",
                    refuse=_refused_elicitation,
                ),
            )

    @final
    def _while_prompting(
        self,
        turn: ACPTurn,
        handler: Callable[..., Awaitable[Any]],
        *,
        narrator: str,
        refuse: Callable[[Mapping[str, Any]], Any],
    ) -> Callable[..., Awaitable[Any]]:
        """Answer ``refuse(request)`` for a request, or a decision, that
        ``turn`` no longer owns, posting nothing about it.

        ``handler`` may wait on a human, and its ``narrator`` argument waits
        on the session's stream, so ownership is checked again after each.
        """

        async def guarded(**request: Any) -> Any:
            if not self._prompt_is_live(turn):
                return refuse(request)
            # Indexed, so a renamed narrator fails rather than goes unguarded.
            request[narrator] = partial(
                self._narrate_while_live, turn, request[narrator]
            )
            decision = await handler(**request)
            if self._prompt_is_live(turn):
                return decision
            logger.info(
                "Room %s: dropped an approval decision that outlived its prompt "
                "in ACP session %s",
                turn.room.room_id,
                turn.session_id,
            )
            return refuse(request)

        return guarded

    def _refused_permission(self, request: Mapping[str, Any]) -> dict[str, object]:
        """The answer to a permission request whose prompt no longer runs."""
        del request
        return cancel_permission()

    async def _narrate_while_live(
        self,
        turn: ACPTurn,
        narrate: Callable[[Awaitable[None]], Awaitable[None]],
        action: Awaitable[None],
    ) -> None:
        async def post() -> None:
            if self._prompt_is_live(turn):
                await action
            elif inspect.iscoroutine(action):
                action.close()

        await narrate(post())

    @final
    def _prompt_is_live(self, turn: ACPTurn) -> bool:
        """Whether ``turn`` still runs, with no stop asked, on its process."""
        room = turn.room
        return room.retained.may_finish(
            turn.generation
        ) and self.backend_turns.is_active(room.room_id, turn)

    def _make_elicitation_handler(
        self,
        emitter: RoomTurnEmitter,
        room_id: str,
        session_id: str,
    ) -> ElicitationHandler | None:
        del emitter, room_id, session_id
        return None

    def _make_permission_handler(
        self,
        emitter: RoomTurnEmitter,
        room_id: str,
    ) -> PermissionHandler:
        async def handler(
            options: object,
            session_id: str,
            tool_call: object,
            narrate_permission: PermissionNarrator | None = None,
            **kwargs: object,
        ) -> dict[str, object]:
            del kwargs
            call = ACPToolCall.from_acp(
                tool_call, canonicalize=self._canonical_tool_name
            )

            if self._permission_is_manual():
                emitter.retain_manual_request()
            option_id = await self._resolve_permission_option(
                call=call,
                options=options,
                room_id=room_id,
                session_id=session_id,
            )

            logger.info(
                "Permission request: %s",
                "selected" if option_id is not None else "cancelled",
            )

            if option_id is not None:
                return allow_permission(option_id)

            await self._narrate_cancelled_permission(
                call=call,
                session_id=session_id,
                emitter=emitter,
                narrate=narrate_permission,
            )
            return cancel_permission()

        return handler

    @staticmethod
    async def _narrate_cancelled_permission(
        *,
        call: ACPToolCall,
        session_id: str,
        emitter: RoomTurnEmitter,
        narrate: PermissionNarrator | ElicitationNarrator | None,
    ) -> None:
        """Post a cancelled-permission narration, serialized under the caller's
        session narrator when one is given (permission and elicitation share
        this shape; only the wire response each caller returns differs)."""
        narration = emitter.open_permission(
            call=call,
            session_id=session_id,
            outcome="cancelled",
        )
        if narrate is None:
            await narration
        else:
            await narrate(narration)

    def _permission_is_manual(self) -> bool:
        return self._resolve_permission is not None

    async def _resolve_permission_option(
        self,
        *,
        call: ACPToolCall,
        options: object,
        room_id: str,
        session_id: str,
    ) -> str | None:
        """Return a validated permission choice, or cancel the request."""
        if self._resolve_permission is None:
            return select_allow_option_id(options)

        offered = self._permission_options(options)
        option_id = await self._resolve_permission(
            ACPPermissionRequest(
                room_id=room_id,
                session_id=session_id,
                tool_call=call,
                options=offered,
            )
        )
        if option_id is None:
            return None
        if not isinstance(option_id, str):
            raise ValueError("ACP permission resolver must return an option id or None")
        if option_id not in self._permission_option_ids(offered):
            raise ValueError(
                f'ACP permission resolver selected unavailable option "{option_id}".'
            )
        return option_id

    @staticmethod
    def _permission_options(options: object) -> tuple[PermissionOptionValue, ...]:
        """Return recognized ACP permission choices without fabricating any."""
        if not isinstance(options, (list, tuple)):
            return ()
        return tuple(
            option
            for option in options
            if isinstance(option, (PermissionOption, Mapping))
        )

    @staticmethod
    def _permission_option_ids(options: tuple[PermissionOptionValue, ...]) -> set[str]:
        """The wire option ids a resolver may select."""
        return set(permission_option_ids(options))

    def _build_system_context(self, room_id: str) -> str:
        agent_name = self.agent_name or "Agent"
        agent_desc = self.agent_description or "An AI assistant"

        system_prompt = render_system_prompt(
            agent_name=agent_name,
            agent_description=agent_desc,
            custom_section=self.config.custom_section,
            include_base_instructions=False,
            features=self.features,
        )

        # Injected Band tools are bound to this room by their endpoint; only
        # an external Band MCP server still takes the room as an argument.
        room_line, room_hint = "", ""
        if not self.config.inject_band_tools:
            room_line = f"Current {CHAT_ID_FIELD_NAME}: {room_id}\n"
            room_hint = (
                f" When a tool needs the current room, use the Current "
                f"{CHAT_ID_FIELD_NAME} value above."
            )
        room_context = (
            f"\n## Room Context\n"
            f"You are connected to Band using the Band tools.\n"
            f"{COMMUNICATION_INSTRUCTIONS}\n\n"
            f"{TURN_COMPLETION_GUIDANCE}\n"
            f"\n"
            f"{room_line}"
            f"{SENDER_METADATA_INSTRUCTION}\n"
            f"\n"
            f"Use each MCP tool's schema for its argument names.{room_hint}\n"
        )

        return f"{SYSTEM_CONTEXT_HEADER}\n{system_prompt}\n{room_context}"

    def _build_local_mcp_server_config(
        self, backend: BandMCPBackend, transport: BandMCPTransport, route_key: str
    ) -> LocalMcpServerConfig:
        url = backend.endpoint(transport, route_key)
        # Sent over the ACP stdio connection, never the agent's argv or env.
        headers = [
            HttpHeader(name=name, value=value)
            for name, value in backend.headers.items()
        ]
        match transport:
            case BandMCPTransport.SSE:
                return SseMcpServer(
                    type="sse", name=BAND_MCP_SERVER_NAME, url=url, headers=headers
                )
            case BandMCPTransport.HTTP:
                return HttpMcpServer(
                    type="http", name=BAND_MCP_SERVER_NAME, url=url, headers=headers
                )

    def _canonical_tool_name(self, name: str) -> str:
        """Strip an MCP server prefix off one of our own tools.

        Mirrors the opencode adapter: only a name that reveals a tool this
        adapter registered is rewritten; anything else passes through.
        """
        return canonicalize_mcp_tool_name(name, self._own_tool_names)

    def _activity_tool_name(self, call: ACPToolActivity) -> str | None:
        """Report only an identity from this adapter's Band registration."""
        if (
            self.config.inject_band_tools
            and not call.mcp_metadata_rejected
            and call.mcp_server == BAND_MCP_SERVER_NAME
            and call.mcp_tool in self._own_tool_names
        ):
            return None
        return UNKNOWN_ACTIVITY_TOOL_NAME

    @final
    def _mcp_settings(self) -> BandMCPBackendSettings:
        return BandMCPBackendSettings(
            tool_definitions=self._tool_definitions,
            get_tools=self._admitted_tools,
            additional_tools=self._custom_tools,
            room_bound=True,
        )

    @final
    def _admitted_tools(self, route_key: str) -> AgentToolsProtocol | None:
        """The tools of the prompt that owns a call arriving on ``route_key``.

        ``None`` refuses the call: its route is unknown or retired, no prompt
        runs on it, or the provider check did not accept it. The decision is
        made once, synchronously, and names the tools the call keeps.
        """
        route = self._routes.get(route_key)
        binding = None if route is None else route.binding
        if route is None or binding is None or not self._owns_route(binding, route):
            return None
        try:
            accepted = self._accept_tool_origin(binding.origin)
        except Exception as error:  # noqa: BLE001 -- an unprovable origin is refused, never served
            # The error may quote the provider's evidence; name only its type.
            logger.warning(
                "Refusing a Band tool call in room %s: its origin check failed (%s)",
                binding.origin.room_id,
                type(error).__name__,
            )
            return None
        if accepted is not True:
            logger.warning(
                "Refusing a Band tool call in room %s: its origin was not accepted",
                binding.origin.room_id,
            )
            return None
        return binding.tools

    @final
    def _owns_route(self, binding: PromptBinding, route: ToolRoute) -> bool:
        """Whether the bound prompt still runs in the session committed to
        ``route``, judged against the live lifecycle."""
        origin, room = binding.origin, binding.turn.room
        session = room.live_record
        return (
            self._rooms.get(origin.room_id) is room
            and session is not None
            and session.route is route
            and session.session_id == origin.session_id
            and self._prompt_is_live(binding.turn)
        )

    def _accept_tool_origin(self, origin: ToolOrigin) -> bool:
        """Whether the provider's own evidence agrees that ``origin`` sent the
        call now being admitted.

        Override it only to be stricter: compare trusted state with the
        request's evidence (``band.integrations.mcp.request``). It runs after
        every base check passed, must not wait, and anything but ``True``,
        an exception included, refuses the call.
        """
        del origin
        return True

    @staticmethod
    async def _record_retirement(room: ACPRoom, tools: AgentToolsProtocol) -> None:
        """Tell the room's history its recorded session was replaced, so a restart
        does not restore it without the input its replacement received."""
        if (retired := room.unrecorded_retirement) is None:
            return
        if await send_event_safe(
            tools,
            ACP_CLIENT_RESUME_RECORD.label,
            MessageType.TASK,
            metadata=retirement_metadata(room.room_id, retired),
            log_label=f"ACP session retirement for room {room.room_id}",
        ):
            room.unrecorded_retirement = None

    def _discard_route(self, route: ToolRoute | None) -> None:
        """Refuse every later call on ``route``; other routes are unaffected."""
        if route is not None:
            route.binding = None
            self._routes.pop(route.key, None)

    def _retire_session(
        self,
        room: ACPRoom,
        runtime: ACPRuntime,
        session: RoomSession,
        *,
        reason: SessionCloseReason,
    ) -> None:
        """Forget the room's session for good and close it in the background.

        The room's next turn creates and seeds a fresh session. A process
        under recovery goes down with its sessions, so only one that stays up
        is asked to close this one.
        """
        logger.info(
            "Replacing ACP session %s for room %s (%s)",
            session.session_id,
            room.room_id,
            reason,
        )
        room.session = None
        room.retired_sessions.add(session.session_id)
        if not session.seed.replay_due:
            room.unrecorded_retirement = session.session_id
        self._discard_route(session.route)
        runtime.reset_session(session.session_id)
        if room.runtime is runtime and room.retained.has_authority(room.generation):
            self._close_session_later(room, runtime, session.session_id, reason=reason)

    async def _get_or_start_band_mcp_server(
        self, route_key: str, transport: BandMCPTransport
    ) -> LocalMcpServerConfig:
        backend = await self._mcp.ensure()
        return self._build_local_mcp_server_config(backend, transport, route_key)

    async def _get_or_create_session(
        self,
        room: ACPRoom,
        runtime: ACPRuntime,
        history: ACPClientSessionState | None,
    ) -> str:
        """The room's live session id, restored or created when it has none.

        A live session is reused only while it dials the room's current Band
        MCP URL; a stale one is retired for a fresh session. A session kept
        from a recovered process, or one persisted in bootstrap ``history``,
        is reloaded when the agent still has it. A fresh session holds no
        conversation context; the caller owes it a transcript replay.
        """
        self._require_current_runtime(room, runtime)
        if (session := room.live_record) is not None:
            if await self._dials_current_server(room, runtime, session):
                return session.session_id
            # A fresh session rather than ``session/load`` with new MCP
            # servers: how an agent treats reloading a session that is still
            # live is undefined. The new session is seeded with the transcript.
            history = None
            self._retire_session(
                room, runtime, session, reason=SessionCloseReason.STALE_BAND_MCP_URL
            )
        setup = room.session_setup
        if setup is not None and (setup is room.abandoned_setup or setup.cancelling()):
            # A callback may still be settling an abandoned setup. Its lease
            # holds the process, and no successor resolves beside it.
            await self._await_setup(room, setup)
            if room.abandoned_setup is setup:
                room.abandoned_setup = None
            self._require_current_runtime(room, runtime)
            # A setup that was only settling its own cancellation may still
            # have published a session for the waiters it kept serving.
            joined = room.live_record
            if joined is not None and await self._dials_current_server(
                room, runtime, joined
            ):
                return joined.session_id
            setup = None
        if setup is None or setup.done():
            if room.setup_observer is not None:
                room.setup_observer.abandon()
            setup = room.retained.start_owned(
                partial(self._initialize_session, room, runtime, history)
            )
            room.session_setup = setup
            room.setup_observer = SessionSetupObserver(setup)
        await self._await_setup(room, setup)
        observer = room.setup_observer
        assert observer is not None and observer.task is setup
        return observer.consume()

    async def _dials_current_server(
        self, room: ACPRoom, runtime: ACPRuntime, session: RoomSession
    ) -> bool:
        """Whether ``session`` still dials the Band MCP server now running."""
        if (route := session.route) is None:
            return True
        current = await self._get_or_start_band_mcp_server(
            route.key, runtime.agent_mcp_transport
        )
        self._require_current_runtime(room, runtime)
        return session.band_url == current.url

    async def _await_setup(self, room: ACPRoom, setup: asyncio.Task[str]) -> None:
        """Wait for the room's session setup within ``transition_timeout_s``.

        The setup stays owned by the room after an expired wait. Distinguish a
        pending native creation request from a resolver, restore or config wait.
        """
        try:
            await room.retained.wait_owned(
                setup, timeout=self.config.retention.transition_timeout_s
            )
        except TimeoutError as error:
            if room.new_session_request is setup:
                raise ACPNewSessionTimeout(str(error)) from error
            raise

    def _require_current_runtime(
        self, room: ACPRoom, runtime: ACPRuntime, *, finishing: bool = False
    ) -> None:
        if (
            self._rooms.get(room.room_id) is not room
            or room.runtime is not runtime
            or runtime.closed
            or not (
                room.retained.may_finish(room.generation)
                if finishing
                else room.retained.has_authority(room.generation)
            )
            or _setup_interrupted(room)
        ):
            raise asyncio.CancelledError

    async def _initialize_session(
        self,
        room: ACPRoom,
        runtime: ACPRuntime,
        history: ACPClientSessionState | None,
    ) -> str:
        # The setup has its own lease: losing a waiter must not close the
        # process under another waiter or an abandoned callback's settlement.
        async with room.retained.use():
            self._require_current_runtime(room, runtime)
            mcp = await self._session_mcp_servers(runtime)
            try:
                self._require_current_runtime(room, runtime)
                mcp = await self._with_resolved_mcp_servers(room, runtime, mcp)
                self._require_current_runtime(room, runtime)
                session = room.session
                restored = None
                if (restore_id := self._restorable_id(room, history)) is not None:
                    restored = await self._restore_session(
                        room, runtime, restore_id, mcp, retained=session is not None
                    )
                    if restored is None:
                        # The agent was told this route for a session it lost.
                        mcp = await self._with_fresh_route(runtime, mcp)
                initialized = restored or await self._create_session(room, runtime, mcp)
                self._require_current_runtime(room, runtime, finishing=True)
            except BaseException:
                self._discard_route(mcp.route)
                raise
            room.session = initialized
            return initialized.session_id

    @staticmethod
    def _restorable_id(
        room: ACPRoom, history: ACPClientSessionState | None
    ) -> str | None:
        """The room's kept session, or the one its history names unless the
        room has retired it."""
        if room.session is not None:
            return room.session.session_id
        if history is None:
            return None
        recorded = history.room_to_session.get(room.room_id)
        return None if recorded in room.retired_sessions else recorded

    async def _restore_session(
        self,
        room: ACPRoom,
        runtime: ACPRuntime,
        session_id: str,
        mcp: SessionMcpServers,
        *,
        retained: bool,
    ) -> RoomSession | None:
        """Reload and configure ``session_id``, or ``None`` when the agent
        has no such session.

        Only an explicit missing-session answer (or no ``loadSession``
        support) yields ``None``. A load the agent left unanswered or refused
        otherwise may still complete on this process, so no replacement is
        created beside it: the process is recovered and the error raised.

        A refused remembered selection reverts, so only this turn fails. A
        ``retained`` id is still the room's and stays its identity through
        that refusal, and its process is recovered: the session is loaded
        there, and loading it again on the same process is undefined. A
        bootstrap candidate is closed instead.
        """
        generation = room.generation
        try:
            loaded = await runtime.load_session_response(
                cwd=room.workspace,
                session_id=session_id,
                mcp_servers=mcp.servers,
            )
        except BaseException as error:
            # Cancelled or unanswered, the load may still finish on this process.
            room.retained.recover(
                generation=generation,
                reason=f"ACP session {session_id} did not load: {error!r}",
            )
            raise
        if loaded is None:
            logger.info(
                "ACP session %s is unavailable for room %s; using a new session",
                session_id,
                room.room_id,
            )
            return None

        try:
            await self._configure_session(runtime, room.room_id, session_id)
            self._require_setup_result(room, finishing=True)
        except BaseException as error:
            if retained:
                room.retained.recover(
                    generation=generation,
                    reason=f"Reloaded ACP session {session_id} is unconfigured: {error!r}",
                )
            else:
                await self._close_session(
                    runtime, session_id, reason=SessionCloseReason.UNCONFIGURED
                )
            raise
        logger.debug("Loaded ACP session mapping: %s -> %s", room.room_id, session_id)
        return RoomSession(
            session_id=session_id,
            band_url=mcp.band_url,
            route=mcp.route,
            seed=SessionSeed(restored=True),
        )

    async def _restore_retained_session(
        self, room: ACPRoom, runtime: ACPRuntime, session: RoomSession
    ) -> None:
        """Wake the room's retained session on a new process, exactly.

        The load gets fresh MCP servers and cwd and the acknowledged selection
        is reapplied against the new connection's catalog. A refusal raises
        and keeps both the session identity and the selection; it never falls
        back to a new session or a transcript replay.
        """
        mcp = await self._session_mcp_servers(runtime)
        try:
            mcp = await self._with_resolved_mcp_servers(room, runtime, mcp)
            self._require_setup_result(room)
            await runtime.restore_session_response(
                cwd=room.workspace,
                session_id=session.session_id,
                mcp_servers=mcp.servers,
            )
            await self._configure_session(
                runtime, room.room_id, session.session_id, keep_refused_selection=True
            )
            self._require_setup_result(room, finishing=True)
        except BaseException:
            self._discard_route(mcp.route)
            raise
        session.band_url, session.route = mcp.band_url, mcp.route
        session.live = True

    async def _create_session(
        self, room: ACPRoom, runtime: ACPRuntime, mcp: SessionMcpServers
    ) -> RoomSession:
        """Create and configure a session for one room."""
        async with self._fresh_session(room, runtime, mcp.servers) as session:
            await self._configure_session(runtime, room.room_id, session.session_id)
            self._require_setup_result(room, finishing=True)

        logger.info(
            "Created ACP session %s for room %s (mcp_servers=%d)",
            session.session_id,
            room.room_id,
            len(mcp.servers),
        )
        return RoomSession(
            session_id=session.session_id, band_url=mcp.band_url, route=mcp.route
        )

    @asynccontextmanager
    async def _fresh_session(
        self,
        room: ACPRoom,
        runtime: ACPRuntime,
        mcp_servers: list[object],
    ) -> AsyncIterator[NewSessionResponse]:
        """Yield a new session, closing it unless initialization completes."""
        room.new_session_request = asyncio.current_task()
        logger.debug("Requesting ACP session/new for room %s", room.room_id)
        try:
            session = await runtime.create_session_response(
                cwd=room.workspace,
                mcp_servers=mcp_servers,
            )
        finally:
            room.new_session_request = None
        logger.debug("Received ACP session/new response for room %s", room.room_id)
        try:
            yield session
        except asyncio.CancelledError:
            self._close_session_later(
                room,
                runtime,
                session.session_id,
                reason=SessionCloseReason.UNCONFIGURED,
            )
            raise
        except BaseException:
            await self._close_session(
                runtime, session.session_id, reason=SessionCloseReason.UNCONFIGURED
            )
            raise

    async def _close_session(
        self, runtime: ACPRuntime, session_id: str, *, reason: SessionCloseReason
    ) -> None:
        """Best-effort close of a session no room will use again.

        The close stays owned when the wait budget expires; cancelling it would
        not prove the agent dropped the session.
        """
        try:
            await await_owned_result(
                runtime.close_session(session_id),
                timeout=SESSION_CLOSE_TIMEOUT_SECONDS,
                label=f"ACP session {session_id} close",
            )
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except TimeoutError:
            logger.warning(
                "Timed out closing ACP session %s (%s) after %s seconds",
                session_id,
                reason,
                SESSION_CLOSE_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.warning(
                "Could not close ACP session %s (%s)",
                session_id,
                reason,
                exc_info=True,
            )

    def _close_session_later(
        self,
        room: ACPRoom,
        runtime: ACPRuntime,
        session_id: str,
        *,
        reason: SessionCloseReason,
    ) -> None:
        """Close a retired session without delaying its caller; the room's
        release waits for it before closing the process."""
        task = spawn_owned(
            self._close_session(runtime, session_id, reason=reason),
            label=f"ACP session {session_id} close",
        )
        room.session_closes.add(task)
        task.add_done_callback(room.session_closes.discard)

    async def _session_mcp_servers(self, runtime: ACPRuntime) -> SessionMcpServers:
        """The MCP configuration for one attempt to create or load a session."""
        return await self._with_fresh_route(
            runtime, SessionMcpServers(external=tuple(self.config.mcp_servers))
        )

    async def _with_fresh_route(
        self, runtime: ACPRuntime, mcp: SessionMcpServers
    ) -> SessionMcpServers:
        """``mcp`` with its Band server on a new route, the old one refused."""
        self._discard_route(mcp.route)
        if not self.config.inject_band_tools:
            return mcp
        route = ToolRoute()
        band = await self._get_or_start_band_mcp_server(
            route.key, runtime.agent_mcp_transport
        )
        self._routes[route.key] = route
        return replace(mcp, band=band, route=route)

    @staticmethod
    def _require_setup_result(room: ACPRoom, *, finishing: bool = False) -> None:
        # MCP resolution cannot start a new scope after teardown. Configuration
        # already accepted on a resident scope may finish while its lease holds.
        refused = room.retained.closing and not (
            finishing and room.retained.may_finish(room.generation)
        )
        if refused or _setup_interrupted(room):
            raise asyncio.CancelledError

    async def _with_resolved_mcp_servers(
        self, room: ACPRoom, runtime: ACPRuntime, mcp: SessionMcpServers
    ) -> SessionMcpServers:
        resolver = self._resolve_mcp_servers
        if resolver is None:
            return mcp
        resolved = await resolver(room.workspace)
        self._require_setup_result(room)
        if isinstance(resolved, str | bytes) or not isinstance(resolved, Sequence):
            raise TypeError("resolve_mcp_servers must return a sequence of MCP servers")
        reserved = {BAND_MCP_SERVER_NAME}
        external: list[object] = []
        for value in resolved:
            server = self._resolved_mcp_server(runtime, value, reserved)
            reserved.add(server.name)
            # A restore and its new-session fallback share this snapshot even
            # when the callback's owner mutates its original nested values.
            external.append(server.model_copy(deep=True))
        configured_band = [
            server
            for server in self.config.mcp_servers
            if getattr(server, "name", None) == BAND_MCP_SERVER_NAME
        ]
        return replace(mcp, external=(*external, *configured_band))

    @staticmethod
    def _resolved_mcp_server(
        runtime: ACPRuntime, server: object, reserved: set[str]
    ) -> ResolvedMcpServer:
        match server:
            case McpServerStdio():
                transport, supported = "stdio", True
            case HttpMcpServer():
                transport, supported = "http", runtime.agent_mcp_http
            case SseMcpServer():
                transport, supported = "sse", runtime.agent_mcp_sse
            case AcpMcpServer():
                raise ACPMcpServerResolutionError(
                    f"MCP server {server.name!r}: resolve_mcp_servers does not "
                    "accept the acp transport"
                )
            case _:
                raise TypeError(
                    "resolve_mcp_servers returned a "
                    f"{type(server).__name__}, not an MCP server descriptor"
                )
        # Descriptor values can contain credentials; diagnostics disclose
        # only the server's name and the refused transport.
        if not supported:
            raise ACPMcpServerResolutionError(
                f"MCP server {server.name!r}: the ACP agent does not advertise "
                f"{transport} MCP servers"
            )
        if server.name in reserved:
            raise ACPMcpServerResolutionError(
                f"MCP server {server.name!r} ({transport}) duplicates a server "
                "name already in this session"
            )
        return server

    async def _configure_session(
        self,
        runtime: ACPRuntime,
        room_id: str,
        session_id: str,
        *,
        keep_refused_selection: bool = False,
    ) -> None:
        """Apply caller-selected values from the session's live ACP catalog.

        ``keep_refused_selection`` keeps a room's switched selection when the
        session refuses it, for a wake that must restore it rather than revert.
        """
        selection = self._room_selection(room_id)
        if not selection.is_empty:
            if keep_refused_selection:
                await self._apply_model_selection(runtime, session_id, selection)
            else:
                await self._apply_room_selection(
                    runtime, room_id, session_id, selection
                )
        elif self._resolve_session_config is not None:
            await self._apply_resolved_config(
                resolver=self._resolve_session_config,
                room_id=room_id,
                session_id=session_id,
                runtime=runtime,
            )

    async def _apply_room_selection(
        self,
        runtime: ACPRuntime,
        room_id: str,
        session_id: str,
        selection: ModelSelection,
    ) -> None:
        try:
            await self._apply_model_selection(runtime, session_id, selection)
        except ACPConfigUnreachableError:
            raise
        except ACPConfigError:
            # A remembered switch the agent no longer accepts must fail this
            # turn only; later sessions go back to the configured selection.
            if self._room_selections.pop(room_id, None) is not None:
                logger.warning(
                    "Room %s's switched model was refused; reverting to %s",
                    room_id,
                    self.model_selection,
                )
            raise

    async def _apply_model_selection(
        self, runtime: ACPRuntime, session_id: str, selection: ModelSelection
    ) -> None:
        await apply_model_selection(
            session_id=session_id,
            catalog=partial(runtime.config_options, session_id),
            selection=selection,
            locate=self.locate_model_options,
            set_option=_config_setter(runtime),
        )

    async def _apply_resolved_config(
        self,
        *,
        resolver: SessionConfigResolver,
        room_id: str,
        session_id: str,
        runtime: ACPRuntime,
    ) -> None:
        """Apply what the caller's ``resolve_session_config`` selects."""
        catalog = runtime.config_options(session_id)
        try:
            selections = await resolver(
                ACPConfigRequest(
                    room_id=room_id,
                    session_id=session_id,
                    config_options=catalog,
                )
            )
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as error:
            raise ACPConfigError(
                session_id=session_id,
                option_id=RESOLVER_CONFIG_OPTION_ID,
                selected_value="",
                message=f"ACP session configuration resolver failed: {error}",
            ) from error
        if selections is None:
            return

        await apply_session_config_selections(
            session_id=session_id,
            config_options=catalog,
            selections=selections,
            set_option=_config_setter(runtime),
        )

    async def _report_config_error(
        self,
        tools: AgentToolsProtocol,
        error: ACPConfigError,
    ) -> None:
        logger.warning(
            "%s%s (session %s, option %s, value %s)",
            CONFIG_FAILURE_PREFIX,
            error,
            error.session_id,
            error.option_id,
            error.selected_value,
        )
        await tools.send_failure(
            AgentFailure(
                ACP_FAILURE_PROVIDER,
                f"{CONFIG_FAILURE_PREFIX}{error}",
                "acp_session_config",
                {
                    "session_id": error.session_id,
                    "option_id": error.option_id,
                    "selected_value": error.selected_value,
                },
            )
        )

    def _system_update_sections(
        self, participants_msg: str | None, contacts_msg: str | None
    ) -> list[str]:
        """Roster/contacts updates as ``[System]`` blocks.

        They arrive only on change (the runtime marks them sent), so inject
        them on whichever turn carries them — mirrors codex and opencode.
        """
        return system_updates(participants_msg, contacts_msg)

    @staticmethod
    def _framed_replay(replay: list[str], live_message: str) -> list[str]:
        """The replay block plus the live message under the nonce'd boundary
        marker the header names (on ordinary turns it needs none)."""
        marker = new_message_marker()
        return [
            HISTORY_REPLAY_HEADER.format(marker=marker) + "\n" + "\n".join(replay),
            f"{marker}\n{live_message}",
        ]

    def _build_prompt_text(
        self,
        *,
        room_id: str,
        session: RoomSession,
        messages: Sequence[PlatformMessage],
        replay: list[str] | None = None,
        participants_msg: str | None = None,
        contacts_msg: str | None = None,
    ) -> str:
        """Add room context, and the transcript replay if one is due, on the
        first prompt sent to an ACP session. The current inputs always come
        last, so the model answers them rather than the replayed history."""
        # Every prompt, not only the first, carries each input's own sender, so
        # in a multi-party room the model always knows who is speaking now and,
        # on replay turns, where the transcript ends and the live inputs begin.
        live_message = format_current_inputs(messages)
        system_updates = self._system_update_sections(participants_msg, contacts_msg)

        if session.seed.seeded:
            return "\n\n".join([*system_updates, live_message])

        sections = [self._build_system_context(room_id), *system_updates]
        if replay:
            sections.extend(self._framed_replay(replay, live_message))
            logger.info(
                "Replaying %d room history lines into new ACP session %s for room %s",
                len(replay),
                session.session_id,
                room_id,
            )
        else:
            sections.append(live_message)
        return "\n\n".join(sections)

    async def on_cleanup(self, room_id: str) -> None:
        """Dispose the room: settle its work, close its process for good, then
        erase its session and workspace.

        Raises:
            CleanupIncompleteError: The disposal outlived the transition
                timeout, or was requested by the room's own work; the room keeps
                its process and a retry joins the same disposal.
        """
        room = self._rooms.get(room_id)
        if room is not None:
            await room.retained.dispose()
        logger.debug("Cleaned up ACP client resources for room %s", room_id)

    async def cleanup_all(self) -> None:
        """Adapter-wide teardown — the hook ``Agent.stop()`` invokes on shutdown.

        Disposes every room, then stops the shared Band MCP server, within one
        ``retention.transition_timeout_s`` budget. Anything unfinished stays
        owned and the next call resumes it. The MCP server stops only after
        every room's process closed. Later turns are refused until
        ``on_started`` serves again.

        Raises:
            CleanupIncompleteError: A room or the MCP server is still closing.
        """
        await self._mcp.close_after(
            self._retention.stop(), retention=self.config.retention
        )
        await self.backend_turns.drain()
        logger.info("ACP client adapter stopped")

    async def stop(self) -> None:
        """Framework teardown only; registered cleanup waits for host stop/shutdown."""
        await self.cleanup_all()

    async def _fetch_replay(
        self,
        tools: AgentToolsProtocol,
        *,
        room_id: str,
        messages: Sequence[PlatformMessage],
    ) -> list[str] | None:
        """The room transcript for a session created off-bootstrap, or ``None``
        when it could not be read.

        The runtime hands history to the adapter only on session bootstrap, so
        a session minted later (the room's process was torn down, or its last
        prompt was cancelled) fetches its own. Entries from the turn's earliest
        input onward are excluded: they are this turn and pending turns of
        their own.
        """
        try:
            raw = await fetch_transcript(tools, room_id=room_id, messages=messages)
        except Exception:
            logger.warning(
                "Room %s: could not fetch history to re-seed the new ACP session",
                room_id,
                exc_info=True,
            )
            return None
        return build_replay_messages(raw)


def _no_live_session(room_id: str) -> BandConfigError:
    return BandConfigError(f"room {room_id} has no live ACP session to switch")


def _session_ended_mid_switch(room_id: str) -> BandConfigError:
    return BandConfigError(f"room {room_id}'s ACP session ended mid-switch")
