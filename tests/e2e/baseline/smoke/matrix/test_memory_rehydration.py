"""Verify an agent can retrieve durable memory after restarting."""

from __future__ import annotations

import pytest

from band.core.memory_types import MemoryListScope
from band.core.types import Capability
from tests.e2e.baseline.agents import Adapter, per_adapter
from tests.e2e.baseline.flaky import flaky_infra
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.sample_agents import (
    MEMORY_AGENT,
    retrieve_memory_instruction,
    store_memory_instruction,
    unique_marker,
)
from tests.e2e.baseline.timeouts import SLOW_TURN_DEADLINE_S, slow_turn_budget
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.observations import MemoryTool
from tests.e2e.baseline.toolkit.provisioning import AdapterCell, ResourceManager
from tests.e2e.baseline.toolkit.user_ops import UserOps

TURN_BUDGET_S = BaselineSettings().e2e_timeout
REHYDRATION_BUDGET = slow_turn_budget(
    TURN_BUDGET_S, barriers=2, deadline_s=max(TURN_BUDGET_S, SLOW_TURN_DEADLINE_S)
)

# Cursor reports bare success and Antigravity reports labels instead of tool output.
OPAQUE_TOOL_OUTPUT_ADAPTERS = frozenset({Adapter.CURSOR_ACP, Adapter.ANTIGRAVITY_ACP})


class TestMemoryRehydration:
    @per_adapter(
        supports={Capability.MEMORY},
        **MEMORY_AGENT,
    )
    @flaky_infra("only transient failures")
    @pytest.mark.timeout(extra=REHYDRATION_BUDGET.extra_s)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_memory_survives_adapter_rehydration(
        self,
        cell: AdapterCell,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """A fresh adapter under one identity retrieves a memory from its prior run."""
        marker = unique_marker("rehydratemem")
        identity = await cell.provision(label=f"memory-rejoin-{cell.adapter_id}")
        room_id = await resource_manager.provision_room(
            title=f"e2e-cap-memory-rejoin-{cell.adapter_id}", participants=[identity.id]
        )

        async with cell.run_as(identity), reply_capture(room_id) as capture:
            mid = await user_ops.send_message(
                room_id,
                store_memory_instruction(marker),
                mention_id=identity.id,
                mention_name=identity.name,
            )
            await capture.wait_for_processed(
                mid, identity.id, deadline_s=REHYDRATION_BUDGET.deadline_s
            )
            stored_turn = await capture.memory(identity, scope=MemoryListScope.AGENT)
            store_results = await capture.tool_results(
                sender_id=identity.id, include_memory=True
            )

        store_contents = [
            call.args.get("content")
            for call in stored_turn.calls
            if call.name == MemoryTool.STORE.value
        ]
        assert any(
            isinstance(content, str) and marker in content for content in store_contents
        ), f"store tool input lost the exact marker {marker!r}: {store_contents}"
        store_results.assert_succeeded(MemoryTool.STORE.value)
        persisted_contents = [record.content for record in stored_turn.stored]
        assert any(marker in content for content in persisted_contents), (
            f"persisted memory lost the exact marker {marker!r}: {persisted_contents}; "
            f"store results: {[result.output for result in store_results.named(MemoryTool.STORE.value)]}"
        )

        retrieval_room_id = await resource_manager.provision_room(
            title=f"e2e-cap-memory-retrieve-{cell.adapter_id}",
            participants=[identity.id],
        )
        async with cell.run_as(identity), reply_capture(retrieval_room_id) as capture:
            mid = await user_ops.send_message(
                retrieval_room_id,
                retrieve_memory_instruction(marker),
                mention_id=identity.id,
                mention_name=identity.name,
            )
            replies = await capture.wait_for_reply(
                mid, identity.id, deadline_s=REHYDRATION_BUDGET.deadline_s
            )
            mem = await capture.memory(
                identity,
                scope=MemoryListScope.AGENT,
                content_query=marker,
            )
            results = await capture.tool_results(
                sender_id=identity.id, include_memory=True
            )

        # Assert the *effect* of the rehydrated recall, not how an adapter narrated it:
        # the marker coming back in the reply is what proves the fresh run reached the
        # prior run's memory. Requiring a specific ``content_query`` argument in the
        # narrated tool call instead made this hostage to per-adapter narration timing
        # (opencode reports a tool call once, on the first frame it sees, which for a
        # PENDING frame carries no arguments yet) and to whether the model chose to
        # filter server-side rather than list and read.
        replies.assert_contains_exact(marker)
        mem.calls.assert_list_called()
        mem.calls.assert_get_called()
        mem.stored.assert_stored(content=marker)
        # The checks above prove the tools fired and a matching record exists in the
        # store independently -- neither proves band_get_memory's own tool_result
        # actually carried it back during this turn. Assert that directly, where the
        # runtime reports tool output at all.
        reported = None if cell.adapter_id in OPAQUE_TOOL_OUTPUT_ADAPTERS else marker
        results.assert_succeeded(MemoryTool.GET.value, output_contains=reported)
