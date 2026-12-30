"""Live matrix proving each IMAGE_PASSTHROUGH_SUPPORTED_FRAMEWORK_IDS entry
actually passes an image band_read_room_file result through as real
vision/image content -- not just that the bookkeeping constant lists it.

Each probe drives the framework's real tool-dispatch code path with a fake
tools object whose read_room_file returns the exact MCP-image-content shape
AgentTools.read_room_file produces for a small previewable image, and asserts
the framework's own outgoing tool-result shape is a real image block rather
than a json.dumps'd text blob. Deeper framework-specific coverage (the
non-image degrade-to-text path, error handling, custom-tool interaction)
stays in each framework's own test file -- this matrix exists to answer one
question, uniformly, for every framework that claims support: does a real
image actually get through.

To add a framework here: write a probe, add it to IMAGE_PASSTHROUGH_PROBES,
and add the framework_id to IMAGE_PASSTHROUGH_SUPPORTED_FRAMEWORK_IDS in
test_adapter_conformance.py -- test_probe_registry_matches_supported_framework_ids
fails loudly if the two ever name different frameworks.
"""

from __future__ import annotations

import base64
import importlib.util
from collections.abc import Awaitable, Callable, Iterable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from band.core.protocols import AgentToolsProtocol
from band.core.turn import Turn
from band.core.types import AdapterFeatures, Capability
from band.integrations.mcp import BandMCPTransport
from band.integrations.omp.wire import OmpHostToolCall
from band.runtime.tools import TOOL_DEFINITIONS, TOOL_MODELS, BandTool, ToolCallOutcome
from tests.adapters.copilot_sdk.fakes import (
    FakeCopilotClient,
    FakeCopilotSession,
    ToolSchemaFakeTools,
    make_started_adapter,
    run_message,
)

try:
    import crewai  # noqa: F401

    _CREWAI_AVAILABLE = True
except ImportError:
    _CREWAI_AVAILABLE = False

try:
    import pydantic_ai  # noqa: F401

    _PYDANTIC_AI_AVAILABLE = True
except ImportError:
    _PYDANTIC_AI_AVAILABLE = False

try:
    import nooa  # noqa: F401

    _NOOA_AVAILABLE = True
except ImportError:
    _NOOA_AVAILABLE = False

# crewai and pydantic-ai aren't both installed in every lane's venv (a
# three-way conflict group with parlant -- see `conflicts` in pyproject.toml):
# dev-crewai lacks pydantic-ai, dev-parlant lacks both. These framework_ids
# need a per-lane skip the other probes (all in every lane's `dev` baseline)
# don't.
_SOMETIMES_MISSING: dict[str, bool] = {
    "crewai": _CREWAI_AVAILABLE,
    "crewai_flow": _CREWAI_AVAILABLE,
    "pydantic_ai": _PYDANTIC_AI_AVAILABLE,
    # NOOA supports Python 3.12 and 3.13 on POSIX only.
    "nooa": _NOOA_AVAILABLE,
    "strands": importlib.util.find_spec("strands") is not None,
}

_IMAGE_RESULT: dict[str, Any] = {
    "content": [{"type": "image", "data": "ZmFrZQ==", "mimeType": "image/png"}]
}

# Derived, never re-typed: a probe asserting on a hand-written "ZmFrZQ==" would
# still pass if _IMAGE_RESULT changed underneath it.
_EXPECTED_BASE64: str = _IMAGE_RESULT["content"][0]["data"]
_EXPECTED_MIME_TYPE: str = _IMAGE_RESULT["content"][0]["mimeType"]
_EXPECTED_BYTES: bytes = base64.b64decode(_EXPECTED_BASE64)


def _is_expected_image(data: bytes | str, mime_type: str) -> bool:
    """Whether a framework's outgoing image block carries the probe's image.

    ``data`` arrives in whichever encoding that framework's SDK uses, so a
    probe passes what it found rather than normalising first.
    """
    expected = _EXPECTED_BYTES if isinstance(data, bytes) else _EXPECTED_BASE64
    return data == expected and mime_type == _EXPECTED_MIME_TYPE


def _tool_named(tools: Iterable[Any], name: str) -> Any:
    """The one tool a framework built for ``name``."""
    return next(tool for tool in tools if tool.name == name)


