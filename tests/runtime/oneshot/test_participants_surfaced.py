"""OneShotInvoker: surfacing room participants to the adapter."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from band_rest import ListAgentChatParticipantsResponse

from band.runtime.formatters import build_participants_message
from tests.runtime.conftest import make_link_mock, make_participant, platform_msg
from tests.runtime.oneshot.kit import make_adapter_mock, make_invoker, msg_body
from tests.testing.support import seeded_participant

# ---------------------------------------------------------------------------
# Participant roster surfaced to the model
#
# The long-running path treats "no prior roster sent yet" as changed (see
# ExecutionContext.participants_changed, which delegates to
# band_sdk_core.ParticipantRoster.changed() -- True before the first
# mark_sent()), so a room's very first message already carries the roster via
# `participants_msg`. OneShotInvoker has no cross-call state to diff
# against, so every invocation is that same "first time" case — it should
# always build and pass the current roster, never a hardcoded None.
# ---------------------------------------------------------------------------


class TestParticipantsSurfaced:
    async def test_participants_msg_reflects_current_roster(self) -> None:
        participants = [
            {"id": "user-1", "name": "Alice", "type": "User", "handle": "alice"},
            {"id": "agent-2", "name": "Bot2", "type": "Agent", "handle": "bot2"},
        ]
        link = make_link_mock(
            participants=participants,
            next_messages=[platform_msg("msg-1"), None],
        )
        adapter = make_adapter_mock()
        invoker = await make_invoker(link, adapter)

        await invoker.handle_event(msg_body())

        adapter.on_event.assert_awaited_once()
        inp = adapter.received_input
        assert inp.participants_msg == build_participants_message(participants)

    async def test_participants_msg_none_when_room_has_no_other_participants(
        self,
    ) -> None:
        """Even an empty roster is a deliberate 'no one else here' statement,
        not an absent one — the model shouldn't have to call a tool to learn
        it's alone in the room.
        """
        link = make_link_mock(
            participants=[],
            next_messages=[platform_msg("msg-1"), None],
        )
        adapter = make_adapter_mock()
        invoker = await make_invoker(link, adapter)

        await invoker.handle_event(msg_body())

        inp = adapter.received_input
        assert inp.participants_msg == build_participants_message([])
        assert inp.tools.agent_id == "agent-1"

    async def test_everyone_reads_beyond_the_empty_turn_roster(self) -> None:
        link = make_link_mock(
            participants=[], next_messages=[platform_msg("msg-1"), None]
        )
        adapter = make_adapter_mock()
        invoker = await make_invoker(link, adapter)
        read = link.rest.agent_api_participants.list_agent_chat_participants
        initial = read.return_value
        refreshed = ListAgentChatParticipantsResponse(
            data=[
                make_participant(
                    seeded_participant(
                        identity, name=identity, handle=identity, type="Agent"
                    )
                )
                for identity in ("agent-1", "agent-2")
            ]
        )
        read.side_effect = [initial, refreshed]
        post = link.rest.agent_api_messages.create_agent_chat_message = AsyncMock(
            return_value=SimpleNamespace(data=SimpleNamespace(id="sent"))
        )

        await invoker.handle_event(msg_body())
        result = await adapter.received_input.tools.send_message(
            "briefing", everyone=True
        )

        assert result.id == "sent"
        assert [
            mention.id for mention in post.await_args.kwargs["message"].mentions
        ] == ["agent-2"]
