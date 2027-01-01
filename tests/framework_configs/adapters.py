"""Adapter configuration registry for parameterized conformance tests.

Each AdapterConfig describes a framework adapter's properties, default values,
custom initialization kwargs, and factory function so that conformance tests can
run identical logic across all registered adapters.
"""

from __future__ import annotations

import functools
import importlib.util
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from band.adapters.claude_sdk import (
    ClaudePermissionMode,
    ClaudeSDKAdapter,
    ClaudeSDKAdapterConfig,
)
from band.adapters.claude_sdk.adapter import (
    _CLAUDE_SDK_AVAILABLE as _HAS_CLAUDE_SDK,
)
from band.adapters.codex import CodexAdapter, CodexAdapterConfig
from band.adapters.copilot_sdk import (
    _COPILOT_SDK_AVAILABLE as _HAS_COPILOT_SDK,
)
from band.adapters.copilot_sdk import (
    CopilotSDKAdapter,
    CopilotSDKAdapterConfig,
)

# Both classes construct with crewai absent; do not fake the package via
# ``sys.modules`` instead — see ``tests/test_module_isolation.py``.
from band.adapters.crewai import CrewAIAdapter, CrewAIAdapterConfig
from band.adapters.crewai_flow import CrewAIFlowAdapter, CrewAIFlowAdapterConfig
from band.adapters.google_adk import GoogleADKAdapter, GoogleADKAdapterConfig
from band.adapters.opencode import OpencodeAdapter, OpencodeAdapterConfig
from band.adapters.parlant import ParlantAdapter, ParlantAdapterConfig
from band.core.types import ALL_CAPABILITIES, AdapterFeatures
from band.integrations.crewai.tools import NoopReporter, build_band_crewai_tools
from tests.framework_configs.sentinel import MISSING, STRICT_CI, MissingSentinel

# Legacy dependencies are intentionally absent from modern dev.
_HAS_STRANDS = importlib.util.find_spec("strands") is not None
_HAS_NOOA = importlib.util.find_spec("nooa") is not None

__all__ = [
    "ADAPTER_CONFIGS",
    "ADAPTER_EXCLUDED_MODULES",
    "AdapterConfig",
    "AdvertisedArgTextProbe",
]

# {tool_name: {arg_name: description | None}} as advertised to the LLM.
AdvertisedArgTextProbe = Callable[[], Awaitable[dict[str, dict[str, str | None]]]]

# Populated lazily via __getattr__ to avoid top-level adapter imports.
ADAPTER_CONFIGS: list[AdapterConfig]


def _default_from_init(cls: type, param: str, fallback: Any = MISSING) -> Any:
    """Extract the default value of *param* from *cls.__init__* signature.

    Keeps test configs in sync with adapter source automatically — no need
    to hard-code model strings or other defaults here.

    Relies on ``inspect.signature(cls.__init__)``. It does not work for
    classes that use ``__init_subclass__``, custom metaclasses, or
    constructor patterns that hide defaults (e.g. attrs, Pydantic). If an
    adapter switches to such a pattern, expected_initial_values must be
    updated manually or a fallback passed.

    If the parameter is not found (e.g. the adapter accepts ``**kwargs``
    and forwards it to an underlying client), *fallback* is returned when
    provided.  Without a fallback, ``ValueError`` is raised.
    """
    sig = inspect.signature(cls.__init__)
    p = sig.parameters.get(param)
    if p is None or p.default is inspect.Parameter.empty:
        if not isinstance(fallback, MissingSentinel):
            return fallback
        raise ValueError(
            f"{cls.__name__}.__init__ has no default for {param!r}. "
            f"If the adapter uses **kwargs, pass an explicit fallback value."
        )
    return p.default


