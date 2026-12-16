"""Filtering the platform tools offered to LangGraph."""

from __future__ import annotations

from band.core.types import ALL_CAPABILITIES, AdapterFeatures, Capability
from band.integrations.langgraph.langchain_tools import agent_tools_to_langchain
from band.runtime.tools import get_band_tool_category, iter_tool_definitions
from tests.integrations.langgraph.tools import _mock_agent_tools


def _tool_names(tools: list) -> set[str]:
    return {tool.name for tool in tools}


class TestLangGraphToolFilters:
    def test_include_tools_filters_structured_tool_surface(self) -> None:
        tools = agent_tools_to_langchain(
            _mock_agent_tools(),
            features=AdapterFeatures(include_tools=("band_send_message",)),
        )

        assert _tool_names(tools) == {"band_send_message"}

    def test_exclude_tools_filters_structured_tool_surface(self) -> None:
        tools = agent_tools_to_langchain(
            _mock_agent_tools(),
            features=AdapterFeatures(exclude_tools=("band_send_event",)),
        )

        names = _tool_names(tools)
        assert "band_send_message" in names
        assert "band_send_event" not in names

    def test_include_contacts_category_filters_structured_tool_surface(self) -> None:
        tools = agent_tools_to_langchain(
            _mock_agent_tools(),
            features=AdapterFeatures(
                capabilities=frozenset({Capability.CONTACTS, Capability.MEMORY}),
                include_categories=("contacts",),
            ),
        )

        names = _tool_names(tools)
        assert "band_list_contacts" in names
        assert "band_add_contact" in names
        assert "band_send_message" not in names
        assert "band_list_memories" not in names

    def test_include_memory_category_filters_structured_tool_surface(self) -> None:
        tools = agent_tools_to_langchain(
            _mock_agent_tools(),
            features=AdapterFeatures(
                capabilities=frozenset({Capability.CONTACTS, Capability.MEMORY}),
                include_categories=("memory",),
            ),
        )

        names = _tool_names(tools)
        assert "band_list_memories" in names
        assert "band_store_memory" in names
        assert "band_send_message" not in names
        assert "band_list_contacts" not in names

    def test_include_chat_category_filters_structured_tool_surface(self) -> None:
        tools = agent_tools_to_langchain(
            _mock_agent_tools(),
            features=AdapterFeatures(
                capabilities=frozenset({Capability.CONTACTS, Capability.MEMORY}),
                include_categories=("chat",),
            ),
        )

        names = _tool_names(tools)
        assert "band_send_message" in names
        assert "band_send_event" in names
        assert "band_list_contacts" not in names
        assert "band_list_memories" not in names

    def test_every_agent_tool_has_shared_category(self) -> None:
        missing = [
            definition.name
            for definition in iter_tool_definitions(capabilities=ALL_CAPABILITIES)
            if get_band_tool_category(definition.name) is None
        ]

        assert missing == []
