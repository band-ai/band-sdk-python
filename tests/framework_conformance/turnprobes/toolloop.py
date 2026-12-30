"""Turn-outcome probes for the in-process tool-loop adapters; see ``turnprobes``.

Each runs the script through the adapter's own Band tool surface on its
existing scripted model. None of these adapters relay the model's final text.
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import partial
from typing import Any, TypeAlias
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from band.testing.fake_tools import FakeAgentTools
from tests.adapters.hold import Hold
from tests.framework_conformance.turnprobes import (
    ALICE,
    DispatchingFakeTools,
    ToolCall,
    TurnOutcomeProbe,
    TurnScript,
    turn_input,
)
from tests.framework_conformance.turnprobes.turnloop import TurnLoop

#: What the scripted model does next: a Band tool call, or the text ending a turn.
Step: TypeAlias = ToolCall | str
#: Opens a started adapter whose model takes its steps, over every turn, from
#: the given ones in order; a model that runs out ends its turn silently.
OpenAdapter: TypeAlias = Callable[[Iterable[Step]], AbstractAsyncContextManager[Any]]


class Steps(deque[Step]):
    """The model's remaining steps."""

    def take(self) -> Step:
        return self.popleft() if self else ""


async def run_script(
    opened: OpenAdapter, script: TurnScript, tools: FakeAgentTools
) -> None:
    ending = [script.final_text] if script.final_text else []
    async with opened([*script.tool_calls, *ending]) as adapter:
        await adapter.on_event(turn_input(tools))


@asynccontextmanager
async def strands_adapter(steps: Iterable[Step]) -> AsyncIterator[Any]:
    pytest.importorskip("strands")
    from band.adapters.strands import (  # noqa: PLC0415 -- strands extra, absent from some lane venvs
        StrandsAdapter,
    )
    from band.testing import (  # noqa: PLC0415 -- strands extra, absent from some lane venvs
        ScriptedStrandsModel,
        TextTurn,
        ToolTurn,
    )

    turns: list[Any] = [
        ToolTurn(step.name, step.arguments)
        if isinstance(step, ToolCall)
        else TextTurn(step)
        for step in steps
    ]
    adapter = StrandsAdapter(llm=ScriptedStrandsModel(turns))
    await adapter.on_started("Agent", "A test agent")
    yield adapter


async def run_nooa(script: TurnScript, tools: FakeAgentTools) -> None:
    pytest.importorskip("nooa")
    from band.adapters.nooa import (  # noqa: PLC0415 -- nooa extra, absent outside Python 3.12-3.13 on POSIX
        NooaAdapter,
    )
    from band.testing.nooa import (  # noqa: PLC0415 -- nooa extra, absent outside Python 3.12-3.13 on POSIX
        room_agent_class,
        room_call,
        scripted_llm,
    )

    # NOOA returns a typed result rather than text, so final_text has no channel.
    llm = scripted_llm(
        *(room_call(call.name, call.arguments) for call in script.tool_calls)
    )
    adapter = NooaAdapter(agent=room_agent_class(llm))
    await adapter.on_started("Agent", "A test agent")
    await adapter.on_event(turn_input(tools))


