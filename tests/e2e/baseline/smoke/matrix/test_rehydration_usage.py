"""Verify post-restart usage belongs to the cold turn."""

from __future__ import annotations

import pytest

from tests.e2e.baseline.agents import per_adapter
from tests.e2e.baseline.flaky import flaky_infra
from tests.e2e.baseline.smoke.samples.sample_agents import (
    RECALL,
    REMEMBER,
    REPLY_PROMPT,
    USAGE_EXCLUSIONS,
    unique_marker,
    usage_features,
)
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import AdapterCell, ResourceManager
from tests.e2e.baseline.toolkit.user_ops import UserOps


@pytest.mark.usefixtures("turn_diagnostics")
class TestRehydrationUsage:
    @per_adapter(
        runs_tool_loop=True,
        exclude=USAGE_EXCLUSIONS,
        prompt=REPLY_PROMPT,
        features=usage_features(),
    )
    @flaky_infra("only transient reruns")
    @pytest.mark.timeout(extra=300)  # two agent boots + two turns
    @pytest.mark.asyncio(loop_scope="session")
    async def test_restart_usage_splits_replay_and_inference(
        self,
        cell: AdapterCell,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """The post-restart turn's usage shows replayed input AND fresh-inference output.

        Adapters that cannot observe per-turn usage sit out (``USAGE_EXCLUSIONS``,
        each with its rationale); their rehydration recall is covered by
        ``test_recalls_after_rejoin``.
        """
        note = unique_marker("note")
        identity = await cell.provision(label=f"usage-{cell.adapter_id}")
        room_id = await resource_manager.provision_room(
            title=f"e2e-restart-usage-{cell.adapter_id}", participants=[identity.id]
        )

        # The first turn puts the note in durable room history.
        async with cell.run_as(identity), reply_capture(room_id) as capture:
            mid = await user_ops.send_message(
                room_id,
                REMEMBER.format(note=note),
                mention_id=identity.id,
                mention_name=identity.name,
            )
            await capture.wait_for_processed(mid, identity.id)

        # The cold trigger's server timestamp excludes all first-turn usage.
        async with cell.run_as(identity), reply_capture(room_id) as capture:
            mid = await user_ops.send_message(
                room_id, RECALL, mention_id=identity.id, mention_name=identity.name
            )
            await capture.wait_for_processed(mid, identity.id)
            (trigger,) = await user_ops.find_messages(room_id, [mid])
            assert trigger.inserted_at is not None, (
                "cold trigger has no server timestamp"
            )
            usage = await capture.usage(
                sender_id=identity.id, since=trigger.inserted_at
            )

        usage.assert_nonzero_input_and_output()
