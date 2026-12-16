"""Compare Everyone with an explicit send in durable history and delivery."""

from __future__ import annotations

import asyncio

import pytest

from band.client.rest import AsyncRestClient, ChatMessage, aclose_rest_client
from band.runtime.capabilities import FeatureFlag
from band.runtime.tools.agent import AgentTools
from band.runtime.tools.human import HumanTools
from tests.e2e.baseline.agents import Lane, lane
from tests.e2e.baseline.scorecard import env_gated_skip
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

    @lane(Lane.CORE)
    @env_gated_skip(
        not BaselineSettings().deployment.file_transfer,
        reason="E2E_FILE_TRANSFER is not true (ff_file_transfer is on-prem-only)",
    )
    @pytest.mark.asyncio(loop_scope="session")
    async def test_send_room_file_addresses_everyone_but_sender(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        sender = await resource_manager.provision_agent("everyone-file-sender")
        sender_rest = agent_rest_client(sender, baseline_settings)
        try:
            me = (await sender_rest.agent_api_identity.get_agent_me()).data
            if not (me.feature_flags or {}).get(FeatureFlag.FILE_TRANSFER):
                pytest.skip(f"Deployment does not enable {FeatureFlag.FILE_TRANSFER}")

            first = await resource_manager.provision_agent("everyone-file-first")
            second = await resource_manager.provision_agent("everyone-file-second")
            room_id = await resource_manager.provision_room(
                participants=[sender.id, first.id, second.id]
            )
            recipients = {await user_ops.whoami(), first.id, second.id}
            assert set(await user_ops.list_participant_ids(room_id)) == {
                sender.id,
                *recipients,
            }
            roster = await AgentTools(room_id, sender_rest).get_participants_snapshot()
            named = [
                participant.id for participant in roster if participant.id in recipients
            ]
            tools = AgentTools(
                room_id,
                sender_rest,
                [participant.model_dump() for participant in roster],
                agent_id=sender.id,
            )
            first_adapter = ScriptedTurnAdapter(
                lambda tools: tools.no_reply(), lambda tools: tools.no_reply()
            )
            second_adapter = ScriptedTurnAdapter(
                lambda tools: tools.no_reply(), lambda tools: tools.no_reply()
            )
            content, filename = "The briefing is ready.", "briefing.txt"
            async with (
                reply_capture(room_id) as capture,
                running_agent(first, first_adapter, baseline_settings),
                running_agent(second, second_adapter, baseline_settings),
            ):
                everyone = await tools.send_room_file(content, filename, everyone=True)
                await asyncio.gather(
                    capture.wait_for_processed(everyone["message_id"], first.id),
                    capture.wait_for_processed(everyone["message_id"], second.id),
                )
                control = await tools.send_room_file(content, filename, mentions=named)
                await asyncio.gather(
                    capture.wait_for_processed(control["message_id"], first.id),
                    capture.wait_for_processed(control["message_id"], second.id),
                )
        finally:
            await aclose_rest_client(sender_rest)

        assert everyone["message_id"] != control["message_id"]
        history = {
            message.id: message
            for message in await user_ops.find_messages(
                room_id, [everyone["message_id"], control["message_id"]]
            )
        }
        expanded = history[everyone["message_id"]]
        explicit = history[control["message_id"]]
        assert expanded.sender_id == explicit.sender_id == sender.id
        assert expanded.message_type == explicit.message_type
        assert expanded.content == explicit.content
        assert participant_ids(expanded) == participant_ids(explicit) == recipients
        assert [attachment.id for attachment in expanded.attachments or []] == [
            everyone["attachment"]["id"]
        ]
        assert [attachment.id for attachment in explicit.attachments or []] == [
            control["attachment"]["id"]
        ]
        for recipient in (first, second):
            rest = agent_rest_client(recipient, baseline_settings)
            try:
                reader = AgentTools(room_id, rest, agent_id=recipient.id)
                received = await asyncio.gather(
                    reader.read_room_file(everyone["attachment"]["id"]),
                    reader.read_room_file(control["attachment"]["id"]),
                )
                assert received[0] == received[1]
                assert received[0]["text"] == content
            finally:
                await aclose_rest_client(rest)

    @lane(Lane.CORE)
    @pytest.mark.asyncio(loop_scope="session")
    @pytest.mark.parametrize("acting", [False, True], ids=["human-only", "dual-scope"])
    async def test_my_chat_message_leaves_out_owner_and_acting_agent(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
        baseline_user_client: AsyncRestClient,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
        acting: bool,
    ) -> None:
        first = await resource_manager.provision_agent("owner-everyone-first")
        second = await resource_manager.provision_agent("owner-everyone-second")
        room_id = await resource_manager.provision_room(
            participants=[first.id, second.id]
        )
        owner_id = await user_ops.whoami()
        assert set(await user_ops.list_participant_ids(room_id)) == {
            owner_id,
            first.id,
            second.id,
        }

        room = (
            await baseline_user_client.human_api_participants.list_my_chat_participants(
                room_id
            )
        )
        recipients = {second.id} if acting else {first.id, second.id}
        named = ",".join(
            participant.name
            for participant in room.data
            if participant.id in recipients
        )
        content = "The owner briefing is ready."
        first_adapter = ScriptedTurnAdapter(
            lambda tools: tools.no_reply(), lambda tools: tools.no_reply()
        )
        second_adapter = ScriptedTurnAdapter(
            lambda tools: tools.no_reply(), lambda tools: tools.no_reply()
        )

        rest = agent_rest_client(first, baseline_settings)

        async def caller_id() -> str:
            return (await rest.agent_api_identity.get_agent_me()).data.id

        try:
            tools = HumanTools(
                baseline_user_client, acting_agent_id=caller_id if acting else None
            )
            async with (
                reply_capture(room_id) as capture,
                running_agent(first, first_adapter, baseline_settings),
                running_agent(second, second_adapter, baseline_settings),
            ):
                expanded = (
                    await tools.send_my_chat_message(room_id, content, everyone=True)
                ).data
                explicit = (
                    await tools.send_my_chat_message(room_id, content, named)
                ).data
                await asyncio.gather(
                    *(
                        capture.wait_for_processed(message.id, recipient)
                        for message in (expanded, explicit)
                        for recipient in recipients
                    )
                )
        finally:
            await aclose_rest_client(rest)

        assert expanded.id != explicit.id
        assert {recipient.id for recipient in expanded.recipients} == recipients
        assert expanded.recipients == explicit.recipients
        history = {
            message.id: message
            for message in await user_ops.find_messages(
                room_id, [expanded.id, explicit.id]
            )
        }
        everyone_message = history[expanded.id]
        named_message = history[explicit.id]
        assert everyone_message.sender_id == named_message.sender_id == owner_id
        assert {everyone_message.chat_room_id, named_message.chat_room_id} <= {
            None,
            room_id,
        }
        assert everyone_message.message_type == named_message.message_type
        assert everyone_message.content == named_message.content
        assert (
            participant_ids(everyone_message)
            == participant_ids(named_message)
            == recipients
        )
        assert everyone_message.attachments == named_message.attachments