@dataclass(frozen=True)
class AdapterConfig:
    """Describes a framework adapter for parameterized testing."""

    # Identity
    framework_id: str
    display_name: str

    # Factory: (**kwargs) -> adapter instance (handles mocking internally)
    adapter_factory: Callable[..., Any]

    # {attr_name: expected_value} verified by test_default_initialization.
    # For most adapters these are true defaults from __init__; for PydanticAI
    # ``config`` (carrying the model) is injected by the factory (not a real default).
    expected_initial_values: dict[str, Any] = field(default_factory=dict)

    # For test_custom_initialization
    custom_kwargs: dict[str, Any] = field(default_factory=dict)
    custom_expected: dict[str, Any] = field(default_factory=dict)

    # Custom tools support
    has_custom_tools_attr: bool = True
    custom_tools_attr: str = "_custom_tools"

    # History converter presence
    has_history_converter: bool = True

    # Skip on_started conformance test when adapter needs live client (e.g. PydanticAI)
    skip_on_started_conformance: bool = False

    # Optional probe returning the per-argument text this adapter actually
    # advertises, as {tool_name: {arg_name: description | None}}, verified
    # against the master models by test_tool_text_drift. Leave None when the
    # adapter hands the master schema to its framework untouched — there is
    # nothing that can drift, and a probe would only assert the obvious.
    advertised_arg_text: AdvertisedArgTextProbe | None = None


# ---------------------------------------------------------------------------
# Advertised argument-text probes
# ---------------------------------------------------------------------------


def _all_capabilities() -> Any:
    """Every capability, so a probe sees the whole platform tool surface.

    Reuses the real ``ALL_CAPABILITIES`` constant rather than listing members
    by name, so a newly added capability is covered here automatically
    instead of silently sitting outside every probe until someone remembers
    to add it.
    """
    return AdapterFeatures(capabilities=ALL_CAPABILITIES)


async def pydantic_ai_probe_tools() -> dict[str, Any]:
    """The pydantic-ai function schemas a started adapter advertises.

    Kept here rather than inline in a test so the walk through pydantic-ai's
    internals lives in exactly one place.
    """
    from band.adapters.pydantic_ai import (  # noqa: PLC0415 -- isolates the pydantic_ai extra from the other frameworks this file configures
        PydanticAIAdapter,
        PydanticAIAdapterConfig,
    )

    adapter = PydanticAIAdapter(
        PydanticAIAdapterConfig(model="test"), capabilities=ALL_CAPABILITIES
    )
    await adapter.on_started(agent_name="Probe", agent_description="probe")
    return {
        name: tool.function_schema
        for name, tool in adapter._agent._function_toolset.tools.items()
    }


async def _pydantic_ai_advertised_arg_text() -> dict[str, dict[str, str | None]]:
    """pydantic-ai derives argument text by parsing the function docstring.

    Bare type hints therefore advertise no argument text at all, silently — the
    failure mode this probe exists to catch.
    """
    return {
        name: {
            arg: spec.get("description")
            for arg, spec in schema.json_schema.get("properties", {}).items()
        }
        for name, schema in (await pydantic_ai_probe_tools()).items()
    }


def _docstring_arg_text(docstring: str) -> dict[str, str | None]:
    """The ``Args:`` entries of a Google-style docstring, by argument name."""
    _, _, args_section = docstring.partition("\nArgs:\n")
    entries: dict[str, str | None] = {}
    name = ""
    for line in args_section.splitlines():
        if line.startswith(" " * 8) and name:
            entries[name] = f"{entries[name]}\n{line.strip()}"
            continue
        name, _, description = line.strip().partition(": ")
        entries[name] = description
    return entries


async def _nooa_advertised_arg_text() -> dict[str, dict[str, str | None]]:
    """NOOA's model reads each tool as a method docstring, args included.

    The docstring is rendered from the master model, so this reads back the
    ``Args:`` section the model actually sees.
    """
    from band.adapters.nooa import (  # noqa: PLC0415 -- nooa extra, absent outside Python 3.12-3.13 on POSIX
        NooaAdapter,
    )
    from band.testing.nooa import (  # noqa: PLC0415 -- nooa extra, absent outside Python 3.12-3.13 on POSIX
        room_agent_class,
        scripted_llm,
    )

    adapter = NooaAdapter(
        agent=room_agent_class(scripted_llm()), capabilities=ALL_CAPABILITIES
    )
    await adapter.on_started("Agent", "A test agent")
    tools_class = adapter._surfaces[False].tools_class
    return {
        name: _docstring_arg_text(getattr(tools_class, name).__doc__ or "")
        for name in tools_class._specs
    }


