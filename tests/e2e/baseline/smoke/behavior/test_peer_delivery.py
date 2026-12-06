"""Deliver a peer request and a user follow-up through the live platform."""

from __future__ import annotations

import pytest

from tests.e2e.baseline.agents import Lane, lane
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.delivery import ScriptedTurnAdapter
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import ResourceManager, running_agent
from tests.e2e.baseline.toolkit.user_ops import UserOps


class TestPeerDelivery:
    @lane(Lane.CORE)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_peer_message_reaches_the_agent(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        agent = await resource_manager.provision_agent("peer-recipient")
        peer = await resource_manager.provision_agent("peer-sender")
        room_id = await resource_manager.provision_room(
            participants=[agent.id, peer.id]
        )
        acknowledgment = "The peer request reached the agent."
        adapter = ScriptedTurnAdapter(
            lambda tools: tools.send_message(acknowledgment, mentions=[peer.id]),
            lambda tools: tools.no_reply("The user follow-up was handled."),
        )

        async with (
            reply_capture(room_id) as capture,
            running_agent(agent, adapter, baseline_settings),
        ):
            peer_message = await resource_manager.peer(peer).send_message(
                room_id,
                "Confirm that you received this peer request.",
                mention_id=agent.id,
                mention_name=agent.name,
            )
            replies = await capture.wait_for_reply(peer_message, agent.id)
            replies.assert_routed_value(peer.id, acknowledgment)

            follow_up = await user_ops.send_message(
                room_id,
                "Acknowledge this follow-up without posting.",
                mention_id=agent.id,
                mention_name=agent.name,
            )
            await capture.wait_for_processed(follow_up, agent.id)
