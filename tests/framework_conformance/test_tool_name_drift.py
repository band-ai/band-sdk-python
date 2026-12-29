"""Conformance tests that detect tool-name drift between the central registry and adapters.

When a new tool is added to ``TOOL_MODELS`` in ``runtime/tools/``, these
tests will fail for any adapter or integration that is missing it — surfacing
the gap before it reaches production.

Strategy
--------
Each adapter / integration file is scanned for *string literals* that match
known tool names from the central ``TOOL_MODELS`` registry.  The found set is
compared against an *expected* set that describes which tools the file should
cover.

Files that derive their tool lists from the central constants (e.g. via
``mcp_tool_names()``) are verified to have the correct import, not rescanned
for individual names.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from band.adapters.claude_sdk.adapter import _CLAUDE_SDK_AVAILABLE as _HAS_CLAUDE_SDK
from band.core.types import ALL_CAPABILITIES, AdapterFeatures
from band.integrations.crewai.tools import PLATFORM_TOOLS
from band.runtime.tools import (
    ALL_TOOL_NAMES,
    BASE_TOOL_NAMES,
    CHAT_TOOL_NAMES,
    CONTACT_TOOL_NAMES,
    FILE_TOOL_NAMES,
    MEMORY_TOOL_NAMES,
    TASK_TOOL_NAMES,
)

if _HAS_CLAUDE_SDK:
    from band.integrations.mcp.engine import (
        build_resolved_band_mcp_tool_registrations,
    )

if importlib.util.find_spec("pydantic_ai") is None:
    _HAS_PYDANTIC_AI = False
else:
    from band.integrations.pydantic_ai.tools import build_band_pydantic_ai_tools

    _HAS_PYDANTIC_AI = True

from tests.paths import SRC_ROOT

if not SRC_ROOT.is_dir():
    raise FileNotFoundError(f"Source root not found: {SRC_ROOT}")


def _extract_tool_names(source: str) -> set[str]:
    """Extract all tool names from ``ALL_TOOL_NAMES`` referenced in source.

    Uses a trailing word-boundary regex to avoid false positives from
    prefix collisions (e.g. ``band_get_memory`` matching inside a
    hypothetical ``band_get_memory_context``).  The leading boundary is
    intentionally omitted so that MCP-prefixed names like
    ``mcp__band__band_send_message`` still match.

    Note: a tool name found anywhere in the source (including comments)
    counts as present.  This is a **first line of defence** that catches
    completely missing tools; actual ``@tool`` handler presence is verified
    by the per-adapter unit and integration tests.
    """
    return {
        name for name in ALL_TOOL_NAMES if re.search(re.escape(name) + r"\b", source)
    }


# The band.runtime.tools functions that hand out registry tool definitions.
REGISTRY_ENTRY_POINTS = ("iter_tool_definitions", "selected_tool_definitions")


def _assert_derives_from_registry(file_path: Path, integration_label: str) -> None:
    """Fail unless ``file_path`` derives its tools from the central registry
    instead of hand-rolling per-tool wrappers."""
    source = file_path.read_text()
    assert any(entry in source for entry in REGISTRY_ENTRY_POINTS), (
        f"{integration_label} integration should derive its tool objects "
        f"from one of {REGISTRY_ENTRY_POINTS} in band.runtime.tools instead of "
        "hand-rolling per-tool wrappers."
    )


# ---------------------------------------------------------------------------
# Per-adapter / integration expected tool sets
# ---------------------------------------------------------------------------


class TestClaudeSDKAdapterToolDrift:
    """Claude SDK adapter (adapters/claude_sdk/) must cover all tools."""

    _FILE = SRC_ROOT / "adapters" / "claude_sdk" / "toolnames.py"

    def test_derives_base_tools_from_central_registry(self):
        """Verify the adapter imports BASE_TOOL_NAMES instead of hardcoding."""
        source = self._FILE.read_text()
        assert "BASE_TOOL_NAMES" in source, (
            "Claude SDK adapter should import BASE_TOOL_NAMES from "
            "band.runtime.tools instead of hardcoding MCP tool names."
        )

    def test_derives_memory_tools_from_central_registry(self):
        """Verify the adapter imports MEMORY_TOOL_NAMES instead of hardcoding."""
        source = self._FILE.read_text()
        assert "MEMORY_TOOL_NAMES" in source, (
            "Claude SDK adapter should import MEMORY_TOOL_NAMES from "
            "band.runtime.tools instead of hardcoding MCP tool names."
        )

    @pytest.mark.skipif(
        not _HAS_CLAUDE_SDK,
        reason="claude-agent-sdk not installed (pip install band-sdk[claude_sdk])",
    )
    def test_band_mcp_backend_covers_all_tools(self):
        """Every Band tool is served by the room-bound backend the adapter dials."""
        registrations = build_resolved_band_mcp_tool_registrations(
            get_tools=lambda _room_id: None,
            capabilities=ALL_CAPABILITIES,
            room_from_connection=True,
        )
        missing = ALL_TOOL_NAMES - {registration.name for registration in registrations}
        assert not missing, (
            f"Claude SDK adapter's Band MCP backend is missing: {sorted(missing)}."
        )


class TestClaudeSDKIntegrationToolDrift:
    """Claude SDK integration (integrations/claude_sdk/tools.py) — chat tools only."""

    _FILE = SRC_ROOT / "integrations" / "claude_sdk" / "tools.py"

    def test_derives_tool_list_from_central_registry(self):
        """Verify BAND_CHAT_TOOLS is derived from CHAT_TOOL_NAMES."""
        source = self._FILE.read_text()
        assert "CHAT_TOOL_NAMES" in source, (
            "Claude SDK integration tools should import CHAT_TOOL_NAMES from "
            "band.runtime.tools instead of hardcoding MCP tool names."
        )


class TestClaudeSDKPromptsToolDrift:
    """Claude SDK prompts (integrations/claude_sdk/prompts.py) — chat tools only."""

    _FILE = SRC_ROOT / "integrations" / "claude_sdk" / "prompts.py"

    def test_all_chat_tools_documented_in_prompt(self):
        """Every chat tool is mentioned in the system prompt template."""
        source = self._FILE.read_text()
        found = _extract_tool_names(source)
        missing = CHAT_TOOL_NAMES - found
        assert not missing, (
            f"Claude SDK prompts are missing documentation for: {sorted(missing)}. "
            f"Add tool documentation to the system prompt in prompts.py."
        )

    def test_prompt_omits_chat_id_routing_guidance(self):
        """Room-bound MCP tools take no chat_id; the prompt must not ask for one."""
        source = self._FILE.read_text()
        assert "chat_id" not in source


class TestLangGraphToolDrift:
    """LangGraph integration (integrations/langgraph/langchain_tools.py).

    The integration is registry-driven (via ``iter_tool_definitions``) so the
    drift check verifies the import rather than scanning for literal tool
    names — there are intentionally no per-tool string literals to find.
    """

    _FILE = SRC_ROOT / "integrations" / "langgraph" / "langchain_tools.py"

    def test_derives_tools_from_central_registry(self):
        _assert_derives_from_registry(self._FILE, "LangGraph")


class TestCrewAIToolDrift:
    """CrewAI platform tools (integrations/crewai/catalog.py).

    Both ``CrewAIAdapter`` and ``CrewAIFlowAdapter`` consume one set of
    wrappers, declared as ``@band_tool`` bodies rather than string literals,
    so the drift check reads the registry those decorators build.
    """

    def test_all_tools_registered(self):
        """Every tool in TOOL_MODELS has a CrewAI ``@band_tool`` body."""
        missing = ALL_TOOL_NAMES - {spec.name for spec in PLATFORM_TOOLS}
        assert not missing, (
            f"CrewAI adapter is missing tool bodies for: {sorted(missing)}. "
            "Add a @band_tool body in integrations/crewai/catalog.py."
        )


class TestPydanticAIToolDrift:
    """PydanticAI built-in tools (integrations/pydantic_ai/tools.py).

    Registry-driven like the LangGraph integration, so the drift check is that
    the registry is still the source — plus the live proof that every tool in
    it really gets built.
    """

    _FILE = SRC_ROOT / "integrations" / "pydantic_ai" / "tools.py"

    def test_derives_tools_from_central_registry(self):
        _assert_derives_from_registry(self._FILE, "PydanticAI")

    @pytest.mark.skipif(
        not _HAS_PYDANTIC_AI, reason="pydantic-ai not installed in this lane"
    )
    def test_all_tools_registered(self):
        """Every tool in TOOL_MODELS is built for a fully-capable adapter."""
        built = {
            tool.name
            for tool in build_band_pydantic_ai_tools(
                AdapterFeatures(capabilities=ALL_CAPABILITIES)
            )
        }
        missing = ALL_TOOL_NAMES - built
        assert not missing, (
            f"PydanticAI integration is missing tools for: {sorted(missing)}."
        )


class TestGeminiToolDrift:
    """Gemini adapter (adapters/gemini.py) must cover all tools.

    The Gemini adapter derives tool declarations dynamically from
    ``get_openai_tool_schemas()`` so individual tool names do not appear as
    string literals.  Instead we verify it uses the dynamic schema mechanism.
    """

    _FILE = SRC_ROOT / "adapters" / "gemini.py"

    def test_derives_tools_from_openai_schemas(self):
        """Verify the adapter builds tools via get_openai_tool_schemas()."""
        source = self._FILE.read_text()
        assert "get_openai_tool_schemas" in source, (
            "Gemini adapter should use get_openai_tool_schemas() to derive "
            "tool declarations dynamically from the central registry."
        )

    def test_supports_capability_gating(self):
        """Verify the adapter's declared capabilities reach get_openai_tool_schemas."""
        source = self._FILE.read_text()
        assert "capabilities" in source, (
            "Gemini adapter should pass capabilities= to "
            "get_openai_tool_schemas() so memory/contacts/files can be toggled."
        )


