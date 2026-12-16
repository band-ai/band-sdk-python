"""Resolve every room-file recipient before performing any upload."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import ANY, MagicMock, call

import httpx
import pytest
from band_rest import ListAgentChatParticipantsResponse, MessageSentResponse

from band.client.rest import AsyncRestClient, UnprocessableEntityError
from band.core.exceptions import BandToolError, MessagePostError, MessagePostKind
from band.runtime.participants import (
    BOTH_AUDIENCES_ERROR,
    NO_ONE_ELSE_ERROR,
    UNKNOWN_SENDER_ERROR,
)
from band.runtime.tools import DEFAULT_FILE_CAPTION, MAX_SEND_CONTENT_BYTES, BandTool
from band.runtime.tools.agent import AgentTools
from tests.runtime.conftest import make_participant
from tests.runtime.tooltests.kit import _attachment, _posted_message
from tests.testing.support import seeded_participant


def roster(*ids: str, **metadata: Any) -> ListAgentChatParticipantsResponse:
    return ListAgentChatParticipantsResponse.model_validate(
        {
            "data": [
                make_participant(seeded_participant(identity, handle=identity))
                for identity in ids
            ],
            **metadata,
        }
    )


def assert_no_send(rest: MagicMock) -> None:
    assert rest.agent_api_files.upload_agent_chat_file.call_args_list == []
    assert rest.agent_api_messages.create_agent_chat_message.call_args_list == []


class TestEveryoneRoomFile:
    async def test_expands_before_upload_with_one_read(
        self, mock_rest_client: MagicMock
    ) -> None:
        initial = roster("alice", "me", "bob")
        after_join = roster("alice", "me", "bob", "late")
        read = mock_rest_client.agent_api_participants.list_agent_chat_participants
        read.side_effect = [initial, after_join]
        attachment = _attachment()
        upload = mock_rest_client.agent_api_files.upload_agent_chat_file
        upload.return_value.data = attachment
        post = mock_rest_client.agent_api_messages.create_agent_chat_message
        post.return_value.data = MessageSentResponse(
            id="msg-123", success=True, recipients=[]
        )
        order = MagicMock()
        order.attach_mock(read, "participants")
        order.attach_mock(upload, "upload")
        order.attach_mock(
            mock_rest_client.agent_api_messages.create_agent_chat_message, "post"
        )
        tools = AgentTools(
            "room",
            mock_rest_client,
            [p.model_dump() for p in initial.data or []],
            agent_id="me",
        )

        everyone = await tools.send_room_file("hi", "f.txt", everyone=True)
        expanded_post = _posted_message(mock_rest_client).model_dump(exclude_unset=True)

        assert order.mock_calls == [
            call.participants(chat_id="room", request_options=ANY),
            call.upload(chat_id="room", request=b"hi", request_options=ANY),
            call.post(chat_id="room", message=ANY, request_options=ANY),
        ]
        assert expanded_post == {
            "content": DEFAULT_FILE_CAPTION.format(filename="f.txt"),
            "mentions": [
                {"id": "alice", "handle": "alice"},
                {"id": "bob", "handle": "bob"},
            ],
            "attachment_ids": [attachment.id],
        }
        assert everyone == {
            "attachment": attachment.model_dump(),
            "message_id": "msg-123",
        }

        named = await tools.send_room_file("hi", "f.txt", mentions=["alice", "bob"])

        assert named == everyone
        assert (
            _posted_message(mock_rest_client).model_dump(exclude_unset=True)
            == expanded_post
        )
        assert read.await_count == 1

    @pytest.mark.parametrize(
        ("ids", "metadata", "sender", "audience", "error", "reason"),
        [
            (
                ("me", "alice"),
                {},
                "me",
                {"mentions": ["alice"]},
                BandToolError,
                BOTH_AUDIENCES_ERROR,
            ),
            (("me",), {}, "me", {}, BandToolError, NO_ONE_ELSE_ERROR),
            (("alice",), {}, "me", {}, ValueError, "verify room participants"),
            (
                ("me", "alice", "alice"),
                {},
                "me",
                {},
                ValueError,
                "duplicate identities",
            ),
            (
                ("me", "alice"),
                {"metadata": {"total_pages": 2}},
                "me",
                {},
                ValueError,
                "incomplete",
            ),
            (("me", "alice"), {}, None, {}, BandToolError, UNKNOWN_SENDER_ERROR),
        ],
        ids=[
            "mixed",
            "sender-only",
            "sender-absent",
            "duplicate",
            "truncated",
            "unknown-sender",
        ],
    )
    async def test_refuses_unusable_audience_without_upload(
        self,
        mock_rest_client: MagicMock,
        ids: tuple[str, ...],
        metadata: dict[str, Any],
        sender: str | None,
        audience: dict[str, Any],
        error: type[Exception],
        reason: str,
    ) -> None:
        mock_rest_client.agent_api_participants.list_agent_chat_participants.return_value = roster(
            *ids, **metadata
        )
        tools = AgentTools("room", mock_rest_client, agent_id=sender)

        with pytest.raises(error, match=reason):
            await tools.send_room_file("hi", "f.txt", everyone=True, **audience)

        assert_no_send(mock_rest_client)

    async def test_refuses_failed_participant_read_without_upload(
        self, mock_rest_client: MagicMock
    ) -> None:
        read = mock_rest_client.agent_api_participants.list_agent_chat_participants
        error = TimeoutError("membership unavailable")
        read.side_effect = error
        tools = AgentTools("room", mock_rest_client, agent_id="me")

        with pytest.raises(TimeoutError) as raised:
            await tools.send_room_file("hi", "f.txt", everyone=True)

        assert raised.value is error
        assert_no_send(mock_rest_client)

    @pytest.mark.parametrize(
        ("content", "filename", "reason"),
        [
            ("hi", "café.txt", "ASCII characters only"),
            ("x" * (MAX_SEND_CONTENT_BYTES + 1), "f.txt", "exceeds"),
        ],
        ids=["invalid-filename", "oversize"],
    )
    async def test_invalid_file_refused_before_reading(
        self, mock_rest_client: MagicMock, content: str, filename: str, reason: str
    ) -> None:
        tools = AgentTools("room", mock_rest_client, agent_id="me")

        with pytest.raises(BandToolError, match=reason):
            await tools.send_room_file(content, filename, everyone=True)

        assert (
            mock_rest_client.agent_api_participants.list_agent_chat_participants.call_args_list
            == []
        )
        assert_no_send(mock_rest_client)

    async def test_new_call_after_definite_refusal_resolves_and_uploads_again(
        self, mock_rest_client: MagicMock
    ) -> None:
        read = mock_rest_client.agent_api_participants.list_agent_chat_participants
        read.side_effect = [roster("me", "departed"), roster("me", "joined")]
        upload = mock_rest_client.agent_api_files.upload_agent_chat_file
        first, second = _attachment("first"), _attachment("second")
        upload.side_effect = [MagicMock(data=first), MagicMock(data=second)]
        post = mock_rest_client.agent_api_messages.create_agent_chat_message
        post.return_value.data = MessageSentResponse(
            id="msg-123", success=True, recipients=[]
        )
        post.side_effect = [
            UnprocessableEntityError(
                body={"error": {"message": "mentioned_participant_not_in_room"}}
            ),
            post.return_value,
        ]

        tools = AgentTools("room", mock_rest_client, agent_id="me")

        with pytest.raises(MessagePostError) as raised:
            await tools.send_room_file("hi", "f.txt", everyone=True)

        assert raised.value.kind is MessagePostKind.MENTION_NOT_IN_ROOM
        assert read.await_count == upload.await_count == post.await_count == 1
        sent = await tools.send_room_file("hi", "f.txt", everyone=True)
        assert sent == {"attachment": second.model_dump(), "message_id": "msg-123"}
        assert read.await_count == upload.await_count == post.await_count == 2
        assert [
            item.kwargs["message"].model_dump(exclude_unset=True)
            for item in post.await_args_list
        ] == [
            {
                "content": DEFAULT_FILE_CAPTION.format(filename="f.txt"),
                "mentions": [{"id": "departed", "handle": "departed"}],
                "attachment_ids": [first.id],
            },
            {
                "content": DEFAULT_FILE_CAPTION.format(filename="f.txt"),
                "mentions": [{"id": "joined", "handle": "joined"}],
                "attachment_ids": [second.id],
            },
        ]

    @pytest.mark.looptime
    async def test_transport_retry_reuses_uploaded_file_and_recipient_ids(self) -> None:
        requests: list[tuple[str, str, bytes]] = []
        attachment = _attachment()

        def platform(request: httpx.Request) -> httpx.Response:
            requests.append((request.method, request.url.path, request.content))
            match [method for method, _, _ in requests]:
                case ["GET"]:
                    return httpx.Response(
                        200, json=roster("me", "alice").model_dump(mode="json")
                    )
                case ["GET", "PUT"]:
                    return httpx.Response(
                        200, json={"data": attachment.model_dump(mode="json")}
                    )
                case ["GET", "PUT", "POST"]:
                    return httpx.Response(503)
                case ["GET", "PUT", "POST", "POST"]:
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
                await AgentTools("room", rest, agent_id="me").send_room_file(
                    "hi", "f.txt", everyone=True
                )

        assert requests[:2] == [
            ("GET", "/api/v1/agent/chats/room/participants", b""),
            ("PUT", "/api/v1/agent/chats/room/files", b"hi"),
        ]
        assert requests[2] == requests[3]
        method, path, body = requests[2]
        assert (method, path, json.loads(body)) == (
            "POST",
            "/api/v1/agent/chats/room/messages",
            {
                "message": {
                    "content": DEFAULT_FILE_CAPTION.format(filename="f.txt"),
                    "mentions": [{"id": "alice", "handle": "alice"}],
                    "attachment_ids": [attachment.id],
                }
            },
        )

    async def test_generic_dispatch_selects_everyone(
        self, mock_rest_client: MagicMock
    ) -> None:
        mock_rest_client.agent_api_participants.list_agent_chat_participants.return_value = roster(
            "me", "alice"
        )
        attachment = _attachment()
        mock_rest_client.agent_api_files.upload_agent_chat_file.return_value.data = (
            attachment
        )
        tools = AgentTools("room", mock_rest_client, agent_id="me")

        result = await tools.execute_tool_call_structured(
            BandTool.SEND_ROOM_FILE,
            {"content": "hi", "filename": "f.txt", "everyone": True},
        )

        assert result.ok
        assert _posted_message(mock_rest_client).model_dump(exclude_unset=True) == {
            "content": DEFAULT_FILE_CAPTION.format(filename="f.txt"),
            "mentions": [{"id": "alice", "handle": "alice"}],
            "attachment_ids": [attachment.id],
        }

    @pytest.mark.parametrize("flag", ["true", "false", 1, 0])
    async def test_generic_dispatch_refuses_coercible_flags_without_upload(
        self, mock_rest_client: MagicMock, flag: str | int
    ) -> None:
        tools = AgentTools("room", mock_rest_client, agent_id="me")

        result = await tools.execute_tool_call_structured(
            BandTool.SEND_ROOM_FILE,
            {
                "content": "hi",
                "filename": "f.txt",
                "mentions": ["alice"],
                "everyone": flag,
            },
        )

        assert not result.ok
        assert "everyone: Input should be a valid boolean" in (
            result.error_message or ""
        )
        assert_no_send(mock_rest_client)

    @pytest.mark.parametrize("flag", ["true", "false", 1, 0, None])
    async def test_typed_send_refuses_non_booleans_without_upload(
        self, mock_rest_client: MagicMock, flag: Any
    ) -> None:
        tools = AgentTools("room", mock_rest_client, agent_id="me")

        with pytest.raises(BandToolError, match="everyone must be a boolean"):
            await tools.send_room_file("hi", "f.txt", mentions=["alice"], everyone=flag)

        assert_no_send(mock_rest_client)
