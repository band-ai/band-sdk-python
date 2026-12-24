"""Classified chat-message post failures.

A 2xx whose recipient has no handle, and a 422 ``mentioned_participant_not_in_room``,
become :class:`MessagePostError` with a stable kind. The log line and the
exception text name that kind and the recipient, not response headers.
"""

from __future__ import annotations

import logging
import traceback
from typing import Any

import httpx
import pytest
from band_rest.agent_api_messages.types.create_agent_chat_message_response import (
    CreateAgentChatMessageResponse,
)
from band_rest.core.parse_error import ParsingError
from band_rest.errors import UnprocessableEntityError
from pydantic import ValidationError

from band.client.rest import ChatMessageRequest
from band.core.exceptions import (
    MessageDeliveryUnknownError,
    MessagePostError,
    MessagePostKind,
)
from band.integrations.mcp.engine import dispatch_tool
from band.platform.posting import post_message
from band.runtime.tools import TOOL_DEFINITIONS, AgentTools
from tests.runtime.helpers import rest_client_over

_HANDLE_LESS = {
    "data": {
        "id": "msg-1",
        "success": True,
        "recipients": [{"id": "recip-1", "name": "Unknown"}],
    }
}


_HEADER_SECRET = "req-secret"


def _post_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record for record in caplog.records if record.name == "band.platform.posting"
    ]


def _post_logs(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in _post_records(caplog)]


def _parsing_error(
    payload: Any, *, status_code: int = 201, cause: BaseException | None = None
) -> ParsingError:
    if cause is None:
        with pytest.raises(ValidationError) as caught:
            CreateAgentChatMessageResponse.model_validate(payload)
        cause = caught.value
    return ParsingError(
        status_code=status_code,
        headers={"x-request-id": _HEADER_SECRET},
        body=payload,
        cause=cause,
    )