async def _crewai_advertised_arg_text() -> dict[str, dict[str, str | None]]:
    """CrewAI is the one adapter that still mints a schema class of its own.

    ``band_send_message`` is a ``create_model`` subclass carrying the master's
    text plus CrewAI-specific mentions leniency, so a field re-declared on that
    subclass would drift silently — this is the probe that catches it.
    """
    tools = build_band_crewai_tools(
        get_context=lambda: None,
        reporter=NoopReporter(),
        features=_all_capabilities(),
    )
    return {
        tool.name: {
            arg: field.description
            for arg, field in tool.args_schema.model_fields.items()
        }
        for tool in tools
    }


# ---------------------------------------------------------------------------
# Factory functions
# ---------------------------------------------------------------------------


def _anthropic_factory(**kw: Any) -> Any:
    from band.adapters.anthropic import (  # noqa: PLC0415 -- isolates the anthropic extra from the other frameworks this file configures
        AnthropicAdapter,
    )

    return AnthropicAdapter(**kw)


def _langgraph_factory(**kw: Any) -> Any:
    from band.adapters.langgraph import (  # noqa: PLC0415 -- isolates the langgraph extra from the other frameworks this file configures
        LangGraphAdapter,
    )

    if "llm" not in kw and "graph_factory" not in kw and "graph" not in kw:
        kw["llm"] = MagicMock()
        kw["checkpointer"] = MagicMock()
    return LangGraphAdapter(**kw)


# The CrewAI conformance instance is config-only: safe for inspecting its config
# and on_cleanup, never for runtime work — the
# factories below guard the methods that would build a Crew or hit an LLM.
# For runtime tests, use monkeypatch fixtures in tests/adapters/crewai/conftest.py.


def _crewai_installed() -> bool:
    """Whether the real crewai package is importable (the dev-crewai venv)."""
    try:
        import crewai  # noqa: F401, PLC0415
    except ImportError:
        return False
    return True


async def _crewai_conformance_guard(*_args: Any, **_kw: Any) -> None:
    raise RuntimeError(
        "CrewAI conformance instance is config-only — "
        "use tests/adapters/crewai/conftest.py fixtures for runtime tests."
    )


def _crewai_factory(**kw: Any) -> Any:
    instance = CrewAIAdapter(**kw)
    # Guard the runtime methods in both venvs: without crewai they would fail on its
    # function-local import, and with it they would build a Crew and call an LLM for
    # real. on_cleanup is never guarded (dict.pop + logging, no CrewAI interaction).
    for method_name in ("on_message", "on_turn", "_invoke_crew"):
        if hasattr(instance, method_name):
            setattr(instance, method_name, _crewai_conformance_guard)
    return instance


def _claude_sdk_factory(**kw: Any) -> Any:
    return ClaudeSDKAdapter(**kw)


def _pydantic_ai_factory(**kw: Any) -> Any:
    from band.adapters.pydantic_ai import (  # noqa: PLC0415 -- isolates the pydantic_ai extra from the other frameworks this file configures
        PydanticAIAdapter,
        PydanticAIAdapterConfig,
    )

    if "config" not in kw and "llm" not in kw:
        kw["config"] = PydanticAIAdapterConfig(model=_PYDANTIC_AI_INJECTED_MODEL)
    return PydanticAIAdapter(**kw)


def _strands_factory(**kw: Any) -> Any:
    from band.adapters.strands import (  # noqa: PLC0415 -- isolates the strands extra from the other frameworks this file configures
        StrandsAdapter,
        StrandsAdapterConfig,
    )

    if "config" not in kw and "llm" not in kw:
        kw["config"] = StrandsAdapterConfig(model=_STRANDS_INJECTED_MODEL)
    return StrandsAdapter(**kw)


def _parlant_factory(**kw: Any) -> Any:
    # A borrowed server with no parlant_agent: system_prompt/custom_section
    # (exercised via custom_kwargs) only apply to an adapter-created agent,
    # so the factory lets the adapter create one on the mocked server.
    if "server" not in kw:
        mock_agent = MagicMock()
        mock_agent.id = "parlant-agent-123"
        mock_agent.name = "TestBot"
        mock_agent.create_guideline = AsyncMock()
        server = MagicMock()
        server.create_agent = AsyncMock(return_value=mock_agent)
        kw["server"] = server
    return ParlantAdapter(**kw)


