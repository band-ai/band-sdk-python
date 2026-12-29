"""Agno adapter using the SimpleAdapter pattern."""

from __future__ import annotations

import json
import logging
import warnings
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar

from agno.media import Image
from agno.tools.function import ToolResult
from typing_extensions import Unpack

from band.converters.agno import AgnoHistoryConverter, AgnoMessages
from band.core.adapterconfig import BaseAdapterConfig
from band.core.exceptions import ProviderRunError
from band.core.protocols import AgentToolsProtocol, generic_provider_failure
from band.core.simple_adapter import BatchInputAdapter
from band.core.tool_filter import filter_tool_schemas
from band.core.types import (
    Capability,
    Emit,
    FeatureKwargs,
    PlatformMessage,
    ToolEventKey,
    TurnUsage,
    distinct_sender_ids,
    ids_of,
)
from band.integrations.agno.activity import RunActivity, observing_run
from band.integrations.agno.context import current_tools
from band.integrations.agno.entrypoints import observe_tool
from band.runtime.activity.toolactivity import end_activity, start_memory_activity
from band.runtime.capabilities import with_hub_room_contacts
from band.runtime.formatters import format_current_inputs
from band.runtime.prompts import SYSTEM_UPDATE_PREFIX, render_system_prompt
from band.runtime.tools import (
    decode_image_blocks,
    get_band_tool_category,
    image_block_placeholder,
    is_image_passthrough_result,
    redact_tool_call_args,
)
from band.runtime.turn import declined_turn_refusal

try:
    from agno.models.message import Message
    from agno.run import RunStatus
    from agno.run.agent import (
        MemoryUpdateCompletedEvent,
        MemoryUpdateStartedEvent,
        RunErrorEvent,
        RunOutput,
        ToolCallCompletedEvent,
        ToolCallStartedEvent,
    )
    from agno.tools import Toolkit
    from agno.tools.function import Function
    from agno.utils.callables import ainvoke_callable_factory, is_callable_factory
except ImportError as e:
    raise ImportError(
        "agno is required for the Agno adapter.\n"
        "Install with: pip install 'band-sdk[agno]'"
    ) from e

if TYPE_CHECKING:
    from agno.agent import Agent as AgnoAgent
    from agno.run.agent import RunOutputEvent

logger = logging.getLogger(__name__)

# Conversation roles to persist across turns. Allowlisting these drops Agno's
# per-run injected messages (system/developer instructions, datetime/state
# context, summaries) so they are not replayed alongside freshly injected ones.
_CONVERSATION_ROLES = frozenset({"user", "assistant", "tool"})


class AgnoRunError(ProviderRunError):
    """An Agno run finished in an error state instead of raising.

    Agno catches exceptions inside ``Agent.arun`` (model/API failures included)
    and reports them as an error-status result rather than propagating. Raising
    here restores the cross-adapter contract: a failed turn must reach the
    runtime so the message is marked failed (and runs again only up to the
    runtime's retry budget), instead of being recorded as a successful turn
    that produced no output.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(RunStatus.error.value, detail)


def _error_summary(detail: str | None) -> str:
    """A bounded, log-safe summary of Agno's swallowed error text."""
    text = (detail or "unknown error").strip() or "unknown error"
    return text if len(text) <= 500 else f"{text[:500]}..."


def _make_band_entrypoint(tool_name: str) -> Callable[..., Awaitable[str | ToolResult]]:
    async def _entrypoint(**kwargs: Any) -> str | ToolResult:
        active = current_tools.get()
        if active is None:
            return f"Error: no active Band context for tool {tool_name}"
        # Agno runs the model's tool loop itself, past a decline.
        if refusal := declined_turn_refusal(active):
            return refusal
        result = await active.execute_tool_call(tool_name, kwargs)
        if is_image_passthrough_result(tool_name, result):
            try:
                images = [
                    Image(content=data, mime_type=mime_type)
                    for data, mime_type in decode_image_blocks(result)
                ]
            except Exception as error:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
                # A malformed or future-extended image block (see
                # is_mcp_content_result's docstring) must degrade to the
                # adapter's usual error string, not raise uncaught out of
                # the tool entrypoint Agno invokes directly.
                return f"Error reading room file: {error}"
            return ToolResult(
                content=image_block_placeholder(len(images)), images=images
            )
        return result if isinstance(result, str) else json.dumps(result, default=str)

    _entrypoint.__name__ = tool_name
    return _entrypoint


