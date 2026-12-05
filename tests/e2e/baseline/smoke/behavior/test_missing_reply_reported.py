"""A read-only turn surfaces the missing reply and fails delivery."""

from __future__ import annotations

import band_sdk_core
import pytest

from band.client.streaming import DeliveryStatus
from band.core.types import MessageType
from tests.e2e.baseline.agents import Lane, lane
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.delivery import ScriptedTurnAdapter
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import ResourceManager, running_agent
from tests.e2e.baseline.toolkit.user_ops import UserOps


class TestMissingReplyReported:
    @lane(Lane.CORE)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_read_only_turn_is_reported_and_failed(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        agent = await resource_manager.provision_agent("missing-reply")
        room_id = await resource_manager.provision_room(participants=[agent.id])
        adapter = ScriptedTurnAdapter(lambda tools: tools.get_participants())

        async with (
            reply_capture(room_id) as capture,
            running_agent(agent, adapter, baseline_settings),
        ):
            mid = await user_ops.send_message(
                room_id,
                "Read the room participants.",
                mention_id=agent.id,
                mention_name=agent.name,
            )
            reached = await capture.wait_for_delivery(
                mid, agent.id, until={DeliveryStatus.FAILED, DeliveryStatus.PROCESSED}
            )
            errors = await capture.errors(sender_id=agent.id)
            messages = await capture.events(MessageType.TEXT, sender_id=agent.id)

        assert reached is DeliveryStatus.FAILED
        assert [error.content for error in errors] == [
            band_sdk_core.missing_reply_message()
        ]
        messages.assert_none()