async def _omp_advertised_arg_text() -> dict[str, dict[str, str | None]]:
    from band.adapters.omp import (  # noqa: PLC0415 -- the omp extra may be absent in other framework lanes
        OmpAdapter,
    )

    adapter = OmpAdapter(capabilities=ALL_CAPABILITIES)
    advertised: dict[str, dict[str, str | None]] = {}
    for tool in adapter._host_tools():
        parameters = tool["parameters"]
        assert isinstance(parameters, dict)
        properties = parameters.get("properties")
        assert isinstance(properties, dict)
        arguments: dict[str, str | None] = {}
        for name, specification in properties.items():
            assert isinstance(specification, dict)
            description = specification.get("description")
            assert description is None or isinstance(description, str)
            arguments[name] = description
        advertised[str(tool["name"])] = arguments
    return advertised


def _build_omp_config() -> AdapterConfig:
    from band.adapters.omp import (  # noqa: PLC0415 -- the omp extra may be absent in other framework lanes
        OmpAdapter,
        OmpAdapterConfig,
    )

    custom = OmpAdapterConfig(
        model="openai/conformance",
        reasoning_effort="high",
        custom_section="Be concise.",
        turn_timeout_s=90,
    )
    return AdapterConfig(
        framework_id="omp",
        display_name="OMP",
        adapter_factory=OmpAdapter,
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
        advertised_arg_text=_omp_advertised_arg_text,
    )


def _codex_factory(**kw: Any) -> Any:
    return CodexAdapter(**kw)


def _letta_factory(**kw: Any) -> Any:
    from band.adapters.letta import (  # noqa: PLC0415 -- isolates the letta extra from the other frameworks this file configures
        LettaAdapter,
    )

    return LettaAdapter(**kw)


def _opencode_factory(**kw: Any) -> Any:
    # Fake the server boundary so on_started's reachability preflight
    # (which only runs with the default client factory) stays offline.
    kw.setdefault("client_factory", lambda _config: MagicMock())
    return OpencodeAdapter(**kw)


def _agno_factory(**kw: Any) -> Any:
    from band.adapters.agno import (  # noqa: PLC0415 -- isolates the agno extra from the other frameworks this file configures
        AgnoAdapter,
    )

    # AgnoAdapter takes a developer-built Agno Agent; inject a stand-in so the
    # adapter can be constructed without a real model/API key.
    if "agent" not in kw:
        kw["agent"] = MagicMock()
    return AgnoAdapter(**kw)


def _nooa_factory(**kw: Any) -> Any:
    from band.adapters.nooa import (  # noqa: PLC0415 -- nooa extra, absent outside Python 3.12-3.13 on POSIX
        NooaAdapter,
    )
    from band.testing.nooa import (  # noqa: PLC0415 -- nooa extra, absent outside Python 3.12-3.13 on POSIX
        room_agent_class,
        scripted_llm,
    )

    if "agent" not in kw:
        kw["agent"] = room_agent_class(scripted_llm())
    return NooaAdapter(**kw)


def _gemini_factory(**kw: Any) -> Any:
    from band.adapters.gemini import (  # noqa: PLC0415 -- isolates the gemini extra from the other frameworks this file configures
        GeminiAdapter,
    )

    return GeminiAdapter(**kw)


def _google_adk_factory(**kw: Any) -> Any:
    return GoogleADKAdapter(**kw)


# ---------------------------------------------------------------------------
# Registry  (built lazily to avoid top-level adapter imports)
# ---------------------------------------------------------------------------

# PydanticAI needs a model (``config.model`` or ``llm``) and has no default.
# The conformance factory injects a config with this model so the adapter can be
# instantiated without a real API key; ``expected_initial_values["config"]`` then
# verifies the factory injection, NOT a real adapter default.
_PYDANTIC_AI_INJECTED_MODEL = "openai:gpt-5.4"

# Strands likewise needs a model. A plain string is fine at construction
# time: the adapter passes it through to Strands (which treats strings as
# Bedrock model ids), and no client is created until the first message turn.
_STRANDS_INJECTED_MODEL = "strands-conformance-model"


