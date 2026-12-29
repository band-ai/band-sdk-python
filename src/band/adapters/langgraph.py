"""LangGraph adapter."""

from __future__ import annotations

import inspect
import json
import logging
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, ClassVar

from band_sdk_core import AgentFailure
from langchain_core.messages import ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.pregel import Pregel
from pydantic import PositiveInt
from typing_extensions import Unpack

from band.converters.langchain import LangChainHistoryConverter, LangChainMessages
from band.core.adapterconfig import BaseAdapterConfig
from band.core.protocols import GENERIC_PROVIDER_FAILURE_MESSAGE, AgentToolsProtocol
from band.core.simple_adapter import BatchInputAdapter
from band.core.types import (
    Capability,
    Emit,
    FeatureKwargs,
    PlatformMessage,
    ToolEventKey,
    TurnUsage,
    ids_of,
)
from band.integrations.langgraph import langchain_tools
from band.integrations.langgraph.activity import LangChainToolEvent, observe_tool_event
from band.runtime.activity.toolactivity import end_activity
from band.runtime.custom_tools import declared_effect, get_custom_tool_name
from band.runtime.formatters import format_current_inputs
from band.runtime.prompts import SYSTEM_UPDATE_PREFIX, render_system_prompt
from band.runtime.tools import (
    BandTool,
    TurnEffect,
    image_block_placeholder,
    redact_tool_call_args,
    turn_effect,
)

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langgraph.checkpoint.base import BaseCheckpointSaver

logger = logging.getLogger(__name__)


_BOOTSTRAP_TRACKING_WARN_THRESHOLD = 1000


def _redacted_tool_end_output(tool_name: str, data: dict[str, Any]) -> Any:
    """The value a tool_result event reports for one on_tool_end/on_tool_error.

    ``data["output"]`` may be a langchain ``ToolMessage`` whose ``.content``
    is the ``list[ImageContentBlock]`` that ``langchain_tools.py``'s
    ``execute_definition`` builds for ``band_read_room_file``'s image branch
    (a *different* shape than the platform's own MCP content blocks --
    ``mime_type``/``base64`` keys, not ``mimeType``/``data``). That object
    isn't JSON-serializable, so ``json.dumps``'s ``default=str`` would
    otherwise fall back to ``str(ToolMessage(...))``, embedding the full
    base64 payload.
    """
    if data.get("error"):
        return data["error"]
    output = data.get("output", "")
    if tool_name == BandTool.READ_ROOM_FILE:
        content = getattr(output, "content", output)
        if (
            isinstance(content, list)
            and content
            and all(
                isinstance(block, dict) and block.get("type") == "image"
                for block in content
            )
        ):
            return image_block_placeholder(len(content))
    return output


class LangGraphAdapterConfig(BaseAdapterConfig):
    """Settings for :class:`LangGraphAdapter`.

    Attributes:
        prompt_template: Name of the system prompt template to render.
        custom_section: Extra instructions appended to the system prompt.
        recursion_limit: Maximum graph steps LangGraph runs per turn.
        inject_system_prompt: Whether the rendered system prompt is prepended
            on session bootstrap. ``None`` injects it only for the simple
            ``llm=`` pattern, since ``graph=``/``graph_factory=`` callers
            often manage their own system messages.
    """

    prompt_template: str = "default"
    custom_section: str = ""
    recursion_limit: PositiveInt = 50
    inject_system_prompt: bool | None = None


