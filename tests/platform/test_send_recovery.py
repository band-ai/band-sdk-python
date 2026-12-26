"""Exercise single-attempt messages through the pinned generated client."""

from __future__ import annotations

import json
from operator import attrgetter
from typing import Protocol, TypeVar, cast

import httpx
import pytest
from band_rest.agent_api_messages.client import AsyncAgentApiMessagesClient
from band_rest.agent_api_messages.raw_client import AsyncRawAgentApiMessagesClient
from band_rest.agent_api_messages.types.create_agent_chat_message_response import (
    CreateAgentChatMessageResponse,
)
from band_rest.core.http_response import AsyncHttpResponse
from band_rest.core.request_options import RequestOptions
from band_rest.errors import UnprocessableEntityError

from band.client.rest import (
    AsyncRestClient,
    ChatMessageRequest,
    MessageRequestOptions,
    RestClient,
)
from band.core.exceptions import (
    MessageDeliveryConfirmedError,
    MessageDeliveryUnknownError,
    MessageReceiptRecipient,
)
from band.runtime.tools import AgentTools

KEY = "792a92df-ecb9-43c3-8d27-08af5413cb86"
OTHER_KEY = "c43e2c2c-f9f4-4bc5-adf2-078b2ce5d343"
ROOM = "test-room"
MESSAGE = ChatMessageRequest(content="Hello", mentions=[])


SendResult_co = TypeVar("SendResult_co", covariant=True)


class FutureFernMessagePost(Protocol[SendResult_co]):
    """Signature installed by the simulated Fern release in this test."""

    async def __call__(
        self,
        chat_id: str,
        *,
        message: ChatMessageRequest,
        idempotency_key: str | None = None,
        request_options: RequestOptions | None = None,
    ) -> SendResult_co: ...