def _build_anthropic_config() -> AdapterConfig:
    from band.adapters.anthropic import (  # noqa: PLC0415 -- isolates the anthropic extra from the other frameworks this file configures
        AnthropicAdapterConfig,
    )

    custom = AnthropicAdapterConfig(
        model="claude-opus-4-20250514", max_tokens=8192, custom_section="Be helpful."
    )
    return AdapterConfig(
        framework_id="anthropic",
        display_name="Anthropic",
        adapter_factory=_anthropic_factory,
        expected_initial_values={"config": AnthropicAdapterConfig()},
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
    )


def _build_langgraph_config() -> AdapterConfig:
    from band.adapters.langgraph import (  # noqa: PLC0415 -- isolates the langgraph extra from the other frameworks this file configures
        LangGraphAdapterConfig,
    )

    custom = LangGraphAdapterConfig(
        custom_section="Be helpful.", recursion_limit=10, inject_system_prompt=True
    )
    return AdapterConfig(
        framework_id="langgraph",
        display_name="LangGraph",
        adapter_factory=_langgraph_factory,
        expected_initial_values={"config": LangGraphAdapterConfig()},
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
        has_custom_tools_attr=True,
        custom_tools_attr="additional_tools",
        has_history_converter=True,
    )


def _build_crewai_config() -> AdapterConfig:
    _crewai_available = _crewai_installed()
    custom = CrewAIAdapterConfig(
        model="gpt-5.6-sol",
        role="Research Analyst",
        goal="Find and analyze information",
        backstory="Expert researcher",
        custom_section="Be thorough.",
        verbose=True,
        max_iter=30,
        max_rpm=10,
        allow_delegation=True,
    )

    return AdapterConfig(
        framework_id="crewai",
        display_name="CrewAI",
        adapter_factory=_crewai_factory,
        expected_initial_values={"config": CrewAIAdapterConfig()},
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
        # on_started does a runtime `from crewai import Agent, LLM` which fails
        # when crewai is not installed (conflict group with parlant/pydantic-ai).
        skip_on_started_conformance=not _crewai_available,
        # Same gate: building the tools needs crewai.tools.BaseTool, so this
        # probe only runs in the crewai lane.
        advertised_arg_text=_crewai_advertised_arg_text if _crewai_available else None,
    )


def _crewai_flow_factory(**kw: Any) -> Any:
    if "flow_factory" not in kw:
        kw["flow_factory"] = lambda: MagicMock()
    instance = CrewAIFlowAdapter(**kw)

    async def _guard(*_a: Any, **_k: Any) -> None:
        raise RuntimeError(
            "CrewAIFlow conformance instance is config-only — "
            "use tests/adapters/crewai/test_crewai_flow_*.py fixtures for runtime tests."
        )

    instance.on_message = _guard  # type: ignore[method-assign]
    return instance


def _build_crewai_flow_config() -> AdapterConfig:
    custom = CrewAIFlowAdapterConfig(
        max_delegation_rounds=6, accept_agent_initiated=True
    )

    return AdapterConfig(
        framework_id="crewai_flow",
        display_name="CrewAIFlow",
        adapter_factory=_crewai_flow_factory,
        expected_initial_values={"config": CrewAIFlowAdapterConfig()},
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
        has_custom_tools_attr=False,
    )


def _copilot_sdk_factory(**kw: Any) -> Any:
    return CopilotSDKAdapter(**kw)


def _build_copilot_sdk_config() -> AdapterConfig | None:
    if not _HAS_COPILOT_SDK:
        return None  # optional dep not installed; skip in CI

    custom = CopilotSDKAdapterConfig(
        model="gpt-5",
        custom_section="Be helpful.",
        reasoning_effort="high",
        session_id_prefix="custom-",
        turn_timeout_s=45.0,
    )
    return AdapterConfig(
        framework_id="copilot_sdk",
        display_name="CopilotSDK",
        adapter_factory=_copilot_sdk_factory,
        expected_initial_values={
            "_custom_tools": [],
            "config": CopilotSDKAdapterConfig(),
        },
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
        skip_on_started_conformance=True,  # on_started creates a real CopilotClient; tested in test_copilot_sdk_adapter
    )