class LangGraphAdapter(BatchInputAdapter[LangChainMessages]):
    """
    LangGraph adapter using SimpleAdapter pattern.

    Two usage patterns:

    1. Simple (recommended for most users):
        adapter = LangGraphAdapter(
            LangGraphAdapterConfig(custom_section="You are a helpful assistant."),
            llm=ChatOpenAI(model="gpt-6-luna"),
            checkpointer=InMemorySaver(),
        )

    2. Advanced (custom graph):
        def graph_factory(tools):
            return create_agent(llm, tools, checkpointer=checkpointer)

        adapter = LangGraphAdapter(graph_factory=graph_factory)

    System prompt:
        The adapter renders a system prompt from ``prompt_template`` /
        ``custom_section`` / agent metadata in :meth:`on_started`. In the
        simple ``llm=`` pattern, it prepends that prompt as the first
        ``("system", ...)`` message on session bootstrap and the LangGraph
        checkpointer carries it forward across turns.

        Advanced ``graph=`` / ``graph_factory=`` callers often manage their
        own system messages, so prompt injection is opt-in there via
        ``LangGraphAdapterConfig(inject_system_prompt=True)``. If enabled, the
        graph should read ``state["messages"]`` (or whatever your state schema
        names them).
        See ``examples/langgraph/09_research_ops_orchestrator.py``.

    Example:
        from langchain_openai import ChatOpenAI
        from langgraph.checkpoint.memory import InMemorySaver

        adapter = LangGraphAdapter(
            llm=ChatOpenAI(model="gpt-6-luna"),
            checkpointer=InMemorySaver(),
        )
        agent = Agent.create(adapter=adapter, agent_id="...", api_key="...")
        await agent.run()
    """

    SUPPORTED_EMIT: ClassVar[frozenset[Emit]] = frozenset({Emit.TOOL_CALLS, Emit.USAGE})
    SUPPORTED_CAPABILITIES: ClassVar[frozenset[Capability]] = frozenset(
        {Capability.MEMORY, Capability.CONTACTS, Capability.TASKS, Capability.FILES}
    )

    def __init__(
        self,
        config: LangGraphAdapterConfig | None = None,
        *,
        history_converter: LangChainHistoryConverter | None = None,
        additional_tools: list[Any] | None = None,
        llm: BaseChatModel | None = None,
        checkpointer: BaseCheckpointSaver | None = None,
        graph_factory: Callable[[list[Any]], Pregel] | None = None,
        graph: Pregel | None = None,
        **features: Unpack[FeatureKwargs],
    ):
        """
        Initialize the LangGraph adapter.

        Args:
            config: Prompt and run settings; see :class:`LangGraphAdapterConfig`.
            history_converter: Optional custom history converter.
            additional_tools: Extra tools, as band ``(InputModel, handler)``
                tuples or ready-made LangChain tools.
            llm: Chat model for the simple pattern; the adapter builds the graph.
            checkpointer: Checkpointer for the simple pattern; defaults to an
                in-memory saver.
            graph_factory: Builds a graph from the Band tools (advanced pattern).
            graph: A prebuilt static graph (advanced pattern).
        """
        super().__init__(
            history_converter=history_converter or LangChainHistoryConverter(),
            **features,
        )
        self.config = config or LangGraphAdapterConfig()

        uses_simple_pattern = (
            llm is not None and graph_factory is None and graph is None
        )

        # Simple pattern: build a graph_factory that delegates to create_agent.
        # We do NOT pass system_prompt= here; the adapter prepends a single
        # ("system", ...) message on bootstrap and the checkpointer carries it
        # forward, matching the pattern used by every other Band adapter.
        if uses_simple_pattern:
            # `langchain` (distinct from `langgraph`) is only needed for this
            # pattern -- a caller who supplies graph_factory=/graph= directly
            # never touches create_agent and shouldn't have to install it.
            from langchain.agents import (  # noqa: PLC0415 -- only needed by the simple llm= pattern below
                create_agent,
            )

            from band.integrations.langgraph.decline import (  # noqa: PLC0415 -- middleware is only used by the langchain-owned simple pattern
                DeclineMiddleware,
            )

            if checkpointer is None:
                checkpointer = InMemorySaver()

            def factory(turn_tools: list[Any]) -> Pregel:
                effects = {tool.name: turn_effect(tool.name) for tool in turn_tools}
                for tool in self.additional_tools:
                    if isinstance(tool, tuple):
                        effects[get_custom_tool_name(tool[0])] = (
                            declared_effect(tool[1]) or TurnEffect.OBSERVE
                        )
                    else:
                        # Native declarations are outside the portable-tool contract.
                        effects[tool.name] = TurnEffect.OBSERVE
                return create_agent(
                    model=llm,
                    tools=turn_tools,
                    checkpointer=checkpointer,
                    middleware=[DeclineMiddleware(effects)],
                )

            graph_factory = factory

        if not graph_factory and not graph:
            raise ValueError(
                "Must provide either llm (simple pattern) or graph_factory/graph (advanced pattern)"
            )

        self.graph_factory = graph_factory
        self._static_graph = graph
        self.additional_tools = additional_tools or []
        inject_system_prompt = self.config.inject_system_prompt
        self._inject_system_prompt = (
            uses_simple_pattern
            if inject_system_prompt is None
            else inject_system_prompt
        )
        self._system_prompt: str = ""
        self._simple_checkpointer = checkpointer
        self._room_checkpointers: dict[str, Any] = {}
        # Track rooms that have already had hydrated history pushed in, so
        # reconnects that re-deliver bootstrap don't duplicate messages on
        # top of the checkpointer's already-stored state.
        self._bootstrapped_rooms: OrderedDict[str, None] = OrderedDict()

    @property
    def judges_turns(self) -> bool:
        """A static ``graph=`` never receives Band tools, so it cannot reply."""
        return self.graph_factory is not None

    def _additional_tools_for_room(self, tools: AgentToolsProtocol) -> list[Any]:
        """The caller's extra tools as LangChain tools for one room turn.

        Portable ``CustomToolDef`` tuples are converted here, per turn, so each
        call records its effect and shows its activity on that room's turn;
        ready-made LangChain tools pass through untouched.
        """
        return [
            langchain_tools.custom_tool_def_to_langchain(tool, tools=tools)
            if isinstance(tool, tuple)
            else tool
            for tool in self.additional_tools
        ]

    async def on_started(self, agent_name: str, agent_description: str) -> None:
        """Render system prompt after agent metadata is fetched."""
        await super().on_started(agent_name, agent_description)
        self._system_prompt = render_system_prompt(
            template=self.config.prompt_template,
            agent_name=agent_name,
            agent_description=agent_description,
            custom_section=self.config.custom_section,
            features=self.features,
        )
        logger.info("LangGraph adapter started for agent: %s", agent_name)

    async def _checkpointer_has_messages(self, checkpointer: Any, room_id: str) -> bool:
        """Best-effort check for existing LangGraph messages in a thread."""
        config = {"configurable": {"thread_id": room_id}}
        for method_name in ("aget_tuple", "get_tuple"):
            method = getattr(checkpointer, method_name, None)
            if not callable(method):
                continue

            try:
                result = method(config)
                if inspect.isawaitable(result):
                    result = await result
            except (KeyError, NotImplementedError, TypeError, ValueError):
                logger.debug(
                    "Checkpointer %s cannot inspect thread %s via %s",
                    type(checkpointer).__name__,
                    room_id,
                    method_name,
                )
                continue
            except Exception:
                logger.debug(
                    "Failed to inspect LangGraph checkpointer thread %s",
                    room_id,
                    exc_info=True,
                )
                continue

            checkpoint = getattr(result, "checkpoint", None)
            if not isinstance(checkpoint, dict):
                continue

            channel_values = checkpoint.get("channel_values")
            if not isinstance(channel_values, dict):
                continue

            messages = channel_values.get("messages")
            if isinstance(messages, list) and messages:
                return True

        return False

    async def on_turn(
        self,
        messages: Sequence[PlatformMessage],
        tools: AgentToolsProtocol,
        history: LangChainMessages,  # Fully typed!
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> None:
        """Run the graph once over one or more original messages."""
        message_ids = ids_of(messages)
        logger.info("[HANDLE] Messages %s in room %s", message_ids, room_id)

        # Usage is reported per model call on the stream; a turn may make several
        # (a tool loop), so sum across every on_chat_model_end into one TurnUsage,
        # emitted on every exit via the finally. Gated outside the loop: the
        # stream yields per-token events, so accumulation there is pure churn
        # when usage emission is off.
        track_usage = Emit.USAGE in self.features.emit
        turn_usage = TurnUsage()
        operations: dict[str, object] = {}
        try:
            lc_tools = langchain_tools.agent_tools_to_langchain(
                tools,
                features=self.features,
            ) + self._additional_tools_for_room(tools)

            # Build or get graph
            if self.graph_factory:
                graph = self.graph_factory(lc_tools)
            else:
                graph = self._static_graph

            if not graph:
                raise RuntimeError("No graph available")

            checkpointer = (
                getattr(graph, "checkpointer", None) or self._simple_checkpointer
            )
            if checkpointer is not None:
                self._room_checkpointers[room_id] = checkpointer

            # Build the graph's input messages
            graph_messages: list[Any] = []

            # Session bootstrap: prepend the rendered system prompt and hydrate
            # platform history exactly once per room. After that, the LangGraph
            # checkpointer carries the system message and prior turns forward and
            # we just append the new user turn.
            should_mark_bootstrapped = False
            if is_session_bootstrap and room_id not in self._bootstrapped_rooms:
                checkpointer_already_has_messages = (
                    checkpointer is not None
                    and await self._checkpointer_has_messages(checkpointer, room_id)
                )
                if not checkpointer_already_has_messages:
                    if self._inject_system_prompt and self._system_prompt:
                        graph_messages.append(("system", self._system_prompt))
                    if history:
                        graph_messages.extend(
                            history
                        )  # Already converted by history_converter
                should_mark_bootstrapped = True

            # Inject metadata updates as user messages with [System]: prefix.
            # Many LLM providers (including Anthropic) require a single system
            # message at the start; additional system messages scattered through
            # the conversation cause errors and kill provider cache savings.
            if participants_msg:
                graph_messages.append(
                    ("user", f"{SYSTEM_UPDATE_PREFIX}{participants_msg}")
                )

            if contacts_msg:
                graph_messages.append(("user", f"{SYSTEM_UPDATE_PREFIX}{contacts_msg}"))

            graph_messages.append(("user", format_current_inputs(messages)))

            graph_input = {"messages": graph_messages}

            async for event in graph.astream_events(
                graph_input,
                config={
                    "configurable": {
                        "thread_id": room_id,
                    },
                    "recursion_limit": self.config.recursion_limit,
                },
                version="v2",
            ):
                if isinstance(event, dict):
                    await observe_tool_event(event, tools, operations)
                await self._handle_stream_event(event, room_id, tools)
                if track_usage:
                    turn_usage = turn_usage + self._usage_from_stream_event(event)

            if should_mark_bootstrapped:
                self._bootstrapped_rooms[room_id] = None
                if len(self._bootstrapped_rooms) > _BOOTSTRAP_TRACKING_WARN_THRESHOLD:
                    oldest_room_id, _ = self._bootstrapped_rooms.popitem(last=False)
                    logger.warning(
                        "Bootstrap tracking reached %d rooms; evicting oldest room %s",
                        _BOOTSTRAP_TRACKING_WARN_THRESHOLD,
                        oldest_room_id,
                    )

            logger.info("[DONE] Messages %s processed successfully", message_ids)

        except Exception:
            logger.exception("Error processing messages %s", message_ids)
            # Keep the user-facing payload generic; the full traceback is in
            # the agent log via logger.exception above. Tool/error internals
            # can include DB strings, paths, and tokens that should not
            # surface in chat -- code/detail stay unset, never populated from
            # the caught exception.
            await tools.send_failure(
                AgentFailure("langgraph", GENERIC_PROVIDER_FAILURE_MESSAGE)
            )
            raise
        finally:
            for token in operations.values():
                await end_activity(tools, token)
            # No-op unless Emit.USAGE is on; best-effort, never raises.
            await self.emit_usage(tools, turn_usage)

    async def _handle_stream_event(
        self,
        event: Any,
        room_id: str,
        tools: AgentToolsProtocol,
    ) -> None:
        """Handle streaming events from LangGraph."""
        if not isinstance(event, dict):
            logger.warning("Ignoring malformed LangGraph stream event: %r", event)
            return

        event_type = event.get("event")

        if event_type == LangChainToolEvent.START:
            if Emit.TOOL_CALLS not in self.features.emit:
                return

            tool_name = event.get("name", "unknown")
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            payload = {
                ToolEventKey.NAME: tool_name,
                ToolEventKey.ARGS: redact_tool_call_args(
                    tool_name, data.get("input", {})
                ),
                ToolEventKey.TOOL_CALL_ID: event.get("run_id", "unknown"),
            }
            logger.info("[STREAM] on_tool_start: %s", tool_name)
            try:
                await tools.send_event(
                    content=json.dumps(payload, default=str),
                    message_type="tool_call",
                )
            except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
                logger.warning("Failed to send tool_call event: %s", e)

        elif event_type in {LangChainToolEvent.END, LangChainToolEvent.ERROR}:
            if Emit.TOOL_CALLS not in self.features.emit:
                return

            tool_name = event.get("name", "unknown")
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            output = data.get("output")
            is_error = (
                event_type == LangChainToolEvent.ERROR
                or bool(data.get("error"))
                or (
                    isinstance(output, ToolMessage)
                    and langchain_tools.failed_result(output)
                )
            )
            payload = {
                ToolEventKey.NAME: tool_name,
                ToolEventKey.OUTPUT: _redacted_tool_end_output(tool_name, data),
                ToolEventKey.TOOL_CALL_ID: event.get("run_id", "unknown"),
                ToolEventKey.IS_ERROR: is_error,
            }
            logger.info("[STREAM] %s: %s", event_type, tool_name)
            try:
                await tools.send_event(
                    content=json.dumps(payload, default=str),
                    message_type="tool_result",
                )
            except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
                logger.warning("Failed to send tool_result event: %s", e)

    @staticmethod
    def _usage_from_stream_event(event: Any) -> TurnUsage:
        """Map a LangChain ``on_chat_model_end`` stream event onto TurnUsage.

        Any other event (or a shape without ``usage_metadata``) contributes an
        empty ``TurnUsage``. LangChain reports cache tokens under
        ``input_token_details`` (``cache_read`` / ``cache_creation``).
        """
        if not isinstance(event, dict) or event.get("event") != "on_chat_model_end":
            return TurnUsage()
        data = event.get("data")
        output = data.get("output") if isinstance(data, dict) else None
        usage_metadata = getattr(output, "usage_metadata", None)
        if usage_metadata is None and isinstance(output, dict):
            usage_metadata = output.get("usage_metadata")
        if not isinstance(usage_metadata, dict):
            return TurnUsage()

        # Cache tokens live one level down under input_token_details; flatten
        # them alongside the top-level counts so it's a single from_mapping.
        details = usage_metadata.get("input_token_details")
        details = details if isinstance(details, dict) else {}
        flat = {
            **usage_metadata,
            "cache_read": details.get("cache_read"),
            "cache_creation": details.get("cache_creation"),
        }
        return TurnUsage.from_mapping(
            flat,
            input="input_tokens",
            output="output_tokens",
            cache_read="cache_read",
            cache_write="cache_creation",
        )

    async def on_cleanup(self, room_id: str) -> None:
        """Clean up process-local LangGraph bookkeeping for a room."""
        self._bootstrapped_rooms.pop(room_id, None)
        self._room_checkpointers.pop(room_id, None)