@pytest.fixture
def handleless_receipt() -> tuple[httpx.MockTransport, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def acknowledge(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            201,
            headers={
                "Idempotency-Key": KEY,
                "Idempotency-Replayed": "true",
                "X-Response-Secret": "synthetic-response-secret",
            },
            json={
                "data": {
                    "success": True,
                    "id": "message-1",
                    "recipients": [
                        {"id": "peer-1", "name": "Unknown"},
                        {"id": "peer-2", "name": "Peer", "handle": "peer"},
                    ],
                }
            },
        )

    return httpx.MockTransport(acknowledge), requests


def assert_confirmed_receipt(
    error: MessageDeliveryConfirmedError, requests: list[httpx.Request]
) -> None:
    assert error.message_id == "message-1"
    assert error.status_code == 201
    assert error.recipients == (
        MessageReceiptRecipient("peer-1", "Unknown", None),
        MessageReceiptRecipient("peer-2", "Peer", "peer"),
    )
    assert error.receipt_headers == {
        "Idempotency-Key": KEY,
        "Idempotency-Replayed": "true",
    }
    assert [request.headers.get_list("Idempotency-Key") for request in requests] == [
        [KEY]
    ]
    assert "do not resend" in str(error)


class MessageEndpoint:
    """A synthetic endpoint that records effects independently of its response."""

    def __init__(self, response_status: int | None = 201) -> None:
        self.response_status = response_status
        self.requests: list[httpx.Request] = []
        self.stored: list[str] = []
        self.reads = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET":
            self.reads += 1
            if self.reads == 1:
                return httpx.Response(429, headers={"Retry-After": "0"}, json={})
            return httpx.Response(
                200, json={"data": [], "metadata": {"has_more": False, "limit": 20}}
            )
        status = self.response_status
        if status == 422:
            return httpx.Response(422, json={"error": {"code": "idempotency_conflict"}})
        self.stored.append(json.loads(request.content)["message"]["content"])
        if status is None:
            raise httpx.ReadTimeout("synthetic lost response", request=request)
        if status == 307:
            return httpx.Response(307, headers={"Location": str(request.url)})
        if status != 201:
            return httpx.Response(status, json={"error": {"code": "temporary"}})
        key = request.headers.get("Idempotency-Key")
        headers = (
            {"Idempotency-Key": key, "Idempotency-Replayed": "false"} if key else {}
        )
        data = {"id": f"message-{len(self.stored)}", "success": True, "recipients": []}
        return httpx.Response(201, headers=headers, json={"data": data})


class TestMessageRecovery:
    @pytest.mark.parametrize(
        "endpoint",
        [
            "agent_api_messages.create_agent_chat_message",
            "human_api_messages.with_raw_response.send_my_chat_message",
        ],
    )
    def test_sync_delivered_message_preserves_handleless_receipt(
        self,
        endpoint: str,
        handleless_receipt: tuple[httpx.MockTransport, list[httpx.Request]],
    ) -> None:
        transport, requests = handleless_receipt
        with httpx.Client(transport=transport) as http:
            client = RestClient(api_key="test-key", httpx_client=http)
            send = attrgetter(endpoint)(client)
            with pytest.raises(MessageDeliveryConfirmedError) as caught:
                send(ROOM, message=MESSAGE, request_options={"idempotency_key": KEY})

        assert_confirmed_receipt(caught.value, requests)

    @pytest.mark.parametrize(
        "endpoint",
        [
            "agent_api_messages.with_raw_response.create_agent_chat_message",
            "human_api_messages.send_my_chat_message",
        ],
    )
    async def test_async_delivered_message_preserves_handleless_receipt(
        self,
        endpoint: str,
        handleless_receipt: tuple[httpx.MockTransport, list[httpx.Request]],
    ) -> None:
        transport, requests = handleless_receipt
        async with httpx.AsyncClient(transport=transport) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            send = attrgetter(endpoint)(client)
            with pytest.raises(MessageDeliveryConfirmedError) as caught:
                await send(
                    ROOM, message=MESSAGE, request_options={"idempotency_key": KEY}
                )

        assert_confirmed_receipt(caught.value, requests)

    @pytest.mark.parametrize("status", [408, 409, 429, 500, 503, 307, None])
    async def test_direct_async_post_commits_once_and_reports_unknown(
        self, status: int | None
    ) -> None:
        endpoint = MessageEndpoint(status)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(endpoint), follow_redirects=True
        ) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            with pytest.raises(MessageDeliveryUnknownError) as caught:
                await client.agent_api_messages.create_agent_chat_message(
                    ROOM,
                    message=MESSAGE,
                    request_options={"max_retries": 3},
                )
        assert caught.value.kind == "delivery_unknown"
        assert caught.value.cause is not None
        assert [request.method for request in endpoint.requests] == ["POST"]
        assert endpoint.stored == ["Hello"]

    def test_direct_sync_user_raw_post_disables_retries_and_redirects(self) -> None:
        endpoint = MessageEndpoint(307)
        with httpx.Client(
            transport=httpx.MockTransport(endpoint), follow_redirects=True
        ) as http:
            client = RestClient(api_key="test-key", httpx_client=http)
            with pytest.raises(MessageDeliveryUnknownError):
                client.human_api_messages.with_raw_response.send_my_chat_message(
                    ROOM,
                    message=MESSAGE,
                    request_options={"max_retries": 3},
                )
        assert [request.url.path for request in endpoint.requests] == [
            f"/api/v1/me/chats/{ROOM}/messages"
        ]
        assert endpoint.stored == ["Hello"]

    @pytest.mark.parametrize("structured", [False, True])
    async def test_agent_direct_and_structured_tools_keep_the_unknown(
        self, structured: bool
    ) -> None:
        endpoint = MessageEndpoint(500)
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            tools = AgentTools(
                room_id=ROOM,
                rest=AsyncRestClient(api_key="test-key", httpx_client=http),
                participants=[
                    {
                        "id": "test-peer",
                        "handle": "@peer",
                        "type": "User",
                        "name": "Peer",
                    }
                ],
            )
            with pytest.raises(MessageDeliveryUnknownError):
                if structured:
                    await tools.execute_tool_call_structured(
                        "band_send_message",
                        {"content": "Hello", "mentions": ["test-peer"]},
                    )
                else:
                    await tools.send_message("Hello", ["test-peer"])
        assert [request.method for request in endpoint.requests] == ["POST"]
        assert endpoint.stored == ["Hello"]

    async def test_recovered_unknown_never_reaches_a_replacement_transport(
        self,
    ) -> None:
        first = MessageEndpoint(500)
        fresh: MessageRequestOptions = {"idempotency_key": KEY}
        async with httpx.AsyncClient(transport=httpx.MockTransport(first)) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            with pytest.raises(MessageDeliveryUnknownError) as caught:
                await client.agent_api_messages.create_agent_chat_message(
                    ROOM, message=MESSAGE, request_options=fresh
                )
        assert caught.value.idempotency_key == KEY
        assert first.requests[0].headers.get_list("Idempotency-Key") == [KEY]
        assert first.stored == ["Hello"]

        replacement = MessageEndpoint(422)
        recovered: MessageRequestOptions = {
            "idempotency_key": KEY,
            "prior_unknown": True,
        }
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(replacement)
        ) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            with pytest.raises(MessageDeliveryUnknownError) as recovered_error:
                await client.agent_api_messages.create_agent_chat_message(
                    ROOM, message=MESSAGE, request_options=recovered
                )
        assert recovered_error.value.idempotency_key == KEY
        assert replacement.requests == []

    async def test_explicit_new_intent_can_send_after_a_genuine_refusal(self) -> None:
        endpoint = MessageEndpoint(422)
        first: MessageRequestOptions = {"idempotency_key": KEY}
        second: MessageRequestOptions = {"idempotency_key": OTHER_KEY}
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            with pytest.raises(UnprocessableEntityError):
                await client.human_api_messages.send_my_chat_message(
                    ROOM, message=MESSAGE, request_options=first
                )
            endpoint.response_status = 201
            receipt = (
                await client.human_api_messages.with_raw_response.send_my_chat_message(
                    ROOM,
                    message=MESSAGE,
                    request_options=second,
                )
            )
        assert receipt.data.data.id == "message-1"
        assert receipt.headers["idempotency-key"] == OTHER_KEY
        assert receipt.headers["idempotency-replayed"] == "false"
        assert [
            request.headers.get_list("Idempotency-Key") for request in endpoint.requests
        ] == [[KEY], [OTHER_KEY]]
        assert endpoint.stored == ["Hello"]

    @pytest.mark.parametrize(
        ("body", "error_type"),
        [
            pytest.param(
                {"success": True}, MessageDeliveryUnknownError, id="top-level-success"
            ),
            pytest.param(
                {"data": {"success": True}},
                MessageDeliveryUnknownError,
                id="nested-success",
            ),
            pytest.param(
                json.dumps({"success": True}),
                MessageDeliveryUnknownError,
                id="encoded-success",
            ),
            pytest.param(
                {"success": False}, UnprocessableEntityError, id="explicit-refusal"
            ),
            pytest.param(
                {"success": "true"}, UnprocessableEntityError, id="non-boolean-success"
            ),
        ],
    )
    async def test_error_response_with_literal_success_remains_unknown(
        self, body: dict[str, object] | str, error_type: type[Exception]
    ) -> None:
        requests: list[httpx.Request] = []

        def refuse(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(422, json=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            with pytest.raises(error_type):
                await client.agent_api_messages.create_agent_chat_message(
                    ROOM, message=MESSAGE, request_options={"max_retries": 3}
                )
        assert [request.method for request in requests] == ["POST"]

    async def test_rejects_malformed_and_repeated_keys_before_dispatch(self) -> None:
        endpoint = MessageEndpoint()
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            malformed: MessageRequestOptions = {"idempotency_key": KEY.upper()}
            repeated: MessageRequestOptions = {
                "idempotency_key": KEY,
                "additional_headers": {"idempotency-key": KEY},
            }
            for options in (malformed, repeated):
                with pytest.raises(ValueError, match="Idempotency-Key"):
                    await client.agent_api_messages.create_agent_chat_message(
                        ROOM, message=MESSAGE, request_options=options
                    )
            default_key = AsyncRestClient(
                api_key="test-key", headers={"Idempotency-Key": KEY}, httpx_client=http
            )
            with pytest.raises(ValueError, match="individual message"):
                await default_key.agent_api_messages.create_agent_chat_message(
                    ROOM, message=MESSAGE
                )
        assert endpoint.requests == []

    async def test_a_late_default_header_cannot_bind_independent_messages(self) -> None:
        endpoint = MessageEndpoint()
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            messages = client.agent_api_messages
            http.headers["idempotency-key"] = KEY
            with pytest.raises(ValueError, match="individual message"):
                await messages.create_agent_chat_message(ROOM, message=MESSAGE)
        assert endpoint.requests == []

    async def test_future_fern_header_argument_keeps_exactly_one_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        original = AsyncRawAgentApiMessagesClient.create_agent_chat_message
        raw_arguments: list[str | None] = []

        async def future_raw(
            raw: AsyncRawAgentApiMessagesClient,
            chat_id: str,
            *,
            message: ChatMessageRequest,
            idempotency_key: str | None = None,
            request_options: RequestOptions | None = None,
        ) -> AsyncHttpResponse[CreateAgentChatMessageResponse]:
            raw_arguments.append(idempotency_key)
            if idempotency_key is not None:
                options = request_options or {}
                request_options = {
                    **options,
                    "additional_headers": {
                        **options.get("additional_headers", {}),
                        "idempotency-key": idempotency_key,
                    },
                }
            return await original(
                raw, chat_id, message=message, request_options=request_options
            )

        async def future_client(
            client: AsyncAgentApiMessagesClient,
            chat_id: str,
            *,
            message: ChatMessageRequest,
            idempotency_key: str | None = None,
            request_options: RequestOptions | None = None,
        ) -> CreateAgentChatMessageResponse:
            raw_send = cast(
                FutureFernMessagePost[
                    AsyncHttpResponse[CreateAgentChatMessageResponse]
                ],
                client.with_raw_response.create_agent_chat_message,
            )
            response = await raw_send(
                chat_id,
                message=message,
                idempotency_key=idempotency_key,
                request_options=request_options,
            )
            return response.data

        monkeypatch.setattr(
            AsyncRawAgentApiMessagesClient, "create_agent_chat_message", future_raw
        )
        monkeypatch.setattr(
            AsyncAgentApiMessagesClient, "create_agent_chat_message", future_client
        )
        endpoint = MessageEndpoint()
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            send = cast(
                FutureFernMessagePost[CreateAgentChatMessageResponse],
                client.agent_api_messages.create_agent_chat_message,
            )
            same_key: MessageRequestOptions = {"idempotency_key": KEY}
            with pytest.raises(ValueError, match="Exactly one Idempotency-Key"):
                await send(
                    ROOM, message=MESSAGE, request_options=same_key, idempotency_key=KEY
                )
            assert endpoint.requests == []
            first = await send(ROOM, message=MESSAGE, idempotency_key=KEY)
            next_key: MessageRequestOptions = {"idempotency_key": OTHER_KEY}
            second = await send(ROOM, message=MESSAGE, request_options=next_key)
        assert [first.data.id, second.data.id] == ["message-1", "message-2"]
        assert raw_arguments == [None, None]
        assert [
            request.headers.get_list("Idempotency-Key") for request in endpoint.requests
        ] == [[KEY], [OTHER_KEY]]

    @pytest.mark.parametrize(
        "headers",
        [
            {"Idempotency-Key": KEY},
            {"Idempotency-Key": OTHER_KEY, "Idempotency-Replayed": "true"},
            {"Idempotency-Key": KEY, "Idempotency-Replayed": "true, false"},
        ],
    )
    @pytest.mark.parametrize("recipients", [[], [{"id": "peer-1", "name": "Unknown"}]])
    async def test_conflicting_or_partial_key_receipts_report_unknown(
        self,
        headers: dict[str, str],
        recipients: list[dict[str, str]],
    ) -> None:
        calls: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(
                201,
                headers=headers,
                json={
                    "data": {
                        "id": "message-1",
                        "success": True,
                        "recipients": recipients,
                    }
                },
            )

        options: MessageRequestOptions = {"idempotency_key": KEY}
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            with pytest.raises(MessageDeliveryUnknownError) as caught:
                await client.agent_api_messages.create_agent_chat_message(
                    ROOM, message=MESSAGE, request_options=options
                )
        assert caught.value.idempotency_key == KEY
        assert [request.headers.get_list("Idempotency-Key") for request in calls] == [
            [KEY]
        ]

    def test_unkeyed_sync_control_acknowledgement_accepts_200(self) -> None:
        requests: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200, json={"data": {"id": "job-1", "success": True, "recipients": []}}
            )

        with httpx.Client(transport=httpx.MockTransport(answer)) as http:
            client = RestClient(api_key="test-key", httpx_client=http)
            response = client.agent_api_messages.create_agent_chat_message(
                ROOM, message=MESSAGE
            )
        assert response.data.id == "job-1"
        assert [request.method for request in requests] == ["POST"]
        assert "Idempotency-Key" not in requests[0].headers

    @pytest.mark.parametrize(
        ("status", "data"),
        [
            (422, {"success": True}),
            (201, {"id": "message-1", "success": "true", "recipients": []}),
            (201, {"id": " ", "success": True, "recipients": []}),
            (201, {"id": "message-1", "success": True}),
            (
                201,
                {
                    "id": "message-1",
                    "success": True,
                    "recipients": [{"id": "  ", "handle": "peer"}],
                },
            ),
            (201, {"id": "message-1", "success": True, "recipients": [{"id": "  "}]}),
            (200, {"id": "job-1", "success": True, "recipients": []}),
        ],
    )
    async def test_refusal_conflicts_and_nonreceipts_remain_unknown(
        self, status: int, data: dict[str, object]
    ) -> None:
        requests: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(status, json={"data": data})

        options: MessageRequestOptions = {"idempotency_key": KEY}
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            with pytest.raises(MessageDeliveryUnknownError):
                await client.agent_api_messages.create_agent_chat_message(
                    ROOM, message=MESSAGE, request_options=options
                )
        assert [request.method for request in requests] == ["POST"]

    async def test_read_retries_still_use_the_requested_budget(self) -> None:
        endpoint = MessageEndpoint()
        async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
            client = AsyncRestClient(api_key="test-key", httpx_client=http)
            await client.human_api_messages.list_my_chat_messages(
                ROOM, request_options={"max_retries": 1}
            )
        assert [request.method for request in endpoint.requests] == ["GET", "GET"]
        assert endpoint.stored == []