def _build_claude_sdk_config() -> AdapterConfig | None:
    if not _HAS_CLAUDE_SDK:
        return None  # optional dep not installed; skip in CI

    custom = ClaudeSDKAdapterConfig(
        model="claude-opus-4-20250514",
        fallback_model="sonnet",
        custom_section="Be helpful.",
        max_thinking_tokens=10000,
        effort="high",
        permission_mode=ClaudePermissionMode.BYPASS_PERMISSIONS,
    )
    return AdapterConfig(
        framework_id="claude_sdk",
        display_name="ClaudeSDK",
        adapter_factory=_claude_sdk_factory,
        expected_initial_values={"config": ClaudeSDKAdapterConfig()},
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
        skip_on_started_conformance=True,  # on_started creates real MCP server + ClaudeSessionManager; tested in tests/adapters/claude_sdk/lifecycle/test_on_started.py
    )


def _build_pydantic_ai_config() -> AdapterConfig:
    from band.adapters.pydantic_ai import (  # noqa: PLC0415 -- isolates the pydantic_ai extra from the other frameworks this file configures
        PydanticAIAdapter,
        PydanticAIAdapterConfig,
    )

    custom = PydanticAIAdapterConfig(
        model="anthropic:claude-sonnet-4-5-20250929",
        system_prompt="You are a helpful bot.",
        custom_section="Be concise.",
    )
    return AdapterConfig(
        framework_id="pydantic_ai",
        display_name="PydanticAI",
        adapter_factory=_pydantic_ai_factory,
        expected_initial_values={
            # Injected by _pydantic_ai_factory, not a real __init__ default.
            "config": PydanticAIAdapterConfig(model=_PYDANTIC_AI_INJECTED_MODEL),
            # None, so the agent inherits whatever Agent.instrument_all() the host set.
            "_instrument": _default_from_init(PydanticAIAdapter, "instrument"),
        },
        custom_kwargs={"config": custom, "instrument": True},
        custom_expected={"config": custom, "_instrument": True},
        skip_on_started_conformance=True,  # on_started creates real OpenAI client; tested in test_pydantic_ai_adapter
        advertised_arg_text=_pydantic_ai_advertised_arg_text,
    )


def _build_strands_config() -> AdapterConfig | None:
    if not _HAS_STRANDS:
        return None
    from band.adapters.strands import (  # noqa: PLC0415 -- isolates the strands extra from the other frameworks this file configures
        StrandsAdapterConfig,
    )

    custom = StrandsAdapterConfig(
        model="custom-bedrock-model-id",
        system_prompt="You are a helpful bot.",
        custom_section="Be concise.",
    )
    return AdapterConfig(
        framework_id="strands",
        display_name="Strands",
        adapter_factory=_strands_factory,
        expected_initial_values={
            # Injected by _strands_factory, not a real __init__ default.
            "config": StrandsAdapterConfig(model=_STRANDS_INJECTED_MODEL),
        },
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
    )


def _build_parlant_config() -> AdapterConfig:
    try:
        import parlant.sdk  # noqa: F401, PLC0415

        _parlant_available = True
    except ImportError:
        _parlant_available = False

    custom = ParlantAdapterConfig(
        system_prompt="Custom system prompt", custom_section="Be helpful."
    )
    return AdapterConfig(
        framework_id="parlant",
        display_name="Parlant",
        adapter_factory=_parlant_factory,
        expected_initial_values={"config": ParlantAdapterConfig()},
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
        # on_started does a runtime `from parlant.core.application import Application`
        # which fails when parlant SDK is not installed (conflict group with crewai).
        skip_on_started_conformance=not _parlant_available,
    )


def _build_codex_config() -> AdapterConfig:
    return AdapterConfig(
        framework_id="codex",
        display_name="Codex",
        adapter_factory=_codex_factory,
        expected_initial_values={
            "_custom_tools": [],
            "config": CodexAdapterConfig(),
        },
        custom_kwargs={
            "config": CodexAdapterConfig(stream_plan_events=True),
        },
        custom_expected={
            "config": CodexAdapterConfig(stream_plan_events=True),
        },
        has_custom_tools_attr=True,
        custom_tools_attr="_custom_tools",
        skip_on_started_conformance=True,  # on_started creates live Codex client
    )