@contextmanager
def _bind_room_tools(tools: AgentToolsProtocol) -> Iterator[None]:
    """Bind room tools for one Agno run."""
    token = current_tools.set(tools)
    try:
        yield
    finally:
        current_tools.reset(token)


class AgnoAdapterConfig(BaseAdapterConfig):
    """Settings for :class:`AgnoAdapter`; the Agno agent owns model and prompt."""


class AgnoAdapter(BatchInputAdapter[AgnoMessages]):
    """Bridge a user-built Agno agent to Band.

    "User" throughout this adapter means the SDK integrator who built and
    configured the Agno agent — never a chat end-user (``sender_type`` "User").

    Note on replies: like the other adapters, this one delivers nothing on its
    own — the agent must call ``band_send_message`` to communicate. The base
    prompt states "plain text output is not delivered"; an agent that only
    returns plain text stays silent. It is up to the agent (the LLM) to decide
    whether to respond and whom to address.

    Note on ``Emit.THOUGHTS``: when enabled, the agent's **raw**
    ``reasoning_content`` is posted to the room as a thought event. This can
    surface chain-of-thought and intermediate context, so it is strictly
    opt-in — enable it only when that visibility is intended.
    """

    SUPPORTED_EMIT: ClassVar[frozenset[Emit]] = frozenset(
        {Emit.TOOL_CALLS, Emit.THOUGHTS, Emit.USAGE}
    )
    SUPPORTED_CAPABILITIES: ClassVar[frozenset[Capability]] = frozenset(
        {Capability.MEMORY, Capability.CONTACTS, Capability.TASKS, Capability.FILES}
    )

    def __init__(
        self,
        config: AgnoAdapterConfig | None = None,
        *,
        history_converter: AgnoHistoryConverter | None = None,
        agent: AgnoAgent,
        session_id_factory: Callable[[str], str] = lambda room_id: room_id,
        **features: Unpack[FeatureKwargs],
    ) -> None:
        """Bridge a user-built Agno agent to Band.

        The adapter runs against the ``agent`` instance you pass **directly**.
        At startup it configures that instance for Band -- replacing its
        ``tools`` with a per-run factory, disabling ``cache_callables``, and
        prepending the Band operating contract to ``description``. The adapter
        therefore takes ownership of the agent; do not reuse it elsewhere.

        Args:
            config: Adapter settings; see :class:`AgnoAdapterConfig`.
            agent: A fully configured Agno agent to bridge to Band.
            session_id_factory: Maps a Band ``room_id`` to the Agno
                ``session_id`` used for that room's runs. Defaults to using the
                ``room_id`` itself, so each Band room is an isolated Agno
                session. This **overrides** any ``session_id`` configured on
                the agent. Consequence: Agno DB history previously stored under
                the agent's original ``session_id`` is no longer reused (runs
                are keyed by ``room_id``). To keep a single shared session
                across rooms, pass e.g. ``session_id_factory=lambda _r: "fixed"``.
        """
        super().__init__(
            history_converter=history_converter or AgnoHistoryConverter(),
            **features,
        )
        self.config = config or AgnoAdapterConfig()

        # The caller's agent is used directly. It becomes the runtime agent
        # (self._agent) in on_started, where the agent-dependent Band
        # configuration is applied -- deferring that work out of __init__.
        self._given_agent = agent
        self._agent: AgnoAgent | None = None
        self._session_id_factory = session_id_factory

        # Running per-room transcripts; bootstrap history seeds each room.
        self._message_history: dict[str, list[Message]] = {}
        # Band tools are exposed per-run via a callable-tools factory installed on
        # the shared agent (see _resolve_room_tools), so each room's run offers
        # exactly its own tool set -- no cross-room schema leakage. The user's own
        # tools (those they configured on the agent, captured at startup) are
        # re-included on every run, and may be either a static list or a per-run
        # callable factory.
        self._user_tools: list[Any] | Callable[..., Any] = []
        # Built Functions cached by their only dynamic input (the effective
        # capability set, including the hub-room CONTACTS union), so the
        # schema build runs at most once per distinct set for the process
        # lifetime rather than on every run. Entrypoints route through the
        # _current_tools ContextVar, so the cached list is safe to reuse
        # across rooms.
        self._band_tools_cache: dict[frozenset[Capability], list[Function]] = {}

        # Resolved against the runtime agent in on_started, once it exists.
        self._agno_manages_history = False
        self._activity_runs: dict[str, set[RunActivity]] = {}

    @property
    def agent(self) -> AgnoAgent | None:
        """The Agno agent this adapter runs against, set in on_started."""
        return self._agent

    def _detect_agno_history(self, agent: AgnoAgent) -> bool:
        """Detect whether Agno persists and replays its own history.

        Agno loads prior runs into context only when ``add_history_to_context``
        is set *and* a database is attached (without a ``db`` the feature is
        inert). When it does, Band must not also rehydrate platform history into
        the run input, or the two history sources collide and contaminate the
        model context. Band still keeps its own per-turn transcript store; it
        simply stops feeding it back into the run.
        """
        manages = bool(
            getattr(agent, "add_history_to_context", False)
            and getattr(agent, "db", None) is not None
        )
        if manages:
            warnings.warn(
                "This Agno agent manages its own conversation history "
                "(add_history_to_context=True with a database). Band's history "
                "rehydration is disabled to avoid contaminating the context; "
                "Agno will replay prior turns from its database via session "
                "persistence.",
                UserWarning,
                stacklevel=3,
            )
        return manages

    def _warn_on_memory_collision(self, agent: AgnoAgent) -> None:
        """Warn when Band and Agno memory are both enabled."""
        if Capability.MEMORY not in self.features.capabilities:
            return

        enabled: list[str] = []
        if agent.update_memory_on_run:
            enabled.append("update_memory_on_run")
        if agent.enable_agentic_memory:
            enabled.append("enable_agentic_memory")

        if enabled:
            warnings.warn(
                "Capability.MEMORY exposes Band memory tools to the agent, but "
                f"this Agno agent also manages its own memory ({', '.join(enabled)}). "
                "The two memory systems collide; disable one of them.",
                UserWarning,
                stacklevel=3,
            )

    async def on_started(self, agent_name: str, agent_description: str) -> None:
        """Configure the caller's agent for Band and sync the converter identity.

        The adapter runs against the agent passed at construction. Agent-dependent
        checks and the Band configuration (tool factory, ``description``)
        run here, not in ``__init__``, so they happen once at startup.
        """
        await super().on_started(agent_name, agent_description)

        agent = self._given_agent
        self._agent = agent
        self._agno_manages_history = self._detect_agno_history(agent)
        self._warn_on_memory_collision(agent)

        # Install per-run tool resolution: capture the user's own tools, then
        # replace ``agent.tools`` with our factory so each run offers exactly the
        # active room's tool set (see _resolve_room_tools). Disable Agno's
        # callable-tools cache so the factory runs every turn regardless of
        # session_id; we cache the built Functions ourselves in _band_tools_cache.
        self._capture_user_tools(agent)
        agent.cache_callables = False
        # Agno's `tools` type annotation lists only sync factories, but its
        # resolver (ainvoke_callable_factory) explicitly supports async ones, and
        # the adapter only ever runs via async `arun`.
        agent.tools = self._resolve_room_tools  # type: ignore[assignment]

        # Band guidance is composed purely from static capabilities, so inject it
        # once here -- before any room runs -- rather than lazily on first message.
        self._inject_band_instructions()

        # Converter identity (used to map this agent's own past messages to the
        # assistant role) is synced by SimpleAdapter.on_started above, which
        # calls set_agent_name on any converter that defines it.

        logger.info("Agno adapter started for agent: %s", agent_name)
        logger.debug(
            "Agno adapter features: emit=%s capabilities=%s",
            sorted(e.value for e in self.features.emit),
            sorted(c.value for c in self.features.capabilities),
        )

    async def on_turn(
        self,
        messages: Sequence[PlatformMessage],
        tools: AgentToolsProtocol,
        history: AgnoMessages,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> None:
        """Run the user's Agno agent once over one or more original messages."""
        msg_ids = ", ".join(ids_of(messages))
        logger.info(
            "Room %s msgs %s: handling from senders %s (bootstrap=%s)",
            room_id,
            msg_ids,
            ", ".join(distinct_sender_ids(messages)),
            is_session_bootstrap,
        )

        run_input = self._build_run_input(
            messages,
            history,
            participants_msg,
            contacts_msg,
            is_session_bootstrap=is_session_bootstrap,
            room_id=room_id,
        )
        response = await self._run_agent(
            run_input, tools, room_id=room_id, msg_ids=msg_ids
        )
        if response is None:
            return

        if Emit.THOUGHTS in self.features.emit:
            await self._report_thoughts(
                response, tools, room_id=room_id, msg_ids=msg_ids
            )

        # RunOutput.metrics is aggregated across the run's model calls.
        await self.emit_usage(tools, self._usage_from_response(response))

        self._persist_turn(room_id, response)

    async def on_cleanup(self, room_id: str) -> None:
        """Drop the room's accumulated transcript when the agent leaves."""
        for run in tuple(self._activity_runs.get(room_id, ())):
            await run.close(interrupted=True)
        self._message_history.pop(room_id, None)

    async def cleanup_all(self) -> None:
        for room_id in tuple(self._activity_runs):
            await self.on_cleanup(room_id)

    def _activity_closed(self, room_id: str, run: RunActivity) -> None:
        if (runs := self._activity_runs.get(room_id)) is not None:
            runs.discard(run)
            if not runs:
                del self._activity_runs[room_id]

    @staticmethod
    def _usage_from_response(response: RunOutput) -> TurnUsage:
        """Map an Agno ``RunOutput.metrics`` onto TurnUsage.

        ``metrics`` (a ``RunMetrics``, aggregated across the run's model calls)
        is optional and its token field names line up 1:1 with TurnUsage's, so
        this is a straight ``from_object`` (missing metrics → empty usage).

        Agno exposes a separate ``reasoning_tokens``, but unlike the single-provider
        adapters it is a multi-provider aggregator whose ``output_tokens`` already
        *includes* reasoning for some backends (OpenAI's completion tokens) and
        *excludes* it for others (Gemini's candidates), so no static fold is
        correct for every backend — folding would double-count OpenAI-backed runs.
        Leaving reasoning out (rather than statically folding) mirrors the RAW
        cache convention: don't apply a provider-specific normalization that this
        aggregator can't guarantee. So reasoning is deliberately not folded here.
        """
        return TurnUsage.from_object(
            getattr(response, "metrics", None),
            input="input_tokens",
            output="output_tokens",
            cache_read="cache_read_tokens",
            cache_write="cache_write_tokens",
        )

    def _prior_transcript(
        self,
        history: AgnoMessages,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> list[Message]:
        """Committed prior-turn messages that seed this run, as a fresh list.

        ``_message_history[room_id]`` is the *committed* record of prior turns.
        It is written only at commit points — here (seeding rehydrated platform
        history on bootstrap) and in :meth:`_persist_turn` (after a successful
        run). A *copy* is returned so the caller composes this turn's input
        without mutating the committed transcript; otherwise a failed or
        message-less run would leave the injected system/user messages behind to
        be replayed on the next turn.

        When the Agno agent manages its own history this returns empty — Agno
        replays prior turns from its database.
        """
        if self._agno_manages_history:
            return []
        if is_session_bootstrap:
            self._message_history[room_id] = list(history)
        return list(self._message_history.setdefault(room_id, []))

    def _build_run_input(
        self,
        messages: Sequence[PlatformMessage],
        history: AgnoMessages,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> list[Message]:
        """Compose this turn's Agno input: prior transcript + injected messages.

        Built from a *copy* of the committed transcript (see
        :meth:`_prior_transcript`), so building the input never mutates
        ``_message_history`` and a failed run leaves no injected residue behind.
        """
        run_input = self._prior_transcript(
            history, is_session_bootstrap=is_session_bootstrap, room_id=room_id
        )

        if participants_msg:
            run_input.append(
                Message(
                    role="user", content=f"{SYSTEM_UPDATE_PREFIX}{participants_msg}"
                )
            )
        if contacts_msg:
            run_input.append(
                Message(role="user", content=f"{SYSTEM_UPDATE_PREFIX}{contacts_msg}")
            )
        run_input.append(Message(role="user", content=format_current_inputs(messages)))
        return run_input

    async def _run_agent(
        self,
        messages: list[Message],
        tools: AgentToolsProtocol,
        *,
        room_id: str,
        msg_ids: str,
    ) -> RunOutput | None:
        """Run the Agno agent with the room's tools bound for this call.

        When ``Emit.TOOL_CALLS`` is enabled the run is streamed so tool_call /
        tool_result events are emitted *as each tool runs* (see
        :meth:`_run_streamed`), matching the other adapters' live reporting.
        Otherwise it runs non-streaming, exactly as before.
        """
        try:
            agent = self._agent
            if agent is None:
                raise RuntimeError("AgnoAdapter was used before on_started()")
            session_id = self._session_id_factory(room_id)
            logger.debug(
                "Room %s msgs %s: running Agno agent (%d input messages, session_id=%s)",
                room_id,
                msg_ids,
                len(messages),
                session_id,
            )
            async with observing_run(tools) as activity:
                self._activity_runs.setdefault(room_id, set()).add(activity)
                activity.on_closed(partial(self._activity_closed, room_id, activity))
                with _bind_room_tools(tools):
                    if (
                        Emit.TOOL_CALLS in self.features.emit
                        or agent.update_memory_on_run
                    ):
                        response = await self._run_streamed(
                            agent,
                            messages,
                            tools,
                            session_id=session_id,
                            room_id=room_id,
                            msg_ids=msg_ids,
                        )
                    else:
                        response = await agent.arun(
                            input=messages, session_id=session_id
                        )
            # Agno swallows run exceptions into a normal-looking return value
            # (status=error); surface it so the shared except path below treats
            # the turn as failed rather than as a silent empty reply.
            if response is not None and response.status == RunStatus.error:
                raise AgnoRunError(_error_summary(response.content))
        except Exception as e:
            logger.exception(
                "Room %s msgs %s: error running Agno agent", room_id, msg_ids
            )
            await tools.send_failure(generic_provider_failure("agno", e))
            raise

        if response is None:
            logger.debug(
                "Room %s msgs %s: Agno agent returned no response", room_id, msg_ids
            )
        return response

    async def _run_streamed(
        self,
        agent: AgnoAgent,
        messages: list[Message],
        tools: AgentToolsProtocol,
        *,
        session_id: str,
        room_id: str,
        msg_ids: str,
    ) -> RunOutput | None:
        """Stream the run, emitting tool events live, and return the final output.

        ``stream_events=True`` yields a ``ToolCallStartedEvent`` /
        ``ToolCallCompletedEvent`` for every tool call (user-configured and
        Band), and ``yield_run_output=True`` yields the assembled ``RunOutput``
        last. The ``_current_tools`` binding from :meth:`_run_agent` spans the
        whole iteration, since tools execute as the stream is consumed.
        """
        final: RunOutput | None = None
        memory: dict[str, object] = {}
        try:
            async for item in agent.arun(
                input=messages,
                session_id=session_id,
                stream=True,
                stream_events=True,
                yield_run_output=True,
            ):
                if isinstance(item, MemoryUpdateStartedEvent):
                    if item.run_id is not None and item.run_id not in memory:
                        memory[item.run_id] = token = object()
                        await start_memory_activity(tools, token)
                elif isinstance(item, MemoryUpdateCompletedEvent):
                    if (
                        item.run_id is not None
                        and (token := memory.pop(item.run_id, None)) is not None
                    ):
                        await end_activity(tools, token)
                elif isinstance(item, RunOutput):
                    final = item
                elif isinstance(item, RunErrorEvent):
                    # On a swallowed run error the stream ends with this event and
                    # never yields a final RunOutput — raise instead of returning
                    # None, which would read as a successful turn with no output.
                    raise AgnoRunError(_error_summary(item.content))
                elif Emit.TOOL_CALLS in self.features.emit:
                    await self._emit_stream_event(
                        item, tools, room_id=room_id, msg_ids=msg_ids
                    )
        finally:
            for token in memory.values():
                await end_activity(tools, token)
        return final

    def _persist_turn(self, room_id: str, response: RunOutput) -> None:
        """Persist Agno's transcript, keeping only conversation messages.

        Allowlisting conversation roles drops Agno's per-run injected messages
        (instructions, context, summaries) so they are not replayed alongside
        the freshly injected ones on the next run.
        """
        if response.messages:
            self._message_history[room_id] = [
                m for m in response.messages if m.role in _CONVERSATION_ROLES
            ]

    def _capture_user_tools(self, agent: AgnoAgent) -> None:
        """Capture the user's own tools before installing the room factory.

        Replacing ``agent.tools`` with our per-run factory (see
        :meth:`_resolve_room_tools`) would otherwise drop whatever tools the user
        configured, so we stash them and re-include them on every run. A
        user-supplied *callable* tools factory is kept as-is and resolved per run
        with Agno's own semantics; a static list is copied.
        """
        tools: Any = getattr(agent, "tools", None)
        if tools is None:
            self._user_tools = []
        elif is_callable_factory(tools, excluded_types=(Toolkit, Function)):
            self._user_tools = tools  # a per-run callable factory
        else:
            self._user_tools = list(tools)  # a static list

    async def _resolve_room_tools(self, run_context: Any = None) -> list[Any]:
        """Per-run tool factory: user tools + the active room's Band tools.

        Installed as ``agent.tools`` in :meth:`on_started`. Agno invokes it once
        per run (its own cache disabled) via ``ainvoke_callable_factory`` and
        resolves the result into that run's context rather than mutating shared
        agent state -- so concurrent rooms never see each other's tools. The
        active room is read from the ``_current_tools`` ContextVar bound around
        ``arun`` in :meth:`_run_agent` (the same binding that routes tool
        execution), keeping visibility and execution aligned. Band tools are
        gated per room: the CONTACTS capability or a contact-hub room includes
        the contact tools, so a normal room never sees them even after a hub room
        has run.
        """
        user_tools = await self._resolve_user_tools(run_context)

        active = current_tools.get()
        if active is None:
            # Outside a bound run we cannot know the room; expose only the user's
            # own tools rather than guessing Band tool visibility.
            return user_tools

        effective_capabilities = with_hub_room_contacts(
            self.features.capabilities,
            is_hub_room=active.is_hub_room if active is not None else False,
        )
        band = self._band_tools_cache.get(effective_capabilities)
        if band is None:
            band = self._build_band_tools(active, capabilities=effective_capabilities)
            self._band_tools_cache[effective_capabilities] = band
        return [*(observe_tool(tool) for tool in user_tools), *band]

    async def _resolve_user_tools(self, run_context: Any) -> list[Any]:
        """Resolve the user's own tools for this run.

        A static list is returned as a fresh copy; a user-supplied callable
        factory is invoked with Agno's own signature injection
        (agent/run_context/session_state) and may be sync or async.
        """
        if not callable(self._user_tools):
            return list(self._user_tools)

        resolved = await ainvoke_callable_factory(
            self._user_tools, self._agent, run_context
        )
        return list(resolved) if resolved else []

    def _inject_band_instructions(self) -> None:
        """Prepend the Band operating contract to the runtime agent's ``description``.

        Every other adapter makes :func:`render_system_prompt` the authoritative
        system frame and places the developer's own steering *after* it (its
        "## Developer Instructions" tail). Agno assembles its system message as
        ``description`` -> ``<instructions>`` -> ... -> ``additional_context``, so
        writing the Band block to ``description`` puts it first -- ahead of the
        developer's ``instructions`` -- reproducing that ordering.

        The previous approach appended to ``additional_context``, which lands
        *after* the developer's instructions. That made the anti-injection Security
        rule the most-recent system content, so even a capable model over-applied it
        and refused benign peer requests (e.g. a liveness probe from another
        participant). Prepending (not replacing) preserves any ``description`` the
        developer set. Called once at startup, before any room runs.
        """
        if self._agent is None:
            return

        guidance = self._band_instructions()
        existing = getattr(self._agent, "description", None)
        self._agent.description = f"{guidance}\n\n{existing}" if existing else guidance

    def _band_instructions(self) -> str:
        """Compose the Band identity + guidance gated on enabled capabilities.

        Mirrors the other adapters via :func:`render_system_prompt`: prepends
        "You are {name}, {description}." so the model knows its Band-registered
        identity, then the base instructions and any capability sections. The
        developer's own Agno ``instructions`` are preserved separately — this
        block is written to ``description`` so it frames the agent ahead of them
        (see :meth:`_inject_band_instructions`).
        """
        return render_system_prompt(
            agent_name=self.agent_name or "Agent",
            agent_description=self.agent_description or "An AI assistant",
            features=self.features,
        )

    def _build_band_tools(
        self, tools: AgentToolsProtocol, *, capabilities: frozenset[Capability]
    ) -> list[Function]:
        """Convert Band tool schemas into Agno Functions.

        Honors the AdapterFeatures include/exclude/category filters via
        :func:`filter_tool_schemas`. ``capabilities`` is resolved by the
        caller (declared capabilities unioned with CONTACTS for a contact-hub
        room, mirroring LangGraph) so the built set can be cached on it.
        """
        schemas = tools.get_openai_tool_schemas(capabilities=capabilities)
        schemas = filter_tool_schemas(
            schemas,
            self.features,
            get_name=lambda s: s.get("function", {}).get("name", ""),
            get_category=lambda s: get_band_tool_category(
                s.get("function", {}).get("name", "")
            ),
        )

        band_tools: list[Function] = []
        for schema in schemas:
            fn = schema.get("function", {})
            if name := fn.get("name"):
                band_tools.append(
                    Function(
                        name=name,
                        description=fn.get("description", "") or "",
                        parameters=fn.get("parameters")
                        or {"type": "object", "properties": {}},
                        entrypoint=_make_band_entrypoint(name),
                        skip_entrypoint_processing=True,
                    )
                )
        return band_tools

    @classmethod
    async def _report_thoughts(
        cls,
        response: RunOutput,
        tools: AgentToolsProtocol,
        *,
        room_id: str,
        msg_ids: str,
    ) -> None:
        """Post Agno reasoning as a thought event."""
        reasoning = getattr(response, "reasoning_content", None)
        text = (reasoning or "").strip() if isinstance(reasoning, str) else ""
        if not text:
            return

        logger.info(
            "Room %s msgs %s: reporting reasoning as thought (%d chars)",
            room_id,
            msg_ids,
            len(text),
        )
        try:
            await tools.send_event(content=text, message_type="thought")
        except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
            logger.warning(
                "Room %s msgs %s: failed to report thought: %s", room_id, msg_ids, e
            )

    @classmethod
    async def _emit_stream_event(
        cls,
        item: RunOutputEvent,
        tools: AgentToolsProtocol,
        *,
        room_id: str,
        msg_ids: str,
    ) -> None:
        """Emit a tool_call / tool_result event for one streamed run event.

        Agno yields a started + completed event (each carrying a
        ``ToolExecution``) for every tool call -- user-configured and Band
        alike; all are reported. The completed event carries ``result`` +
        ``tool_call_error``, so exactly one tool_result is emitted per call
        whether it succeeded or failed; all other events (content deltas,
        reasoning, ``ToolCallErrorEvent``) fall through and are ignored.
        """
        if isinstance(item, ToolCallStartedEvent) and (ex := item.tool) is not None:
            await cls._emit_tool_event(
                tools,
                "tool_call",
                {
                    ToolEventKey.NAME: ex.tool_name or "",
                    ToolEventKey.ARGS: redact_tool_call_args(
                        ex.tool_name or "", ex.tool_args or {}
                    ),
                    ToolEventKey.TOOL_CALL_ID: ex.tool_call_id or "",
                },
                room_id=room_id,
                msg_ids=msg_ids,
            )
        elif isinstance(item, ToolCallCompletedEvent) and (ex := item.tool) is not None:
            await cls._emit_tool_event(
                tools,
                "tool_result",
                {
                    ToolEventKey.NAME: ex.tool_name or "",
                    ToolEventKey.OUTPUT: str(ex.result or ""),
                    ToolEventKey.TOOL_CALL_ID: ex.tool_call_id or "",
                    ToolEventKey.IS_ERROR: bool(ex.tool_call_error),
                },
                room_id=room_id,
                msg_ids=msg_ids,
            )

    @staticmethod
    async def _emit_tool_event(
        tools: AgentToolsProtocol,
        message_type: str,
        payload: dict[str, Any],
        *,
        room_id: str,
        msg_ids: str,
    ) -> None:
        """Send one tool event, logging (never raising) on failure."""
        logger.debug("Room %s msgs %s: %s %s", room_id, msg_ids, message_type, payload)
        try:
            await tools.send_event(
                content=json.dumps(payload), message_type=message_type
            )
        except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
            logger.warning(
                "Room %s msgs %s: failed to report %s %s: %s",
                room_id,
                msg_ids,
                message_type,
                payload.get("name"),
                e,
            )
