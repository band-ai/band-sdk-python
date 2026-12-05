"""A cold adapter drains messages queued while its identity was offline."""

from __future__ import annotations

import pytest

from tests.e2e.baseline.agents import per_adapter
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.sample_agents import REPLY_PROMPT
from tests.e2e.baseline.timeouts import slow_turn_budget
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import AdapterCell
from tests.e2e.baseline.toolkit.user_ops import UserOps

BUDGET = slow_turn_budget(BaselineSettings().e2e_timeout, barriers=1)


class TestOfflineDelivery:
    @per_adapter(prompt=REPLY_PROMPT)
    @pytest.mark.timeout(extra=BUDGET.extra_s)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_cold_boot_processes_offline_message(
        self,
        cell: AdapterCell,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        identity = await cell.provision()
        room_id = await cell.resources.provision_room(participants=[identity.id])

        # Without a running adapter the message can only be picked up on boot.
        offline_id = await user_ops.send_message(
            room_id,
            "Please say hello when you come online.",
            mention_id=identity.id,
            mention_name=identity.name,
        )
        async with reply_capture(room_id) as capture, cell.run_as(identity):
            await capture.wait_for_processed(
                offline_id, identity.id, deadline_s=BUDGET.deadline_s
            )