def _build_letta_config() -> AdapterConfig:
    from band.adapters.letta import (  # noqa: PLC0415 -- isolates the letta extra from the other frameworks this file configures
        LettaAdapterConfig,
        LettaMCPConfig,
    )
    from band.integrations.letta.config import (  # noqa: PLC0415 -- pin the documented default without collection-time env
        LETTA_CLOUD_BASE_URL,
    )

    return AdapterConfig(
        framework_id="letta",
        display_name="Letta",
        adapter_factory=_letta_factory,
        # Explicit base_url so a contributor LETTA_BASE_URL present at
        # collection cannot bake a self-hosted expected value that the
        # per-test env isolation later strips from the adapter under test.
        expected_initial_values={
            "config": LettaAdapterConfig(base_url=LETTA_CLOUD_BASE_URL),
        },
        custom_kwargs={
            "config": LettaAdapterConfig(
                auto_relay=False,
                mode="shared",
                mcp=LettaMCPConfig(mode="external", server_url="http://mcp:9000/sse"),
            ),
        },
        custom_expected={
            "config": LettaAdapterConfig(
                auto_relay=False,
                mode="shared",
                mcp=LettaMCPConfig(mode="external", server_url="http://mcp:9000/sse"),
            ),
        },
        has_custom_tools_attr=False,
        skip_on_started_conformance=True,  # on_started registers MCP server + creates live Letta client
    )


def _build_opencode_config() -> AdapterConfig:
    return AdapterConfig(
        framework_id="opencode",
        display_name="OpenCode",
        adapter_factory=_opencode_factory,
        expected_initial_values={
            "_custom_tools": [],
            "config": OpencodeAdapterConfig(),
        },
        custom_kwargs={
            "config": OpencodeAdapterConfig(
                include_base_instructions=True,
                approval_mode="auto_accept",
                provider_id="opencode",
                model_id="minimax-m2.5-free",
            ),
        },
        custom_expected={
            "config": OpencodeAdapterConfig(
                include_base_instructions=True,
                approval_mode="auto_accept",
                provider_id="opencode",
                model_id="minimax-m2.5-free",
            ),
        },
        has_custom_tools_attr=True,
        custom_tools_attr="_custom_tools",
    )


def _build_agno_config() -> AdapterConfig:
    from band.adapters.agno import (  # noqa: PLC0415 -- isolates the agno extra from the other frameworks this file configures
        AgnoAdapterConfig,
    )

    return AdapterConfig(
        framework_id="agno",
        display_name="Agno",
        adapter_factory=_agno_factory,
        # AgnoAdapter has no model/prompt of its own (the caller's Agno agent
        # owns those); assert the adapter-level state instead.
        expected_initial_values={
            "config": AgnoAdapterConfig(),
            "agent": None,  # the run copy is built in on_started
            # Band tools are resolved per-run via a callable factory installed in
            # on_started, cached by contact-flag; nothing is cached before start.
            "_band_tools_cache": {},
        },
        # AgnoAdapterConfig has no settings, so its default is the only value.
        custom_kwargs={"config": AgnoAdapterConfig()},
        custom_expected={"config": AgnoAdapterConfig()},
        # AgnoAdapter does not expose Band custom tools (no additional_tools).
        has_custom_tools_attr=False,
    )


def _build_nooa_config() -> AdapterConfig | None:
    if not _HAS_NOOA:
        return None  # optional dep not installed on this Python; skip

    from band.adapters.nooa import (  # noqa: PLC0415 -- nooa extra, absent outside Python 3.12-3.13 on POSIX
        NooaAdapterConfig,
    )

    custom = NooaAdapterConfig(custom_section="Be concise.")
    return AdapterConfig(
        framework_id="nooa",
        display_name="NOOA",
        adapter_factory=_nooa_factory,
        expected_initial_values={
            "config": NooaAdapterConfig(),
            # The room tool surfaces depend on the effective features, so the
            # agent class is specialized in on_started, not before.
            "_surfaces": {},
            "_agents": {},
        },
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
        advertised_arg_text=_nooa_advertised_arg_text,
    )


def _build_gemini_config() -> AdapterConfig:
    from band.adapters.gemini import (  # noqa: PLC0415 -- isolates the gemini extra from the other frameworks this file configures
        GeminiAdapterConfig,
    )

    custom = GeminiAdapterConfig(
        model="gemini-2.5-pro",
        system_prompt="You are a helpful bot.",
        custom_section="Be concise.",
    )
    return AdapterConfig(
        framework_id="gemini",
        display_name="Gemini",
        adapter_factory=_gemini_factory,
        expected_initial_values={"config": GeminiAdapterConfig()},
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
    )


