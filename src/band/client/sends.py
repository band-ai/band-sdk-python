"""Single-attempt policy for Fern's agent and user message endpoints."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from copy import copy
from functools import wraps
from typing import Any, NotRequired, Protocol, TypedDict, TypeVar, cast
from urllib.parse import urlsplit

import band_sdk_core
import httpx
from band_rest.core.api_error import ApiError
from band_rest.core.client_wrapper import AsyncClientWrapper, SyncClientWrapper
from band_rest.core.parse_error import ParsingError
from band_rest.core.request_options import RequestOptions
from band_rest.types import ChatMessageRequest
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from band.core.exceptions import MessageDeliveryUnknownError

IDEMPOTENCY_KEY = "Idempotency-Key"
IDEMPOTENCY_REPLAYED = "Idempotency-Replayed"
_CANONICAL_V4 = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_MESSAGE_ROUTE = re.compile(r"/api/v1/(agent|me)/chats/[^/]+/messages$")
_REFUSAL_STATUSES = frozenset({400, 401, 403, 404, 405, 413, 415, 422})


class MessageRequestOptions(RequestOptions):
    """Options for a single message POST and the caller's deliberate intent."""

    idempotency_key: NotRequired[str]
    prior_unknown: NotRequired[bool]


class InvalidSendOptionsError(ValueError):
    """A message request was refused before any dispatch."""


class SendEvidence(TypedDict, total=False):
    prior_unknown: bool
    not_dispatched: bool
    status: int | None
    acknowledged: bool
    reported_success: bool
    request_key: str | None
    response_key: str | None
    replayed: str | None


class PostedRecipient(BaseModel):
    """A recipient with a possibly absent handle on a message acknowledgement."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1)
    name: str | None = None
    handle: str | None = None

    @model_validator(mode="before")
    @classmethod
    def present_handle_is_a_string(cls, value: object) -> object:
        if (
            isinstance(value, dict)
            and "handle" in value
            and not isinstance(value["handle"], str)
        ):
            raise ValueError("a present recipient handle must be a string")
        return value


class PostedMessage(BaseModel):
    """The receipt envelope needed to identify a created message."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1)
    recipients: list[PostedRecipient]
    success: bool


class SendResponse(Protocol):
    @property
    def _response(self) -> httpx.Response: ...
    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> dict[str, str]: ...


Response = TypeVar("Response", bound=SendResponse)


def _send_outcome(evidence: SendEvidence) -> str:
    # The 7.0.1 distribution predates the outbound binding. Keep the same
    # conservative policy until the SDK can require the newer distribution.
    decide = getattr(band_sdk_core, "classify_outbound_send", None)
    if decide is not None:
        return cast(str, decide(evidence))
    status = evidence.get("status")
    prior_unknown = evidence.get("prior_unknown", False)
    if evidence.get("not_dispatched"):
        if (
            prior_unknown
            or status is not None
            or evidence.get("acknowledged")
            or evidence.get("reported_success")
        ):
            return "unknown"
        return "refused"
    if (
        status == 200
        and evidence.get("request_key") is None
        and evidence.get("acknowledged")
    ):
        return "unknown" if prior_unknown else "confirmed"
    if status == 201 and evidence.get("acknowledged"):
        key = evidence.get("request_key")
        echo = evidence.get("response_key")
        replayed = evidence.get("replayed")
        if key is None or (echo is None and replayed is None):
            return "unknown" if prior_unknown else "confirmed"
        if key == echo and _is_send_key(key):
            if replayed == "true":
                return "confirmed_replay"
            if replayed == "false" and not prior_unknown:
                return "confirmed_keyed"
    if (
        not prior_unknown
        and not evidence.get("reported_success")
        and not evidence.get("acknowledged")
        and status in _REFUSAL_STATUSES
    ):
        return "refused"
    return "unknown"


def _is_send_key(key: str) -> bool:
    validate = getattr(band_sdk_core, "is_outbound_send_key", None)
    return (
        bool(validate(key))
        if validate is not None
        else _CANONICAL_V4.fullmatch(key) is not None
    )


