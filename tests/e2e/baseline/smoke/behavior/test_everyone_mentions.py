"""Compare Everyone with an explicit send in durable history and delivery."""

from __future__ import annotations

import asyncio

import pytest

from band.client.rest import ChatMessage, aclose_rest_client
from band.runtime.tools.agent import AgentTools
from tests.e2e.baseline.agents import Lane, lane
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.delivery import ScriptedTurnAdapter
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import (
    ResourceManager,
    agent_rest_client,
    running_agent,
)
from tests.e2e.baseline.toolkit.user_ops import UserOps


def participant_ids(message: ChatMessage) -> set[str]:
    assert message.metadata is not None
    extras = message.metadata.model_extra or {}
    return {entry["id"] for entry in extras["mentions"] if entry["kind"] == "mention"}


class TestEveryoneMentions:
    @lane(Lane.CORE)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_send_message_addresses_everyone_but_sender(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        sender = await resource_manager.provision_agent("everyone-sender")
        first = await resource_manager.provision_agent("everyone-first")
        second = await resource_manager.provision_agent("everyone-second")
        room_id = await resource_manager.provision_room(
            participants=[sender.id, first.id, second.id]
        )
        recipients = [await user_ops.whoami(), first.id, second.id]
        assert set(await user_ops.list_participant_ids(room_id)) == {
            sender.id,
            *recipients,
        }
        content = "The room briefing is ready."
        first_adapter = ScriptedTurnAdapter(
            lambda tools: tools.no_reply(), lambda tools: tools.no_reply()
        )
        second_adapter = ScriptedTurnAdapter(
            lambda tools: tools.no_reply(), lambda tools: tools.no_reply()
        )

        rest = agent_rest_client(sender, baseline_settings)
        try:
            tools = AgentTools(room_id, rest, agent_id=sender.id)
            roster = await tools.get_participants_snapshot()
            named = [
                participant.id for participant in roster if participant.id in recipients
            ]
            tools = AgentTools(
                room_id,
                rest,
                [participant.model_dump() for participant in roster],
                agent_id=sender.id,
            )
            async with (
                reply_capture(room_id) as capture,
                running_agent(first, first_adapter, baseline_settings),
                running_agent(second, second_adapter, baseline_settings),
            ):
                everyone = await tools.send_message(content, everyone=True)
                await asyncio.gather(
                    capture.wait_for_processed(everyone.id, first.id),
                    capture.wait_for_processed(everyone.id, second.id),
                )
                control = await tools.send_message(content, named)
                await asyncio.gather(
                    capture.wait_for_processed(control.id, first.id),
                    capture.wait_for_processed(control.id, second.id),
                )
        finally:
            await aclose_rest_client(rest)

        assert everyone.id != control.id
        assert {recipient.id for recipient in everyone.recipients} == set(recipients)
        assert everyone.recipients == control.recipients
        history = {
            message.id: message
            for message in await user_ops.find_messages(
                room_id, [everyone.id, control.id]
            )
        }
        expanded = history[everyone.id]
        explicit = history[control.id]
        assert expanded.sender_id == explicit.sender_id == sender.id
        assert {expanded.chat_room_id, explicit.chat_room_id} <= {None, room_id}
        assert expanded.message_type == explicit.message_type
        assert expanded.content == explicit.content
        assert participant_ids(expanded) == participant_ids(explicit) == set(recipients)
        assert [attachment.id for attachment in expanded.attachments or []] == [
            attachment.id for attachment in explicit.attachments or []
        ]
