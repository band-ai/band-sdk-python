"""Agent Everyone sends through the ordinary room-message boundary."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from band_rest import ListAgentChatParticipantsResponse
from band_rest.errors import ForbiddenError

from band.client.rest import AsyncRestClient, UnprocessableEntityError
from band.core.exceptions import BandToolError, MessagePostError, MessagePostKind
from band.runtime.participants import (
    BOTH_AUDIENCES_ERROR,
    NO_ONE_ELSE_ERROR,
    UNKNOWN_SENDER_ERROR,
)
from band.runtime.tools.agent import AgentTools
from tests.runtime.conftest import make_participant


def participant(identity: str) -> dict[str, str]:
    return {"id": identity, "name": identity, "handle": identity, "type": "Agent"}


class TestEveryoneSendMessage:
    async def test_everyone_and_explicit_mentions_submit_the_same_request(
        self, mock_rest_client: MagicMock
    ) -> None:
        roster = [participant(identity) for identity in ("alice", "me", "bob")]
        read = mock_rest_client.agent_api_participants.list_agent_chat_participants
        read.return_value = ListAgentChatParticipantsResponse(
            data=[make_participant(row) for row in roster]
        )
        tools = AgentTools(
            "room", mock_rest_client, roster + [participant("stale")], agent_id="me"
        )
        post = mock_rest_client.agent_api_messages.create_agent_chat_message

        expanded = await tools.send_message("hi @everyone", everyone=True)
        named = await tools.send_message("hi @everyone", ["alice", "bob"])

        assert expanded is named
        assert post.await_count == 2
        assert post.await_args_list[0] == post.await_args_list[1]
        assert post.await_args.kwargs["message"].model_dump(exclude_unset=True) == {
            "content": "hi @everyone",
            "mentions": [
                {"id": "alice", "handle": "alice"},
                {"id": "bob", "handle": "bob"},
            ],
        }
        read.assert_awaited_once()

    @pytest.mark.parametrize("flag", ["true", 1, None])
    async def test_typed_send_refuses_non_booleans(
        self, mock_rest_client: MagicMock, flag: Any
    ) -> None:
        tools = AgentTools("room", mock_rest_client, agent_id="me")

        with pytest.raises(BandToolError, match="everyone must be a boolean"):
            await tools.send_message("hi", everyone=flag)

        mock_rest_client.agent_api_participants.list_agent_chat_participants.assert_not_awaited()
        mock_rest_client.agent_api_messages.create_agent_chat_message.assert_not_awaited()

    async def test_marked_partial_roster_is_refused(
        self, mock_rest_client: MagicMock
    ) -> None:
        mock_rest_client.agent_api_participants.list_agent_chat_participants.return_value = ListAgentChatParticipantsResponse.model_validate(
            {
                "data": [
                    make_participant(participant(identity))
                    for identity in ("me", "alice")
                ],
                "metadata": {"total_pages": 2},
            }
        )
        tools = AgentTools("room", mock_rest_client, agent_id="me")

        with pytest.raises(ValueError, match="incomplete"):
            await tools.send_message("hi", everyone=True)

        mock_rest_client.agent_api_messages.create_agent_chat_message.assert_not_awaited()

    @pytest.mark.parametrize(
        ("ids", "sender", "error", "reason"),
        [
            ([], "me", ValueError, "missing or empty"),
            (["me", "alice", " "], "me", ValueError, "empty identity"),
            (["me", "alice", "alice"], "me", ValueError, "duplicate identities"),
            (["alice", "bob"], "me", ValueError, "verify room participants"),
            (["me", "alice"], None, BandToolError, UNKNOWN_SENDER_ERROR),
            (["me"], "me", BandToolError, NO_ONE_ELSE_ERROR),
        ],
    )
    async def test_unverified_or_empty_audience_never_posts(
        self,
        mock_rest_client: MagicMock,
        ids: list[str],
        sender: str | None,
        error: type[Exception],
        reason: str,
    ) -> None:
        mock_rest_client.agent_api_participants.list_agent_chat_participants.return_value = ListAgentChatParticipantsResponse(
            data=[make_participant(participant(identity)) for identity in ids]
        )

        with pytest.raises(error, match=reason):
            await AgentTools("room", mock_rest_client, agent_id=sender).send_message(
                "hi", everyone=True
            )

        mock_rest_client.agent_api_messages.create_agent_chat_message.assert_not_awaited()

    async def test_mixed_audience_does_not_read_membership(
        self, mock_rest_client: MagicMock
    ) -> None:
        tools = AgentTools("room", mock_rest_client, agent_id="me")
        with pytest.raises(BandToolError, match=BOTH_AUDIENCES_ERROR):
            await tools.send_message("hi", ["alice"], everyone=True)
        mock_rest_client.agent_api_participants.list_agent_chat_participants.assert_not_awaited()
        mock_rest_client.agent_api_messages.create_agent_chat_message.assert_not_awaited()

    async def test_read_failure_propagates(self, mock_rest_client: MagicMock) -> None:
        error = TimeoutError("membership unavailable")
        mock_rest_client.agent_api_participants.list_agent_chat_participants.side_effect = error
        tools = AgentTools("room", mock_rest_client, agent_id="me")

        with pytest.raises(TimeoutError) as raised:
            await tools.send_message("hi", everyone=True)

        assert raised.value is error
        mock_rest_client.agent_api_messages.create_agent_chat_message.assert_not_awaited()

    async def test_departed_member_is_refused_and_a_new_call_reads_again(
        self, mock_rest_client: MagicMock
    ) -> None:
        read = mock_rest_client.agent_api_participants.list_agent_chat_participants
        read.side_effect = [
            ListAgentChatParticipantsResponse(
                data=[make_participant(participant(identity)) for identity in ids]
            )
            for ids in (("me", "departed"), ("me", "joined"))
        ]
        post = mock_rest_client.agent_api_messages.create_agent_chat_message
        post.side_effect = [
            UnprocessableEntityError(
                body={"error": {"message": "mentioned_participant_not_in_room"}}
            ),
            post.return_value,
        ]
        tools = AgentTools("room", mock_rest_client, agent_id="me")

        with pytest.raises(MessagePostError) as raised:
            await tools.send_message("hi", everyone=True)

        assert raised.value.kind is MessagePostKind.MENTION_NOT_IN_ROOM
        assert post.await_count == 1
        await tools.send_message("hi", everyone=True)
        assert [
            call.kwargs["message"].mentions[0].id for call in post.await_args_list
        ] == ["departed", "joined"]
        assert read.await_count == 2

    @pytest.mark.parametrize("name", ["everyone", "all"])
    async def test_literal_and_named_handles_stay_ordinary(
        self, mock_rest_client: MagicMock, name: str
    ) -> None:
        tools = AgentTools(
            "room",
            mock_rest_client,
            [participant(name), participant("other")],
            agent_id="me",
        )

        await tools.send_message("hello @everyone", [name])

        sent = mock_rest_client.agent_api_messages.create_agent_chat_message.await_args.kwargs[
            "message"
        ]
        assert sent.model_dump(exclude_unset=True) == {
            "content": "hello @everyone",
            "mentions": [{"id": name, "handle": name}],
        }
        mock_rest_client.agent_api_participants.list_agent_chat_participants.assert_not_awaited()

    async def test_generic_dispatch_selects_everyone(
        self, mock_rest_client: MagicMock
    ) -> None:
        mock_rest_client.agent_api_participants.list_agent_chat_participants.return_value = ListAgentChatParticipantsResponse(
            data=[
                make_participant(participant(identity)) for identity in ("me", "alice")
            ]
        )
        tools = AgentTools("room", mock_rest_client, agent_id="me")
        result = await tools.execute_tool_call_structured(
            "band_send_message", {"content": "hi", "everyone": True}
        )

        assert result.ok
        sent = mock_rest_client.agent_api_messages.create_agent_chat_message.await_args.kwargs[
            "message"
        ]
        assert [mention.id for mention in sent.mentions] == ["alice"]

    @pytest.mark.parametrize("flag", ["true", "false", 1, 0])
    async def test_generic_dispatch_rejects_non_boolean_audiences(
        self, mock_rest_client: MagicMock, flag: Any
    ) -> None:
        tools = AgentTools(
            "room", mock_rest_client, [participant("alice")], agent_id="me"
        )
        outcome = await tools.execute_tool_call_structured(
            "band_send_message",
            {"content": "hi", "mentions": ["alice"], "everyone": flag},
        )

        assert not outcome.ok
        assert outcome.error_message is not None
        assert "everyone: Input should be a valid boolean" in outcome.error_message
        mock_rest_client.agent_api_participants.list_agent_chat_participants.assert_not_awaited()
        mock_rest_client.agent_api_messages.create_agent_chat_message.assert_not_awaited()

    async def test_protocol_refusal_uses_the_same_payload_and_error_as_an_explicit_send(
        self, mock_rest_client: MagicMock
    ) -> None:
        rows = [participant(identity) for identity in ("me", "alice")]
        mock_rest_client.agent_api_participants.list_agent_chat_participants.return_value = ListAgentChatParticipantsResponse(
            data=[make_participant(row) for row in rows]
        )
        refusal = ForbiddenError(
            body={"error": {"message": "Room protocol refused the message"}}
        )
        post = mock_rest_client.agent_api_messages.create_agent_chat_message
        post.side_effect = refusal
        tools = AgentTools("room", mock_rest_client, rows, agent_id="me")

        with pytest.raises(ForbiddenError) as everyone:
            await tools.send_message("hi", everyone=True)
        with pytest.raises(ForbiddenError) as named:
            await tools.send_message("hi", ["alice"])

        assert everyone.value is named.value is refusal
        assert post.await_count == 2
        assert post.await_args_list[0] == post.await_args_list[1]

    @pytest.mark.looptime
    async def test_transport_retry_keeps_submitted_ids_and_lost_response_surfaces(
        self,
    ) -> None:
        requests: list[tuple[str, bytes]] = []

        def platform(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, request.content))
            match [method for method, _ in requests]:
                case ["GET"]:
                    rows = [
                        make_participant(participant(identity)).model_dump(mode="json")
                        for identity in ("me", "alice")
                    ]
                    return httpx.Response(200, json={"data": rows})
                case ["GET", "POST"]:
                    return httpx.Response(503)
                case ["GET", "POST", "POST"]:
                    raise httpx.ReadTimeout("response lost", request=request)
                case _:
                    pytest.fail(
                        f"Unexpected request {request.method} {request.url.path}"
                    )

        async with httpx.AsyncClient(transport=httpx.MockTransport(platform)) as http:
            rest = AsyncRestClient(
                base_url="https://test.invalid", api_key="fixture", httpx_client=http
            )
            with pytest.raises(httpx.ReadTimeout, match="response lost"):
                await AgentTools("room", rest, agent_id="me").send_message(
                    "hi", everyone=True
                )

        assert [method for method, _ in requests] == ["GET", "POST", "POST"]
        assert requests[1] == requests[2]
        assert json.loads(requests[1][1]) == {
            "message": {
                "content": "hi",
                "mentions": [{"id": "alice", "handle": "alice"}],
            }
        }