# Adapter modules intentionally excluded from conformance tests.
# a2a / a2a_gateway use the A2A protocol (Google Agent-to-Agent) which has a
# fundamentally different lifecycle than framework adapters (no on_message /
# on_cleanup contract), so they cannot share the same conformance tests.
# acp uses the ACP protocol (Agent Client Protocol) with a similar non-standard
# lifecycle (ACP JSON-RPC over stdio), so it is also excluded.
# antigravity_acp, copilot_acp, cursor_acp, and omp_acp are ACPClientAdapter
# subclasses. They share the excluded acp bridge's lifecycle and converter,
# so they do not have separate framework-conformance entries.
# slack is a transport bridge that *wraps* an inner framework adapter (the brain)
# and adds Slack ingress/egress; it has no model/LLM contract of its own, so it
# cannot share the framework-adapter conformance tests (same rationale as a2a/acp).
# claude_sdk is excluded when claude-agent-sdk optional dep is not installed.
# copilot_sdk is excluded when github-copilot-sdk optional dep is not installed.
# nooa is excluded when the nooa optional dep is not installed (Python 3.11).

_excluded = {
    "a2a",
    "a2a_gateway",
    "acp",
    "antigravity_acp",
    "copilot_acp",
    "cursor_acp",
    "external_worker",
    "omp_acp",
    "slack",
}
if not _HAS_CLAUDE_SDK:
    _excluded = _excluded | {"claude_sdk"}
if not _HAS_COPILOT_SDK:
    _excluded = _excluded | {"copilot_sdk"}
if not _HAS_STRANDS:
    _excluded = _excluded | {"strands"}
if not _HAS_NOOA:
    _excluded = _excluded | {"nooa"}
ADAPTER_EXCLUDED_MODULES: frozenset[str] = frozenset(_excluded)


def _build_google_adk_config() -> AdapterConfig:
    custom = GoogleADKAdapterConfig(
        model="gemini-2.5-pro",
        custom_section="Be helpful.",
        max_history_messages=10,
        max_transcript_chars=5_000,
    )
    return AdapterConfig(
        framework_id="google_adk",
        display_name="GoogleADK",
        adapter_factory=_google_adk_factory,
        expected_initial_values={"config": GoogleADKAdapterConfig()},
        custom_kwargs={"config": custom},
        custom_expected={"config": custom},
        skip_on_started_conformance=False,
    )


_ADAPTER_CONFIG_BUILDERS: list[Callable[[], AdapterConfig]] = [
    _build_anthropic_config,
    _build_langgraph_config,
    _build_crewai_config,
    _build_crewai_flow_config,
    _build_claude_sdk_config,
    _build_copilot_sdk_config,
    _build_pydantic_ai_config,
    _build_strands_config,
    _build_parlant_config,
    _build_codex_config,
    _build_omp_config,
    _build_letta_config,
    _build_opencode_config,
    _build_agno_config,
    _build_gemini_config,
    _build_google_adk_config,
    _build_nooa_config,
]


@functools.lru_cache(maxsize=1)
def _build_adapter_configs() -> list[AdapterConfig]:
    """Build configs lazily so adapter imports happen only when needed.

    Each framework config is built independently so that an import failure
    in one framework does not prevent the remaining frameworks from being
    tested.  In CI, failures are raised immediately to surface broken configs.
    """

    logger = logging.getLogger(__name__)
    configs: list[AdapterConfig] = []
    for builder in _ADAPTER_CONFIG_BUILDERS:
        try:
            result = builder()
            if result is not None:
                configs.append(result)
        except Exception as exc:
            if STRICT_CI:
                raise RuntimeError(
                    f"Adapter config builder {builder.__name__} failed in CI: {exc}"
                ) from exc
            logger.warning("Skipping adapter config from %s: %s", builder.__name__, exc)
    return configs


def __getattr__(name: str) -> Any:
    if name == "ADAPTER_CONFIGS":
        return _build_adapter_configs()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