class TestMessagePostFailure:
    async def test_unconfirmed_recipient_names_the_created_message(
        self, mock_rest_client, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(_HANDLE_LESS)
        )

        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(MessagePostError) as caught,
        ):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        error = caught.value
        assert error.kind is MessagePostKind.UNCONFIRMED_RECIPIENT
        assert error.detail == (
            "message msg-1 was delivered; do not resend; id=recip-1 name=Unknown"
        )
        assert _HEADER_SECRET not in error.detail
        posted = _post_records(caplog)
        assert [record.levelno for record in posted] == [logging.ERROR]
        assert _HEADER_SECRET not in posted[0].getMessage()
        rendered = "".join(traceback.format_exception(error))
        assert _HEADER_SECRET not in rendered
        assert _post_logs(caplog) == [
            (
                "message post in room room-1 failed: "
                "unconfirmed_recipient: message msg-1 was delivered; do not resend; "
                "id=recip-1 name=Unknown"
            )
        ]

    async def test_other_parse_errors_report_unknown(
        self, mock_rest_client, caplog: pytest.LogCaptureFixture
    ) -> None:
        payload = {
            "data": {
                "id": "msg-1",
                "recipients": [{"id": "recip-1", "name": "Peer", "handle": "peer-a"}],
            }
        }
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(payload)
        )

        with caplog.at_level(logging.ERROR), pytest.raises(MessageDeliveryUnknownError):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert _post_logs(caplog) == []

    async def test_mention_not_in_room_uses_the_platform_token(
        self, mock_rest_client, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            UnprocessableEntityError(
                body={
                    "error": {
                        "code": "validation_error",
                        "message": "mentioned_participant_not_in_room",
                    }
                }
            )
        )

        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(MessagePostError) as caught,
        ):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert caught.value.kind is MessagePostKind.MENTION_NOT_IN_ROOM
        posted = _post_records(caplog)
        assert [record.levelno for record in posted] == [logging.ERROR]
        assert _post_logs(caplog) == [
            (
                "message post in room room-1 failed: "
                "mentioned_participant_not_in_room: "
                "mentioned participant is not in the room"
            )
        ]

    async def test_other_rejections_stay_unprocessable(self, mock_rest_client) -> None:
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            UnprocessableEntityError(
                body={
                    "error": {
                        "code": "validation_error",
                        "message": "unknown_attachment",
                    }
                }
            )
        )

        with pytest.raises(UnprocessableEntityError):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

    async def test_a_present_non_string_handle_stays_a_parse_error(
        self, mock_rest_client, caplog: pytest.LogCaptureFixture
    ) -> None:
        payload = {
            "data": {
                "id": "msg-1",
                "success": True,
                "recipients": [{"id": "recip-1", "name": "Unknown", "handle": 1}],
            }
        }
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(payload)
        )

        with caplog.at_level(logging.ERROR), pytest.raises(MessageDeliveryUnknownError):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert _post_logs(caplog) == []

    async def test_mixed_recipients_name_only_the_omitted_handles(
        self, mock_rest_client
    ) -> None:
        payload = {
            "data": {
                "id": "msg-1",
                "success": True,
                "recipients": [
                    {"id": "recip-1", "name": "Unknown"},
                    {"id": "recip-2", "name": "Peer", "handle": "peer-a"},
                    {"id": "recip-3", "name": "Also"},
                ],
            }
        }
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(payload)
        )

        with pytest.raises(MessagePostError) as caught:
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert caught.value.detail == (
            "message msg-1 was delivered; do not resend; id=recip-1 name=Unknown, id=recip-3 name=Also"
        )

    async def test_an_omitted_name_is_left_out_of_the_detail(
        self, mock_rest_client
    ) -> None:
        payload = {
            "data": {
                "id": "msg-1",
                "success": True,
                "recipients": [{"id": "recip-1"}],
            }
        }
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(payload)
        )

        with pytest.raises(MessagePostError) as caught:
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert (
            caught.value.detail
            == "message msg-1 was delivered; do not resend; id=recip-1"
        )

    async def test_a_body_without_a_message_id_stays_a_parse_error(
        self, mock_rest_client, caplog: pytest.LogCaptureFixture
    ) -> None:
        payload = {
            "data": {
                "success": True,
                "recipients": [{"id": "recip-1", "name": "Unknown"}],
            }
        }
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(payload)
        )

        with caplog.at_level(logging.ERROR), pytest.raises(MessageDeliveryUnknownError):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert _post_logs(caplog) == []

    @pytest.mark.parametrize(
        "data",
        [
            {"id": "", "success": True, "recipients": [{"id": "recip-1"}]},
            {
                "id": "msg-1",
                "success": True,
                "recipients": [{"name": "Unknown"}, {"id": "gone"}],
            },
            {
                "id": "msg-1",
                "success": True,
                "recipients": [{"id": "recip-1"}, "not-a-recipient"],
            },
        ],
    )
    async def test_a_body_outside_the_created_message_shape_stays_a_parse_error(
        self, mock_rest_client, caplog: pytest.LogCaptureFixture, data: dict[str, Any]
    ) -> None:
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error({"data": data})
        )

        with caplog.at_level(logging.ERROR), pytest.raises(MessageDeliveryUnknownError):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert _post_logs(caplog) == []

    async def test_an_empty_handle_is_not_named(self, mock_rest_client) -> None:
        payload = {
            "data": {
                "id": "msg-1",
                "success": True,
                "recipients": [
                    {"id": "blank", "name": "Blank", "handle": ""},
                    {"id": "gone", "name": "Gone"},
                ],
            }
        }
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(payload)
        )

        with pytest.raises(MessagePostError) as caught:
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert (
            caught.value.detail
            == "message msg-1 was delivered; do not resend; id=gone name=Gone"
        )

    @pytest.mark.parametrize("present_handle", [None, 0])
    async def test_a_present_non_string_handle_keeps_an_omitted_sibling_unclassified(
        self,
        mock_rest_client,
        caplog: pytest.LogCaptureFixture,
        present_handle: int | None,
    ) -> None:
        payload = {
            "data": {
                "id": "msg-1",
                "success": True,
                "recipients": [
                    {"id": "blank", "name": "Blank", "handle": present_handle},
                    {"id": "gone", "name": "Gone"},
                ],
            }
        }
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(payload)
        )

        with caplog.at_level(logging.ERROR), pytest.raises(MessageDeliveryUnknownError):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert _post_logs(caplog) == []

    async def test_a_refusal_body_claiming_success_reports_unknown(
        self, mock_rest_client, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(_HANDLE_LESS, status_code=422)
        )

        with caplog.at_level(logging.ERROR), pytest.raises(MessageDeliveryUnknownError):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert _post_logs(caplog) == []

    async def test_a_non_validation_cause_stays_unclassified(
        self, mock_rest_client, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            _parsing_error(_HANDLE_LESS, cause=ValueError("unparsed"))
        )

        with caplog.at_level(logging.ERROR), pytest.raises(MessageDeliveryUnknownError):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert _post_logs(caplog) == []

    async def test_a_longer_422_message_stays_unprocessable(
        self, mock_rest_client, caplog: pytest.LogCaptureFixture
    ) -> None:
        mock_rest_client.agent_api_messages.create_agent_chat_message.side_effect = (
            UnprocessableEntityError(
                body={
                    "error": {
                        "code": "validation_error",
                        "message": "mentioned_participant_not_in_room: extra",
                    }
                }
            )
        )

        with caplog.at_level(logging.ERROR), pytest.raises(UnprocessableEntityError):
            await post_message(
                rest=mock_rest_client,
                room_id="room-1",
                request=ChatMessageRequest(content="hello", mentions=[]),
            )

        assert _post_logs(caplog) == []

    def test_rebuilt_from_its_message_keeps_the_classified_text(self) -> None:
        error = MessagePostError.classified(
            MessagePostKind.UNCONFIRMED_RECIPIENT,
            "message msg-1 was delivered; do not resend; id=recip-1 name=Unknown",
        )

        rebuilt = type(error)(f"{error}; mentions=@peer")

        assert isinstance(rebuilt, MessagePostError)
        assert str(rebuilt) == (
            "unconfirmed_recipient: message msg-1 was delivered; do not resend; "
            "id=recip-1 name=Unknown; mentions=@peer"
        )


@pytest.mark.parametrize(
    ("status", "payload", "kind"),
    [
        (201, _HANDLE_LESS, MessagePostKind.UNCONFIRMED_RECIPIENT),
        (
            422,
            {
                "error": {
                    "code": "validation_error",
                    "message": "mentioned_participant_not_in_room",
                }
            },
            MessagePostKind.MENTION_NOT_IN_ROOM,
        ),
    ],
)
async def test_mcp_keeps_post_classification_without_inviting_a_duplicate(
    status: int, payload: dict[str, Any], kind: MessagePostKind
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json=payload)

    async with rest_client_over(respond) as rest:
        tools = AgentTools(
            room_id="room-1",
            rest=rest,
            participants=[{"id": "recip-1", "name": "Peer", "handle": "peer"}],
        )
        with pytest.raises(MessagePostError) as caught:
            await dispatch_tool(
                tools,
                TOOL_DEFINITIONS["band_send_message"],
                {"content": "hello", "mentions": ["@peer"]},
            )

    error = caught.value
    assert error.kind is kind
    assert error.detail is not None
    assert len(requests) == 1
    if kind is MessagePostKind.UNCONFIRMED_RECIPIENT:
        assert "was delivered; do not resend" in str(error)
        assert "Available handles" not in str(error)
    else:
        assert "Available handles: ['peer']" in str(error)