def prepare_message_options(
    options: RequestOptions | None,
    *,
    idempotency_key: str | None = None,
) -> tuple[RequestOptions, str | None]:
    """Reject recovered intents and normalize one explicit key before dispatch."""
    supplied = cast(MessageRequestOptions, options or {})
    option_key = supplied.get("idempotency_key")
    if supplied.get("prior_unknown"):
        raise MessageDeliveryUnknownError(idempotency_key=option_key or idempotency_key)
    if option_key is not None and idempotency_key is not None:
        raise InvalidSendOptionsError("Exactly one Idempotency-Key may be supplied")
    key = idempotency_key if idempotency_key is not None else option_key
    headers = dict(supplied.get("additional_headers", {}) or {})
    key_headers = [
        name for name in headers if name.casefold() == IDEMPOTENCY_KEY.casefold()
    ]
    if len(key_headers) > 1 or (key_headers and key is not None):
        raise InvalidSendOptionsError("Exactly one Idempotency-Key may be supplied")
    if key_headers:
        key = headers.pop(key_headers[0])
        if not isinstance(key, str):
            raise InvalidSendOptionsError("Idempotency-Key must be a canonical UUIDv4")
    if key is not None:
        if not isinstance(key, str) or not _is_send_key(key):
            raise InvalidSendOptionsError("Idempotency-Key must be a canonical UUIDv4")
        headers[IDEMPOTENCY_KEY] = key
    normalized = cast(
        RequestOptions,
        {
            name: value
            for name, value in supplied.items()
            if name not in {"idempotency_key", "prior_unknown"}
        },
    )
    normalized["max_retries"] = 0
    if headers:
        normalized["additional_headers"] = headers
    return normalized, key


def _receipt_evidence(
    status: int | None,
    headers: Mapping[str, str] | None,
    key: str | None,
    *,
    acknowledged: bool,
    reported_success: bool = False,
) -> SendEvidence:
    headers = {name.casefold(): value for name, value in (headers or {}).items()}
    return {
        "status": status,
        "acknowledged": acknowledged,
        "reported_success": reported_success,
        "request_key": key,
        "response_key": headers.get(IDEMPOTENCY_KEY.casefold()),
        "replayed": headers.get(IDEMPOTENCY_REPLAYED.casefold()),
    }


def _has_receipt_identity(message: Mapping[str, object]) -> bool:
    message_id = message.get("id")
    recipients = message.get("recipients")
    return (
        isinstance(message_id, str)
        and bool(message_id.strip())
        and isinstance(recipients, list)
        and all(
            isinstance(recipient, dict)
            and isinstance(recipient.get("id"), str)
            and bool(recipient["id"].strip())
            for recipient in recipients
        )
    )


def unconfirmed_recipients(
    error: ParsingError, key: str | None = None
) -> tuple[str, list[PostedRecipient]] | None:
    """Recognize a created message whose recipient handles Fern cannot parse."""
    if error.status_code not in (200, 201) or not isinstance(
        error.cause, ValidationError
    ):
        return None
    data = error.body.get("data") if isinstance(error.body, dict) else None
    if not isinstance(data, dict) or data.get("success") is not True:
        return None
    try:
        message = PostedMessage.model_validate(data)
    except ValidationError:
        return None
    evidence = _receipt_evidence(
        error.status_code, error.headers, key, acknowledged=_has_receipt_identity(data)
    )
    if not _send_outcome(evidence).startswith("confirmed"):
        return None
    missing = [
        recipient for recipient in message.recipients if recipient.handle is None
    ]
    return (message.id, missing) if missing else None


def _data_from_response(body: object) -> object:
    return body.get("data") if isinstance(body, dict) else getattr(body, "data", None)


