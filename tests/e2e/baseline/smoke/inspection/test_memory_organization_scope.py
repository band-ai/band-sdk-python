"""Organization-scope memory over the agent API, for the account the run uses.

Whether the scope is reachable depends on the account that owns the
provisioned agents, which no API reports, so the run declares it
(``E2E_OWNER_IN_ORGANIZATION``). A wrong declaration fails the side that runs.
Each test is a direct REST call against a provisioned-but-never-run identity:
no LLM turn, deterministic.

The accepted write is not exercised: it would add a row every member of the
owner's real organization can read.
"""

from __future__ import annotations

import pytest

from band.client.rest import (
    DEFAULT_REQUEST_OPTIONS,
    AgentMemoryCreateRequest,
    UnprocessableEntityError,
)
from band.core.memory_types import (
    MemoryListScope,
    MemorySegment,
    MemoryStoreScope,
    MemorySystem,
    MemoryType,
    is_organization_scope_rejection,
)
from tests.e2e.baseline.scorecard import env_gated_skip
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.sample_agents import unique_marker
from tests.e2e.baseline.toolkit.provisioning import (
    ResourceManager,
    agent_rest_client,
)

OWNER_IN_ORGANIZATION = BaselineSettings().deployment.owner_in_organization

# Env-gated, so the scorecard reports the nightly's permanent skip as N/A.
owner_without_organization = env_gated_skip(
    OWNER_IN_ORGANIZATION,
    reason="E2E_OWNER_IN_ORGANIZATION is true (the rejection needs an owner in no organization)",
)
owner_in_organization = pytest.mark.skipif(
    not OWNER_IN_ORGANIZATION,
    reason="E2E_OWNER_IN_ORGANIZATION is false (the owner belongs to no organization)",
)


class TestMemoryOrganizationScope:
    @owner_without_organization
    @pytest.mark.asyncio(loop_scope="session")
    async def test_read_is_rejected_without_an_organization(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
    ) -> None:
        """A read asking for organization scope gets a real 422, not a silent empty 200."""
        agent = await resource_manager.provision_agent("org-scope-list-rejected")
        client = agent_rest_client(agent, baseline_settings)

        with pytest.raises(UnprocessableEntityError) as exc_info:
            await client.agent_api_memories.list_agent_memories(
                scope=MemoryListScope.ORGANIZATION.value,
                request_options=DEFAULT_REQUEST_OPTIONS,
            )

        assert is_organization_scope_rejection(exc_info.value.body)

    @owner_without_organization
    @pytest.mark.asyncio(loop_scope="session")
    async def test_store_is_rejected_without_an_organization(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
    ) -> None:
        """A store with organization scope 422s rather than minting an unreadable orphan row."""
        agent = await resource_manager.provision_agent("org-scope-store-rejected")
        client = agent_rest_client(agent, baseline_settings)

        with pytest.raises(UnprocessableEntityError) as exc_info:
            await client.agent_api_memories.create_agent_memory(
                memory=AgentMemoryCreateRequest(
                    content=unique_marker("orgreject"),
                    system=MemorySystem.LONG_TERM.value,
                    type=MemoryType.SEMANTIC.value,
                    segment=MemorySegment.USER.value,
                    thought="probing the organization-scope guard",
                    scope=MemoryStoreScope.ORGANIZATION.value,
                ),
                request_options=DEFAULT_REQUEST_OPTIONS,
            )

        assert "organization_id" in exc_info.value.body["error"]["details"]

    @owner_in_organization
    @pytest.mark.asyncio(loop_scope="session")
    async def test_read_serves_only_organization_rows_to_a_member(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
    ) -> None:
        """A member's organization-scope read is served and leaks no narrower-scoped row."""
        agent = await resource_manager.provision_agent("org-scope-list-served")
        client = agent_rest_client(agent, baseline_settings)

        response = await client.agent_api_memories.list_agent_memories(
            scope=MemoryListScope.ORGANIZATION.value,
            request_options=DEFAULT_REQUEST_OPTIONS,
        )

        assert {memory.scope for memory in response.data or []} <= {
            MemoryStoreScope.ORGANIZATION.value
        }
