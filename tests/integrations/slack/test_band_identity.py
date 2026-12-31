"""Slack tool identity across Band and Slack ingress."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from band.client.rest import ChatParticipant
from band.runtime.execution.cycle import TurnScope
from band.runtime.tools.agent import AgentTools
from tests.integrations.slack.wrappingkit import (
    SlackReplyBrain,
    _agent_input_with_history,
    _make_adapter,
    _mention_event,
    _post_slack_event,
    _slack_bootstrap_task_event,
)


class TestBandIdentity:
    @pytest.mark.parametrize(
        ("agent_id", "sender_id"), [("room-agent", "room-agent"), (" ", None)]
    )
    async def test_wrapped_tools_keep_the_room_agent(
        self, agent_id: str, sender_id: str | None
    ) -> None:
        brain = SlackReplyBrain()
        adapter, _, _, rest = _make_adapter(inner=brain)
        rest.agent_api_identity.get_agent_me = AsyncMock()
        base = AgentTools("room-1", rest, agent_id=agent_id)
        observer = AsyncMock()
        base._activity_observer = observer
        base._scope = TurnScope(control_revision=0)
        base._scope.admit()
        await adapter.on_started("bridge", "")

        await adapter.on_event(
            _agent_input_with_history(
                room_id="room-1",
                raw_history=[_slack_bootstrap_task_event()],
                bootstrap=True,
                tools=base,
            )
        )
        wrapped = brain.invocations[0]["tools"]

        assert wrapped.agent_id == agent_id
        assert await wrapped._get_sender_id() == sender_id
        rest.agent_api_identity.get_agent_me.assert_not_awaited()
        assert wrapped.turn is base.turn
        assert wrapped._activity_observer is observer
        assert wrapped._scope is base._scope

    @pytest.mark.parametrize(
        ("agent_id", "sender_id"),
        [
            ("first-band-agent", "first-band-agent"),
            ("second-band-agent", "second-band-agent"),
            (" ", None),
        ],
    )
    async def test_slack_event_uses_the_bound_rest_identity(
        self, agent_id: str, sender_id: str | None
    ) -> None:
        brain = SlackReplyBrain()
        adapter, _, clients, rest = _make_adapter(
            inner=brain, mirror_slack_context=False
        )
        app = adapter.config.apps[0]
        rest.agent_api_identity.get_agent_me = AsyncMock(
            return_value=SimpleNamespace(data=SimpleNamespace(id=agent_id))
        )
        await adapter.on_started("bridge", "")

        response = await _post_slack_event(adapter, app, _mention_event(user="U1"))
        assert response.status_code == 200
        await adapter.wait_idle()
        tools = brain.invocations[0]["tools"]

        rest.agent_api_identity.get_agent_me.assert_not_awaited()
        rest.agent_api_messages.create_agent_chat_message.assert_not_awaited()
        clients[app.slug].chat_postMessage.assert_awaited_once()
        assert await tools._get_sender_id() == sender_id

    async def test_slack_event_never_suggests_the_bridge_itself(self) -> None:
        brain = SlackReplyBrain()
        adapter, _, _, rest = _make_adapter(
            inner=brain, bridge_agent_id="bridge", inject_rest=False
        )
        rest.agent_api_identity.get_agent_me = AsyncMock()
        rest.agent_api_participants.list_agent_chat_participants = AsyncMock(
            return_value=SimpleNamespace(
                data=[
                    ChatParticipant(
                        id=name,
                        name=name,
                        type="Agent",
                        role="member",
                        status="active",
                        handle=name,
                    )
                    for name in ("bridge", "peer")
                ]
            )
        )
        await adapter.on_started("bridge", "")

        await _post_slack_event(
            adapter, adapter.config.apps[0], _mention_event(user="U1")
        )
        await adapter.wait_idle()
        tools = brain.invocations[0]["tools"]
        await tools.get_participants()

        assert tools.available_mention_handles() == ["peer"]
        assert await tools._get_sender_id() == "bridge"
        rest.agent_api_identity.get_agent_me.assert_not_awaited()

    async def test_slack_event_propagates_identity_read_failure(self) -> None:
        brain = SlackReplyBrain()
        adapter, _, _, rest = _make_adapter(inner=brain, mirror_slack_context=False)
        app = adapter.config.apps[0]
        rest.agent_api_identity.get_agent_me = AsyncMock(
            side_effect=RuntimeError("denied")
        )
        await adapter.on_started("bridge", "")

        await _post_slack_event(adapter, app, _mention_event(user="U1"))
        await adapter.wait_idle()
        tools = brain.invocations[0]["tools"]

        with pytest.raises(RuntimeError, match="denied"):
            await tools._get_sender_id()
        rest.agent_api_messages.create_agent_chat_message.assert_not_awaited()