def message_failure(
    error: Exception, key: str | None = None
) -> MessageDeliveryUnknownError | None:
    """Preserve known refusals and classify possibly committed sends."""
    if isinstance(error, (MessageDeliveryUnknownError, InvalidSendOptionsError)):
        return None
    if isinstance(error, ParsingError) and unconfirmed_recipients(error, key):
        return None
    status = None
    reported_success = False
    if isinstance(error, (ApiError, ParsingError)):
        status = error.status_code
        data = _data_from_response(error.body)
        reported_success = isinstance(data, dict) and data.get("success") is True
    if (
        _send_outcome({"status": status, "reported_success": reported_success})
        == "refused"
    ):
        return None
    return MessageDeliveryUnknownError(idempotency_key=key, cause=error)


def _validate_response(response: Response, key: str | None) -> Response:
    # Fern's Pydantic response type coerces strings and integers to booleans.
    data = _data_from_response(response._response.json())
    message = data if isinstance(data, dict) else {}
    reported_success = message.get("success") is True
    evidence = _receipt_evidence(
        response.status_code,
        response.headers,
        key,
        acknowledged=reported_success and _has_receipt_identity(message),
        reported_success=reported_success,
    )
    if not _send_outcome(evidence).startswith("confirmed"):
        raise MessageDeliveryUnknownError(idempotency_key=key)
    return response


def single_attempt(post: Callable[..., Response]) -> Callable[..., Response]:
    """Guard both the generated sync convenience method and its raw port."""

    @wraps(post)
    def send(
        chat_id: str,
        *,
        message: ChatMessageRequest,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
    ) -> Response:
        options, key = prepare_message_options(
            request_options, idempotency_key=idempotency_key
        )
        try:
            return _validate_response(
                post(chat_id, message=message, request_options=options), key
            )
        except Exception as error:
            unknown = message_failure(error, key)
            if unknown is not None:
                raise unknown from None
            raise

    return send


def single_async_attempt(
    post: Callable[..., Awaitable[Response]],
) -> Callable[..., Coroutine[Any, Any, Response]]:
    """Guard both the generated async convenience method and its raw port."""

    @wraps(post)
    async def send(
        chat_id: str,
        *,
        message: ChatMessageRequest,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
    ) -> Response:
        options, key = prepare_message_options(
            request_options, idempotency_key=idempotency_key
        )
        try:
            return _validate_response(
                await post(chat_id, message=message, request_options=options), key
            )
        except Exception as error:
            unknown = message_failure(error, key)
            if unknown is not None:
                raise unknown from None
            raise

    return send


class MessageTransport:
    """Override httpx redirect behavior for POST while preserving shared transport."""

    def __init__(
        self,
        client: httpx.Client | httpx.AsyncClient,
        default_headers: Mapping[str, str],
    ) -> None:
        self._client = client
        self._default_headers = default_headers

    def request(self, *, method: str, url: str, **kwargs: Any) -> Any:
        if method == "POST" and _MESSAGE_ROUTE.search(urlsplit(url).path):
            if (
                IDEMPOTENCY_KEY in httpx.Headers(self._default_headers)
                or IDEMPOTENCY_KEY in self._client.headers
            ):
                raise InvalidSendOptionsError(
                    "Set Idempotency-Key on the individual message request"
                )
            kwargs["follow_redirects"] = False
        return self._client.request(method=method, url=url, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


ClientWrapper = TypeVar("ClientWrapper", SyncClientWrapper, AsyncClientWrapper)


def message_client_wrapper(wrapper: ClientWrapper) -> ClientWrapper:
    """Share Fern credentials, options and httpx pool with a scoped request policy."""
    guarded = copy(wrapper)
    client = wrapper.httpx_client.httpx_client
    proxy = MessageTransport(client, wrapper.get_custom_headers() or {})
    if isinstance(guarded, AsyncClientWrapper):
        guarded.httpx_client = copy(guarded.httpx_client)
        guarded.httpx_client.httpx_client = cast(httpx.AsyncClient, proxy)
    else:
        guarded.httpx_client = copy(guarded.httpx_client)
        guarded.httpx_client.httpx_client = cast(httpx.Client, proxy)
    return guarded