@asynccontextmanager
async def pydantic_ai_adapter(steps: Iterable[Step]) -> AsyncIterator[Any]:
    pytest.importorskip("pydantic_ai")
    from pydantic_ai.models.function import (  # noqa: PLC0415 -- pydantic_ai extra, absent from some lane venvs
        AgentInfo,
        DeltaToolCall,
        FunctionModel,
    )

    from band.adapters.pydantic_ai import (  # noqa: PLC0415 -- pydantic_ai extra, absent from some lane venvs
        PydanticAIAdapter,
        PydanticAIAdapterConfig,
    )

    pending = Steps(steps)

    async def stream(
        messages: list[Any], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        step = pending.take()
        if isinstance(step, ToolCall):
            yield {
                0: DeltaToolCall(name=step.name, json_args=json.dumps(step.arguments))
            }
        else:
            yield step

    adapter = PydanticAIAdapter(PydanticAIAdapterConfig(model="test"))
    await adapter.on_started("Agent", "A test agent")
    assert adapter._agent is not None
    with adapter._agent.override(model=FunctionModel(stream_function=stream)):
        yield adapter


@asynccontextmanager
async def agno_adapter(steps: Iterable[Step]) -> AsyncIterator[Any]:
    pytest.importorskip("agno")
    from agno.agent import (  # noqa: PLC0415 -- agno extra, absent from some lane venvs
        Agent,
    )

    from band.adapters.agno import (  # noqa: PLC0415 -- agno extra, absent from some lane venvs
        AgnoAdapter,
    )
    from tests.adapters.agno.helpers import (  # noqa: PLC0415 -- agno extra, absent from some lane venvs
        ScriptedToolModel,
    )

    model = ScriptedToolModel(
        [
            (step.name, step.arguments) if isinstance(step, ToolCall) else step
            for step in steps
        ]
    )
    adapter = AgnoAdapter(agent=Agent(model=model, telemetry=False), emit=())
    await adapter.on_started("Agent", "A test agent")
    yield adapter


class ScriptedGraph:
    """A graph whose run calls the script's Band tools, as an agent graph would."""

    def __init__(self, steps: Steps, turn_tools: list[Any]) -> None:
        self._steps = steps
        self._tools_by_name = {tool.name: tool for tool in turn_tools}

    async def astream_events(
        self, graph_input: dict[str, Any], **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        while isinstance(step := self._steps.take(), ToolCall):
            await self._tools_by_name[step.name].ainvoke(step.arguments)
        return
        yield


@asynccontextmanager
async def langgraph_adapter(steps: Iterable[Step]) -> AsyncIterator[Any]:
    pytest.importorskip("langgraph")
    from band.adapters.langgraph import (  # noqa: PLC0415 -- langgraph extra, absent from some lane venvs
        LangGraphAdapter,
    )

    pending = Steps(steps)
    adapter = LangGraphAdapter(
        graph_factory=lambda turn_tools: ScriptedGraph(pending, turn_tools)
    )
    await adapter.on_started("Agent", "A test agent")
    yield adapter


@asynccontextmanager
async def anthropic_adapter(steps: Iterable[Step]) -> AsyncIterator[Any]:
    pytest.importorskip("anthropic")
    from anthropic.types import (  # noqa: PLC0415 -- anthropic extra, absent from some lane venvs
        Message,
        TextBlock,
        ToolUseBlock,
        Usage,
    )

    from band.adapters.anthropic import (  # noqa: PLC0415 -- anthropic extra, absent from some lane venvs
        AnthropicAdapter,
    )

    def response(content: list[Any], stop_reason: str) -> Message:
        return Message(
            id="msg",
            type="message",
            role="assistant",
            model="scripted",
            content=content,
            stop_reason=stop_reason,
            usage=Usage(input_tokens=0, output_tokens=0),
        )

    pending = Steps(steps)

    async def respond(*args: Any, **kwargs: Any) -> Message:
        del args, kwargs
        step = pending.take()
        if isinstance(step, ToolCall):
            block = ToolUseBlock(
                type="tool_use",
                id=f"tool-{len(pending)}",
                name=step.name,
                input=step.arguments,
            )
            return response([block], "tool_use")
        return response([TextBlock(type="text", text=step)] if step else [], "end_turn")

    adapter = AnthropicAdapter()
    await adapter.on_started("Agent", "A test agent")
    with patch.object(adapter, "_call_anthropic", respond):
        yield adapter


@asynccontextmanager
async def gemini_adapter(steps: Iterable[Step]) -> AsyncIterator[Any]:
    pytest.importorskip("google.genai")
    from google.genai import (  # noqa: PLC0415 -- gemini extra, absent from some lane venvs
        types,
    )

    from band.adapters.gemini import (  # noqa: PLC0415 -- gemini extra, absent from some lane venvs
        GeminiAdapter,
    )

    def response(part: types.Part) -> types.GenerateContentResponse:
        return types.GenerateContentResponse(
            candidates=[
                types.Candidate(content=types.Content(role="model", parts=[part]))
            ]
        )

    pending = Steps(steps)

    async def respond(*args: Any, **kwargs: Any) -> types.GenerateContentResponse:
        del args, kwargs
        step = pending.take()
        return response(
            types.Part.from_function_call(name=step.name, args=step.arguments)
            if isinstance(step, ToolCall)
            else types.Part.from_text(text=step)
        )

    adapter = GeminiAdapter()
    await adapter.on_started("Agent", "A test agent")
    with patch.object(adapter, "_call_gemini", respond):
        yield adapter


@asynccontextmanager
async def google_adk_adapter(steps: Iterable[Step]) -> AsyncIterator[Any]:
    pytest.importorskip("google.adk")
    from band.adapters.google_adk import (  # noqa: PLC0415 -- google_adk extra, absent from some lane venvs
        GoogleADKAdapter,
        _get_tool_bridge_class,
        _require_adk,
    )

    tool_bridge = _get_tool_bridge_class()
    _, _, _, model_class, _ = _require_adk()

    pending = Steps(steps)

    def scripted_runner(turn_tools: Any) -> MagicMock:
        """An ADK runner whose tool loop calls the script through the adapter's
        own tool bridge."""

        async def run_async(**kwargs: Any) -> AsyncIterator[Any]:
            while isinstance(step := pending.take(), ToolCall):
                bridge = tool_bridge(
                    tool_name=step.name,
                    tool_description=step.name,
                    parameters_schema={},
                    tools=turn_tools,
                    custom_tools=[],
                )
                await bridge.run_async(args=step.arguments, tool_context=MagicMock())
            return
            yield

        runner = MagicMock()
        runner.session_service.create_session = AsyncMock()
        runner.run_async = run_async
        runner.close = AsyncMock()
        runner.agent.model = model_class(model=adapter.config.model)
        return runner

    adapter = GoogleADKAdapter()
    await adapter.on_started("Agent", "A test agent")
    with patch.object(adapter, "_create_runner", side_effect=scripted_runner):
        yield adapter


#: The in-process adapters whose scripted model can serve overlapping turns.
TOOL_LOOP_ADAPTERS: dict[str, OpenAdapter] = {
    "agno": agno_adapter,
    "anthropic": anthropic_adapter,
    "gemini": gemini_adapter,
    "google_adk": google_adk_adapter,
    "langgraph": langgraph_adapter,
    "pydantic_ai": pydantic_ai_adapter,
    "strands": strands_adapter,
}

PROVIDER_LOOPS = frozenset({"agno"})

PROBES: dict[str, TurnOutcomeProbe] = {
    **{
        name: TurnOutcomeProbe(
            loop=TurnLoop.PROVIDER if name in PROVIDER_LOOPS else TurnLoop.SDK,
            run=partial(run_script, opened),
        )
        for name, opened in TOOL_LOOP_ADAPTERS.items()
    },
    "nooa": TurnOutcomeProbe(loop=TurnLoop.PROVIDER, run=run_nooa),
}


class RoomTools(DispatchingFakeTools):
    """One room's tools, whose participant lookup waits at ``lookup``."""

    def __init__(self, room_id: str) -> None:
        super().__init__(room_id=room_id, participants=[ALICE])
        self.lookup = Hold()

    async def get_participants(self) -> Any:
        await self.lookup.wait()
        return await super().get_participants()
