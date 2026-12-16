"""Everyone through signed Slack ingress with independent Band credentials."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from band_rest import ListAgentChatParticipantsResponse

from tests.integrations.slack.wrappingkit import (
    SlackReplyBrain,
    _make_adapter,
    _mention_event,
    _post_slack_event,
)
from tests.runtime.conftest import make_participant
from tests.testing.support import seeded_participant

FIRST = "first-band-agent"
SECOND = "second-band-agent"


def seed_credential(rest: MagicMock, identity: str) -> None:
    rest.agent_api_identity.get_agent_me = AsyncMock(
        return_value=SimpleNamespace(data=SimpleNamespace(id=identity))
    )
    rows = [
        make_participant(
            seeded_participant(agent, name=agent, handle=agent, type="Agent")
        )
        for agent in (FIRST, SECOND)
    ]
    rest.agent_api_participants.list_agent_chat_participants = AsyncMock(
        return_value=ListAgentChatParticipantsResponse(data=rows)
    )


class TestEveryoneThroughSlack:
    async def test_each_room_uses_its_bound_rest_credential(self) -> None:
        brain = SlackReplyBrain()
        first, _, _, first_rest = _make_adapter(
            inner=brain, room_ids=["first-room"], mirror_slack_context=False
        )
        second, _, _, second_rest = _make_adapter(
            inner=brain, room_ids=["second-room"], mirror_slack_context=False
        )
        seed_credential(first_rest, FIRST)
        seed_credential(second_rest, SECOND)
        await first.on_started("first", "")
        await second.on_started("second", "")
        await _post_slack_event(first, first.config.apps[0], _mention_event())
        await _post_slack_event(second, second.config.apps[0], _mention_event())
        await first.wait_idle()
        await second.wait_idle()

        tools = {call["room_id"]: call["tools"] for call in brain.invocations}
        await tools["first-room"].send_message("briefing", everyone=True)
        await tools["second-room"].send_message("briefing", everyone=True)

        first_post = (
            first_rest.agent_api_messages.create_agent_chat_message.await_args.kwargs
        )
        second_post = (
            second_rest.agent_api_messages.create_agent_chat_message.await_args.kwargs
        )
        assert first_post["chat_id"] == "first-room"
        assert second_post["chat_id"] == "second-room"
        assert [mention.id for mention in first_post["message"].mentions] == [SECOND]
        assert [mention.id for mention in second_post["message"].mentions] == [FIRST]

        second_rest.agent_api_identity.get_agent_me.side_effect = RuntimeError(
            "credential replaced"
        )
        with pytest.raises(RuntimeError, match="credential replaced"):
            await tools["second-room"].send_message("follow-up", everyone=True)
        second_rest.agent_api_messages.create_agent_chat_message.assert_awaited_once()

        await tools["second-room"].send_message(
            "Named", [{"id": FIRST, "handle": FIRST}]
        )
        assert second_rest.agent_api_identity.get_agent_me.await_count == 2
        named_post = (
            second_rest.agent_api_messages.create_agent_chat_message.await_args.kwargs[
                "message"
            ]
        )
        assert named_post.model_dump(exclude_unset=True) == {
            "content": "Named",
            "mentions": [{"id": FIRST, "handle": FIRST}],
        }
