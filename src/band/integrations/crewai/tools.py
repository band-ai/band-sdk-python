"""Shared CrewAI BaseTool wrappers for Band platform tools.

Both CrewAIAdapter and CrewAIFlowAdapter consume the same tool builder so that
the platform tool surface stays consistent across adapters and Flow authors who
spawn sub-Crews inside @listen methods get platform tools without copying code.

The builder takes three injectables:
- get_context: callable returning the current room context (room_id + tools).
  Each adapter owns its own ContextVar and supplies its own getter.
- reporter: CrewAIToolReporter implementation. Two ship in this integration:
  EmitToolCallsReporter (gates by Emit.TOOL_CALLS) and NoopReporter.
- capabilities: frozenset[Capability] — controls which tool subset is exposed.

What each tool *does* lives in ``catalog.py``; this module is how one is run
and handed to a crew. It is also the integration's public face: the names in
``__all__`` are re-exported here for both adapters and their tests.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

if TYPE_CHECKING:
    from crewai.tools import BaseTool, ToolFailure

from band.core.exceptions import HOST_CONTROL_ERRORS, BandToolError
from band.core.protocols import AgentToolsProtocol
from band.core.tool_filter import filter_tool_schemas
from band.core.types import AdapterFeatures, Capability
from band.integrations.crewai.catalog import (
    ENVELOPE_ERROR,
    ENVELOPE_STATUS_KEY,
    ENVELOPE_SUCCESS,
    PLATFORM_TOOLS,
    Invocation,
    ToolSpec,
    normalize_mentions_lenient,
    serialize_success_result,
    vision_sentinel,
)
from band.integrations.crewai.reporting import (
    CrewAIToolContext,
    CrewAIToolReporter,
    EmitToolCallsReporter,
    NoopReporter,
    ReplyTracker,
)
from band.integrations.crewai.runtime import run_async
from band.runtime.custom_tools import (
    CustomToolDef,
    declared_effect,
    get_custom_tool_name,
    run_custom_tool,
)
from band.runtime.tools import (
    EVENT_TOOL_NAMES,
    BandTool,
    TurnEffect,
    append_available_mention_handles,
    get_band_tool_category,
    get_tool_description,
    turn_effect,
    withheld_tool_names,
)

logger = logging.getLogger(__name__)


# --- Execution ---


def _execute_tool(
    *,
    tool_name: str,
    coro_factory: Callable[[AgentToolsProtocol], Any],
    get_context: Callable[[], CrewAIToolContext | None],
    reporter: CrewAIToolReporter,
    fallback_loop: asyncio.AbstractEventLoop | None,
    arguments: Mapping[str, Any],
) -> str | ToolFailure:
    """Execute a tool with common error handling and reporting.

    Preserve CrewAI failure identity alongside the model-facing JSON text.
    """
    from crewai.tools import ToolFailure  # noqa: PLC0415 -- optional dependency

    context = get_context()
    if context is None:
        return ToolFailure(
            message=json.dumps(
                {
                    ENVELOPE_STATUS_KEY: ENVELOPE_ERROR,
                    "message": "No room context available - tool called outside message handling",
                }
            ),
            code=None,
        )

    room_id = context.room_id
    tools = context.tools

    if context.reply_tracker is not None:
        context.reply_tracker.any_tool_ran = True

    async def _execute() -> str | ToolFailure:
        try:
            return await coro_factory(tools)
        except HOST_CONTROL_ERRORS:
            raise
        except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
            error_msg = str(e)
            if tool_name == BandTool.SEND_MESSAGE and isinstance(
                e, (ValueError, BandToolError)
            ):
                error_msg = append_available_mention_handles(
                    error_msg,
                    tools.participants,
                    getattr(tools, "agent_id", None),
                )
            logger.error("%s failed in room %s: %s", tool_name, room_id, error_msg)
            if tool_name not in EVENT_TOOL_NAMES:
                await reporter.report_result(tools, tool_name, error_msg, is_error=True)
            return ToolFailure(
                message=json.dumps(
                    {ENVELOPE_STATUS_KEY: ENVELOPE_ERROR, "message": error_msg}
                ),
                code=None,
            )

    execution = (
        _execute()
        if context.tool_turn is None
        else context.tool_turn.run_tool(_execute)
    )
    result = run_async(execution, fallback_loop=fallback_loop)

    if context.reply_tracker is not None:
        _note_successful_post(context.reply_tracker, tool_name, result, arguments)
    return result


def _note_successful_post(
    tracker: ReplyTracker,
    tool_name: str,
    result: str | ToolFailure,
    arguments: Mapping[str, Any],
) -> None:
    """Keep only successful room posts in the next turn's history."""
    if tool_name != BandTool.SEND_MESSAGE or not isinstance(result, str):
        return
    try:
        if json.loads(result).get(ENVELOPE_STATUS_KEY) != ENVELOPE_SUCCESS:
            return
    except (json.JSONDecodeError, AttributeError, TypeError):
        return
    tracker.posts.append(_describe_post(arguments))


def _describe_post(arguments: Mapping[str, Any]) -> str:
    content = arguments.get("content", "")
    if arguments.get("everyone") is True:
        return f"(to everyone) {content}"
    if mentions := " ".join(normalize_mentions_lenient(arguments.get("mentions"))):
        return f"(to {mentions}) {content}"
    return content


# --- Tool factory ---

_no_cache: Any = staticmethod(lambda *_a, **_kw: False)