class TestParlantToolDrift:
    """Parlant integration (integrations/parlant/bandtools/chat.py) — chat tools only."""

    _FILE = SRC_ROOT / "integrations" / "parlant" / "bandtools" / "chat.py"

    def test_all_chat_tools_registered(self):
        """Every chat tool has a Parlant tool function."""
        source = self._FILE.read_text()
        found = _extract_tool_names(source)
        missing = CHAT_TOOL_NAMES - found
        assert not missing, (
            f"Parlant integration is missing tool functions for: {sorted(missing)}. "
            f"Add tool implementations in {self._FILE.relative_to(SRC_ROOT)}."
        )


# ---------------------------------------------------------------------------
# Cross-cutting sanity checks
# ---------------------------------------------------------------------------


class TestToolRegistryConsistency:
    """Verify the derived sets are consistent with TOOL_MODELS."""

    def test_all_equals_base_plus_memory_plus_files_plus_tasks(self):
        assert ALL_TOOL_NAMES == (
            BASE_TOOL_NAMES | MEMORY_TOOL_NAMES | FILE_TOOL_NAMES | TASK_TOOL_NAMES
        )

    def test_base_equals_chat_plus_contact(self):
        assert BASE_TOOL_NAMES == CHAT_TOOL_NAMES | CONTACT_TOOL_NAMES

    def test_no_overlap_chat_contact(self):
        assert not (CHAT_TOOL_NAMES & CONTACT_TOOL_NAMES)

    def test_no_overlap_base_memory(self):
        assert not (BASE_TOOL_NAMES & MEMORY_TOOL_NAMES)

    def test_no_overlap_base_task(self):
        assert not (BASE_TOOL_NAMES & TASK_TOOL_NAMES)

    def test_memory_tools_subset_of_all(self):
        assert MEMORY_TOOL_NAMES <= ALL_TOOL_NAMES

    def test_contact_tools_subset_of_all(self):
        assert CONTACT_TOOL_NAMES <= ALL_TOOL_NAMES

    def test_task_tools_subset_of_all(self):
        assert TASK_TOOL_NAMES <= ALL_TOOL_NAMES

    def test_all_memory_prefixed_tools_in_memory_set(self):
        """Catch new memory tools not added to MEMORY_TOOL_NAMES."""
        memory_like = {n for n in ALL_TOOL_NAMES if "memory" in n or "memories" in n}
        assert memory_like <= MEMORY_TOOL_NAMES, (
            f"Tools matching memory naming convention not in MEMORY_TOOL_NAMES: "
            f"{memory_like - MEMORY_TOOL_NAMES}"
        )

    def test_all_contact_prefixed_tools_in_contact_set(self):
        """Catch new contact tools not added to CONTACT_TOOL_NAMES."""
        contact_like = {n for n in ALL_TOOL_NAMES if "contact" in n}
        assert contact_like <= CONTACT_TOOL_NAMES, (
            f"Tools matching contact naming convention not in CONTACT_TOOL_NAMES: "
            f"{contact_like - CONTACT_TOOL_NAMES}"
        )

    def test_all_task_prefixed_tools_in_task_set(self):
        """Catch new task tools not added to TASK_TOOL_NAMES."""
        task_like = {n for n in ALL_TOOL_NAMES if "task" in n}
        assert task_like <= TASK_TOOL_NAMES, (
            f"Tools matching task naming convention not in TASK_TOOL_NAMES: "
            f"{task_like - TASK_TOOL_NAMES}"
        )
