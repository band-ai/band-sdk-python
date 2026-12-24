"""Organization-scope memory reads over the agent API.

The account the nightly provisions under belongs to an organization, so the
scope is served. A direct REST call against a provisioned-but-never-run
identity: no LLM turn, deterministic. Nothing is written at organization
scope, where every member of the owner's real organization could read it.
"""

from __future__ import annotations

import pytest

from band.client.rest import DEFAULT_REQUEST_OPTIONS, AgentMemoryCreateRequest
from band.core.memory_types import (
    MemoryListScope,
    MemorySegment,
    MemoryStoreScope,
    MemorySystem,
    MemoryType,
)
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.sample_agents import unique_marker
from tests.e2e.baseline.toolkit.provisioning import (
    ResourceManager,
    agent_rest_client,
)

# ``memory_scope`` value that reads the whole organization's shared rows rather
# than only the rows this agent stored (the default).
ORGANIZATION_WIDE = "org"


class TestMemoryOrganizationScope:
    @pytest.mark.asyncio(loop_scope="session")
    async def test_organization_read_is_served_without_the_agents_private_row(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
    ) -> None:
        """The organization-wide read is served and omits a row the agent stored at agent scope."""
        agent = await resource_manager.provision_agent("org-scope-read")
        memories = agent_rest_client(agent, baseline_settings).agent_api_memories
        marker = unique_marker("orgread")
        await memories.create_agent_memory(
            memory=AgentMemoryCreateRequest(
                content=marker,
                system=MemorySystem.LONG_TERM.value,
                type=MemoryType.SEMANTIC.value,
                segment=MemorySegment.AGENT.value,
                thought="seeding a private row for the organization-scope read",
                scope=MemoryStoreScope.AGENT.value,
            ),
            request_options=DEFAULT_REQUEST_OPTIONS,
        )

        own_agent_rows = await memories.list_agent_memories(
            scope=MemoryListScope.AGENT.value,
            content_query=marker,
            request_options=DEFAULT_REQUEST_OPTIONS,
        )
        organization_rows = await memories.list_agent_memories(
            memory_scope=ORGANIZATION_WIDE,
            scope=MemoryListScope.ORGANIZATION.value,
            content_query=marker,
            request_options=DEFAULT_REQUEST_OPTIONS,
        )

        assert [memory.content for memory in own_agent_rows.data or []] == [marker]
        assert [memory.content for memory in organization_rows.data or []] == []