def _platform_tool(
    spec: ToolSpec,
    *,
    get_context: Callable[[], CrewAIToolContext | None],
    reporter: CrewAIToolReporter,
    fallback_loop: asyncio.AbstractEventLoop | None,
) -> BaseTool:
    """Wrap one ToolSpec as the CrewAI BaseTool instance the crew is handed."""
    from crewai.tools import (  # noqa: PLC0415 -- crewai extra, absent from the standard dev venv
        BaseTool,
    )

    class PlatformTool(BaseTool):
        # str(...): pydantic doesn't validate field defaults (no
        # validate_default here), so an unwrapped BandTool (StrEnum) default
        # would leave tool.name a BandTool instance at runtime, not the str
        # the field is typed as.
        name: str = str(spec.name)
        description: str = get_tool_description(spec.name)
        args_schema: type[BaseModel] = spec.args_schema
        cache_function: Any = _no_cache
        # Otherwise CrewAI re-asks after a decline until its repeat guard fails
        # the run. A call placed after the decline in the same step never runs.
        result_as_answer: bool = turn_effect(spec.name).ends_turn

        def _run(self, *_args: Any, **kwargs: Any) -> Any:
            return _execute_tool(
                tool_name=spec.name,
                coro_factory=lambda tools: spec.invoke(
                    Invocation(tools=tools, reporter=reporter), kwargs
                ),
                get_context=get_context,
                reporter=reporter,
                fallback_loop=fallback_loop,
                arguments=kwargs,
            )

    return PlatformTool()


def _custom_tool(
    definition: CustomToolDef,
    *,
    get_context: Callable[[], CrewAIToolContext | None],
    reporter: CrewAIToolReporter,
    fallback_loop: asyncio.AbstractEventLoop | None,
) -> BaseTool:
    """Wrap one CustomToolDef as a CrewAI BaseTool instance."""
    from crewai.tools import (  # noqa: PLC0415 -- crewai extra, absent from the standard dev venv
        BaseTool,
    )

    input_model, handler = definition
    tool_name = get_custom_tool_name(input_model)

    class CustomCrewAITool(BaseTool):
        name: str = tool_name
        description: str = input_model.__doc__ or f"Execute {tool_name}"
        args_schema: type[BaseModel] = input_model
        cache_function: Any = _no_cache
        result_as_answer: bool = (
            declared_effect(handler) or TurnEffect.OBSERVE
        ).ends_turn

        def _run(self, *_args: Any, **kwargs: Any) -> Any:
            async def execute(tools: AgentToolsProtocol) -> str | ToolFailure:
                from crewai.tools import ToolFailure  # noqa: PLC0415 -- optional dependency

                await reporter.report_call(tools, tool_name, kwargs)
                outcome = await run_custom_tool(definition, kwargs, tools=tools)
                result, failed = outcome.value, not outcome.ok
                await reporter.report_result(tools, tool_name, result, is_error=failed)
                envelope = json.dumps(
                    {
                        ENVELOPE_STATUS_KEY: ENVELOPE_ERROR
                        if failed
                        else ENVELOPE_SUCCESS,
                        "result": result,
                    },
                    default=str,
                )
                return ToolFailure(message=envelope, code=None) if failed else envelope

            return _execute_tool(
                tool_name=tool_name,
                coro_factory=execute,
                get_context=get_context,
                reporter=reporter,
                fallback_loop=fallback_loop,
                arguments=kwargs,
            )

    return CustomCrewAITool()


def _enabled_specs(capabilities: frozenset[Capability]) -> list[ToolSpec]:
    """The platform tools a crew with these capabilities is allowed to see."""
    withheld = withheld_tool_names(capabilities)
    return [spec for spec in PLATFORM_TOOLS if spec.name not in withheld]


def build_band_crewai_tools(
    *,
    get_context: Callable[[], CrewAIToolContext | None],
    reporter: CrewAIToolReporter,
    capabilities: frozenset[Capability] = frozenset(),
    features: AdapterFeatures | None = None,
    custom_tools: list[CustomToolDef] | None = None,
    fallback_loop: asyncio.AbstractEventLoop | None = None,
) -> list[BaseTool]:
    """Build the CrewAI BaseTool instances for the platform tool surface.

    Chat tools are always present; contact, memory and file tools follow their
    capability, and custom tools are appended after the platform ones. The
    returned tools close over ``get_context``, ``reporter`` and
    ``fallback_loop``, so each adapter supplies its own and the wrappers stay
    framework-agnostic.
    """
    active_features = features or AdapterFeatures(capabilities=capabilities)
    selected: list[BaseTool] = [
        _platform_tool(
            spec,
            get_context=get_context,
            reporter=reporter,
            fallback_loop=fallback_loop,
        )
        for spec in _enabled_specs(active_features.capabilities)
    ]

    selected = filter_tool_schemas(
        selected,
        active_features,
        get_name=lambda tool: tool.name,
        get_category=lambda tool: get_band_tool_category(tool.name),
    )

    selected.extend(
        _custom_tool(
            definition,
            get_context=get_context,
            reporter=reporter,
            fallback_loop=fallback_loop,
        )
        for definition in custom_tools or ()
    )
    return selected


__all__ = [
    "CrewAIToolContext",
    "CrewAIToolReporter",
    "EmitToolCallsReporter",
    "NoopReporter",
    "ReplyTracker",
    "build_band_crewai_tools",
    "serialize_success_result",
    "vision_sentinel",
]