class ReadRoomFileTools:
    """Minimal AgentToolsProtocol double whose read_room_file/execute_tool_call
    always return the fixed image result -- only what each probe's dispatch
    path calls (MCP-based probes call read_room_file; generic-dispatch probes
    like agno call execute_tool_call)."""

    def __init__(self) -> None:
        self.turn = Turn()

    async def read_room_file(self, file_id: str) -> dict[str, Any]:
        del file_id
        return _IMAGE_RESULT

    async def execute_tool_call(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        del tool_name, arguments
        return _IMAGE_RESULT

    async def execute_tool_call_structured(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> ToolCallOutcome:
        assert tool_name == BandTool.READ_ROOM_FILE
        assert arguments == {"file_id": "file-1"}
        return ToolCallOutcome(value=_IMAGE_RESULT, ok=True)


async def _probe_claude_sdk() -> bool:
    """claude_sdk's tools are its room-bound Band MCP backend, dialed over HTTP."""
    from tests.mcpclient import (  # noqa: PLC0415 -- imports mcp, a claude_sdk extra absent from the standard dev-crewai/dev-parlant lane venvs
        backend_session,
        started_backend,
    )

    async with (
        started_backend(
            room_bound=True,
            tool_definitions=[TOOL_DEFINITIONS[BandTool.READ_ROOM_FILE]],
            get_tools={"room-1": ReadRoomFileTools()}.get,
        ) as backend,
        backend_session(backend, BandMCPTransport.HTTP, "room-1") as session,
    ):
        result = await session.call_tool(BandTool.READ_ROOM_FILE, {"file_id": "file-1"})

    blocks = [block.model_dump(exclude_none=True) for block in result.content]
    return not result.isError and {"content": blocks} == _IMAGE_RESULT


async def _probe_anthropic() -> bool:

    from anthropic.types import (  # noqa: PLC0415 -- anthropic extra, absent from the standard dev-crewai/dev-parlant lane venvs
        ToolUseBlock,
    )

    from band.adapters.anthropic import (  # noqa: PLC0415 -- anthropic extra, absent from the standard dev-crewai/dev-parlant lane venvs
        AnthropicAdapter,
    )

    adapter = AnthropicAdapter(emit=())
    tools = MagicMock()
    tools.execute_tool_call_structured = AsyncMock(
        return_value=ToolCallOutcome(value=_IMAGE_RESULT, ok=True)
    )
    response = MagicMock()
    response.content = [
        ToolUseBlock(
            type="tool_use",
            id="tool-1",
            name=BandTool.READ_ROOM_FILE,
            input={"file_id": "file-1"},
        )
    ]

    results, _declined = await adapter._process_tool_calls(response, tools)

    content = results[0]["content"]
    if not isinstance(content, list) or len(content) != 1:
        return False
    block = content[0]
    return block["type"] == "image" and _is_expected_image(
        block["source"]["data"], block["source"]["media_type"]
    )


async def _probe_opencode() -> bool:
    from mcp.shared.memory import (  # noqa: PLC0415 -- opencode extra, absent from the standard dev-crewai/dev-parlant lane venvs
        create_connected_server_and_client_session,
    )

    from band.integrations.mcp.engine import (  # noqa: PLC0415 -- opencode extra, absent from the standard dev-crewai/dev-parlant lane venvs
        EmbeddedResolver,
        EngineSpec,
        build_engine,
        build_tool_registration,
        extend_with_chat_id,
    )

    resolver = EmbeddedResolver(get_tools=lambda _chat_id: ReadRoomFileTools())
    definition = TOOL_DEFINITIONS[BandTool.READ_ROOM_FILE]
    registration = build_tool_registration(
        definition,
        extend_with_chat_id(definition.input_model, None),
        resolver=resolver,
        strip_chat_id=True,
    )
    mcp = build_engine(EngineSpec(name="probe-opencode", tools=(registration,)))

    async with create_connected_server_and_client_session(mcp) as session:
        result = await session.call_tool(
            BandTool.READ_ROOM_FILE, {"chat_id": "room-1", "file_id": "file-1"}
        )

    if result.isError or len(result.content) != 1:
        return False
    block = result.content[0]
    return block.type == "image" and _is_expected_image(block.data, block.mimeType)


async def _probe_gemini() -> bool:

    from google.genai import (  # noqa: PLC0415 -- gemini extra, absent from the standard dev-crewai/dev-parlant lane venvs
        types,
    )

    from band.adapters.gemini import (  # noqa: PLC0415 -- gemini extra, absent from the standard dev-crewai/dev-parlant lane venvs
        GeminiAdapter,
    )

    adapter = GeminiAdapter()
    tools = MagicMock()
    tools.execute_tool_call_structured = AsyncMock(
        return_value=ToolCallOutcome(value=_IMAGE_RESULT, ok=True)
    )
    function_calls = [
        types.FunctionCall(
            name=BandTool.READ_ROOM_FILE, args={"file_id": "file-1"}, id="c1"
        )
    ]

    parts, _declined = await adapter._process_function_calls(function_calls, tools)

    function_response = parts[0].function_response
    if function_response is None or not function_response.parts:
        return False
    inline_data = function_response.parts[0].inline_data
    return inline_data is not None and _is_expected_image(
        inline_data.data, inline_data.mime_type
    )


async def _probe_langgraph() -> bool:

    from band.integrations.langgraph.langchain_tools import (  # noqa: PLC0415 -- langgraph extra, absent from the standard dev-crewai/dev-parlant lane venvs
        agent_tools_to_langchain,
    )

    tools = MagicMock()
    tools.is_hub_room = False
    tools.execute_tool_call = AsyncMock(return_value=_IMAGE_RESULT)
    wrapped = {
        tool.name: tool
        for tool in agent_tools_to_langchain(
            tools,
            features=AdapterFeatures(capabilities=frozenset({Capability.FILES})),
        )
    }

    result = await wrapped[BandTool.READ_ROOM_FILE].ainvoke({"file_id": "file-1"})

    if not isinstance(result, list) or len(result) != 1:
        return False
    block = result[0]
    return block["type"] == "image" and _is_expected_image(
        block["base64"], block["mime_type"]
    )


async def _probe_agno() -> bool:
    from agno.tools.function import (  # noqa: PLC0415 -- agno extra, absent from the standard dev-crewai/dev-parlant lane venvs
        ToolResult,
    )

    from band.adapters.agno import (  # noqa: PLC0415 -- agno extra, absent from the standard dev-crewai/dev-parlant lane venvs
        _bind_room_tools,
        _make_band_entrypoint,
    )

    entry = _make_band_entrypoint(BandTool.READ_ROOM_FILE)
    with _bind_room_tools(ReadRoomFileTools()):
        result = await entry(file_id="file-1")

    if not isinstance(result, ToolResult) or not result.images:
        return False
    image = result.images[0]
    return len(result.images) == 1 and _is_expected_image(
        image.content, image.mime_type
    )


async def _probe_strands() -> bool:
    from band.adapters.strands import (  # noqa: PLC0415 -- strands extra, absent from the standard dev-crewai/dev-parlant lane venvs
        _tool_result,
    )

    tool_use = {"toolUseId": "t1", "name": BandTool.READ_ROOM_FILE, "input": {}}

    result = _tool_result(tool_use, value=_IMAGE_RESULT, ok=True)

    # Strands names the format bare ("png"), not as a mime type.
    expected_format = _EXPECTED_MIME_TYPE.removeprefix("image/")
    return result["content"] == [
        {"image": {"format": expected_format, "source": {"bytes": _EXPECTED_BYTES}}}
    ]


async def _probe_nooa() -> bool:
    from band.adapters.nooa.tools import (  # noqa: PLC0415 -- nooa extra, absent outside Python 3.12-3.13 on POSIX
        RoomToolSpec,
        room_tools_class,
        tool_method,
    )

    async def read(tools: Any, arguments: dict[str, Any]) -> object:
        return _IMAGE_RESULT

    spec = RoomToolSpec(
        BandTool.READ_ROOM_FILE,
        read,
        tool_method(BandTool.READ_ROOM_FILE, TOOL_MODELS[BandTool.READ_ROOM_FILE]),
    )
    room = room_tools_class([spec])(emit_tool_calls=False)
    async with room.bound_to(MagicMock()):
        result = await getattr(room, BandTool.READ_ROOM_FILE)(file_id="f1")

    [image] = result
    return image.modality == "image" and _is_expected_image(
        image._base64_data(), image.media_type
    )


async def _probe_copilot_sdk() -> bool:

    from copilot import (  # noqa: PLC0415 -- copilot_sdk extra, absent from the standard dev-crewai/dev-parlant lane venvs
        ToolInvocation,
        ToolResult,
    )

    results: list[ToolResult] = []

    async def read_file(session: FakeCopilotSession) -> None:
        del session
        handler = adapter._make_tool_handler(adapter._sessions["room-1"].callbacks)
        results.append(
            await handler(
                ToolInvocation(
                    tool_call_id="c1", tool_name=BandTool.READ_ROOM_FILE, arguments={}
                )
            )
        )

    adapter = await make_started_adapter(FakeCopilotClient(turn_events=[read_file]))
    room_tools = ToolSchemaFakeTools()
    room_tools.execute_tool_call_structured = AsyncMock(
        return_value=ToolCallOutcome(value=_IMAGE_RESULT, ok=True)
    )
    await run_message(adapter, room_tools)
    [result] = results

    binary = result.binary_results_for_llm
    if not binary or len(binary) != 1:
        return False
    return binary[0].type == "image" and _is_expected_image(
        binary[0].data, binary[0].mime_type
    )


async def _probe_codex() -> bool:
    from band.adapters.codex.dynamictools import image_content_items  # noqa: PLC0415 -- codex extra, absent from the standard dev-crewai/dev-parlant lane venvs

    content_items = image_content_items(_IMAGE_RESULT)

    data_uri = f"data:{_EXPECTED_MIME_TYPE};base64,{_EXPECTED_BASE64}"
    return content_items == [{"type": "inputImage", "imageUrl": data_uri}]


async def _probe_omp() -> bool:
    from band.adapters.omp import (  # noqa: PLC0415 -- the omp extra is absent from other adapter lanes
        OmpAdapter,
    )

    adapter = OmpAdapter(capabilities={Capability.FILES})
    result = await adapter._execute_tool(
        OmpHostToolCall(
            id="image-request",
            toolCallId="image-call",
            toolName=BandTool.READ_ROOM_FILE,
            arguments={"file_id": "file-1"},
        ),
        cast(AgentToolsProtocol, ReadRoomFileTools()),
    )
    return not result.is_error and any(
        block.type == "image"
        and block.data is not None
        and block.mimeType is not None
        and _is_expected_image(block.data, block.mimeType)
        for block in result.content
    )


async def _probe_pydantic_ai() -> bool:
    from band.adapters.pydantic_ai import (  # noqa: PLC0415 -- pydantic_ai extra, absent from the standard dev-crewai/dev-parlant lane venvs
        PydanticAIAdapter,
        PydanticAIAdapterConfig,
    )

    adapter = PydanticAIAdapter(
        PydanticAIAdapterConfig(model="test"), capabilities=Capability.FILES
    )
    await adapter.on_started(agent_name="Probe", agent_description="probe")
    read_room_file = adapter._agent._function_toolset.tools[BandTool.READ_ROOM_FILE]

    result = await read_room_file.function(
        SimpleNamespace(deps=ReadRoomFileTools(), tool_call_id="probe"),
        file_id="file-1",
    )

    if not isinstance(result, list) or len(result) != 1:
        return False
    binary = result[0]
    return _is_expected_image(binary.data, binary.media_type)


async def _probe_crewai() -> bool:
    from band.integrations.crewai.tools import (  # noqa: PLC0415 -- crewai extra, absent from the standard dev-crewai/dev-parlant lane venvs
        CrewAIToolContext,
        NoopReporter,
        build_band_crewai_tools,
        vision_sentinel,
    )

    context = CrewAIToolContext(room_id="room-1", tools=ReadRoomFileTools())
    tools = build_band_crewai_tools(
        get_context=lambda: context,
        reporter=NoopReporter(),
        capabilities=frozenset({Capability.FILES}),
    )
    read_room_file = _tool_named(tools, BandTool.READ_ROOM_FILE)

    result = read_room_file._run(file_id="file-1")

    return result == vision_sentinel(_IMAGE_RESULT)


IMAGE_PASSTHROUGH_PROBES: dict[str, Callable[[], Awaitable[bool]]] = {
    "claude_sdk": _probe_claude_sdk,
    "anthropic": _probe_anthropic,
    "opencode": _probe_opencode,
    "gemini": _probe_gemini,
    "langgraph": _probe_langgraph,
    "agno": _probe_agno,
    "strands": _probe_strands,
    "nooa": _probe_nooa,
    "copilot_sdk": _probe_copilot_sdk,
    "codex": _probe_codex,
    "omp": _probe_omp,
    "pydantic_ai": _probe_pydantic_ai,
    "crewai": _probe_crewai,
    # crewai_flow shares integrations/crewai/tools.py with crewai -- same probe.
    "crewai_flow": _probe_crewai,
}


def _framework_param(framework_id: str) -> Any:
    available = _SOMETIMES_MISSING.get(framework_id, True)
    return pytest.param(
        framework_id,
        marks=pytest.mark.skipif(
            not available, reason=f"{framework_id} not installed in this venv"
        ),
    )
