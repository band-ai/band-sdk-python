"""Drive a real cold adapter with a settled note authored by another agent."""

from __future__ import annotations

from unittest.mock import patch

from band.core.types import AgentInput, MessageType
from tests.e2e.baseline.smoke.samples.sample_agents import unique_marker
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import (
    AdapterCell,
    agent_rest_client,
    running_agent,
)
from tests.e2e.baseline.toolkit.user_ops import UserOps


async def rehydrate_peer_note(
    cell: AdapterCell,
    user_ops: UserOps,
    reply_capture: CaptureFactory,
) -> None:
    """A settled peer note reaches the cold adapter through bootstrap history."""
    recipient = await cell.provision()
    peer = await cell.resources.provision_agent("history-peer")
    room_id = await cell.resources.provision_room(participants=[recipient.id, peer.id])
    note = unique_marker("note")
    note_id = await cell.resources.peer(peer).send_message(
        room_id, note, mention_id=recipient.id, mention_name=recipient.name
    )

    # Settle the fixture note before starting the recipient. This makes it
    # history for the first turn instead of an original drained from /next.
    messages = agent_rest_client(recipient, cell.settings).agent_api_messages
    await messages.mark_agent_message_processing(chat_id=room_id, id=note_id)
    await messages.mark_agent_message_processed(chat_id=room_id, id=note_id)

    adapter = cell.build()
    original = adapter.on_event
    bootstrap_peer_text: dict[str, tuple[str, ...]] = {}

    async def observe(inp: AgentInput) -> None:
        if inp.is_session_bootstrap:
            bootstrap_peer_text[inp.msg.id] = tuple(
                entry["content"] or ""
                for entry in inp.history.raw
                if entry["role"] == "assistant"
                and entry["message_type"] == MessageType.TEXT
            )
        await original(inp)

    with (
        patch.object(adapter, "on_event", observe),
        cell.resources.track_running(recipient.id),
    ):
        async with (
            reply_capture(room_id) as capture,
            running_agent(recipient, adapter, cell.settings),
        ):
            trigger_id = await user_ops.send_message(
                room_id,
                "Please say hello.",
                mention_id=recipient.id,
                mention_name=recipient.name,
            )
            await capture.wait_for_processed(trigger_id, recipient.id)

    assert trigger_id in bootstrap_peer_text, "the trigger was not the bootstrap turn"
    assert any(note in content for content in bootstrap_peer_text[trigger_id]), (
        f"the bootstrap input was missing the peer note {note!r}"
    )
