"""
Re-export wrapper for Band REST API client.

Usage:
    from band.client.rest import AsyncRestClient, DEFAULT_REQUEST_OPTIONS

    async_client = AsyncRestClient(api_key="your-api-key")

    # Reads can pass request_options to retry transient HTTP failures:
    response = await async_client.agent_api_chats.some_method(
        ...,
        request_options=DEFAULT_REQUEST_OPTIONS,
    )
"""

from band_rest import (
    AddAgentContactResponseData,
    AgentContact,
    AgentMe,
    AgentMemory,
    AgentMemoryCreateRequest,
    Attachment,
    Board,
    ChatEventRequest,
    ChatMessage,
    ChatMessageRequest,
    ChatParticipant,
    ChatRoomRequest,
    EventCreatedResponse,
    GetChatTaskHistoryResponse,
    GetChatTaskHistoryResponseMetadata,
    ListAgentContactRequestsResponse,
    ListAgentContactRequestsResponseData,
    ListAgentContactRequestsResponseMetadata,
    ListAgentContactRequestsResponseMetadataReceived,
    ListAgentContactRequestsResponseMetadataSent,
    ListAgentContactsResponse,
    ListAgentContactsResponseMetadata,
    ListAgentMemoriesResponse,
    ListAgentMemoriesResponseMeta,
    ListAgentPeersResponse,
    ListAgentPeersResponseMetadata,
    ListChatTasksResponse,
    ListChatTasksResponseMetadata,
    MessageSentResponse,
    MessageSentResponseRecipientsItem,
    NotFoundError,
    ParticipantRequest,
    Peer,
    ReceivedContactRequest,
    RemoveAgentContactResponseData,
    RespondToAgentContactRequestResponseData,
    SentContactRequest,
    Task,
    TaskActor,
    UnauthorizedError,
    UnprocessableEntityError,
)
from band_rest import AsyncRestClient as FernAsyncRestClient
from band_rest import RestClient as FernRestClient
from band_rest.agent_api_messages.client import (
    AgentApiMessagesClient,
    AsyncAgentApiMessagesClient,
)
from band_rest.core import ParsingError
from band_rest.core.api_error import ApiError
from band_rest.core.request_options import RequestOptions
from band_rest.human_api_messages.client import (
    AsyncHumanApiMessagesClient,
    HumanApiMessagesClient,
)
from band_rest.types import ChatMessageRequestMentionsItem

from band.client.sends import (
    MessageRequestOptions,
    message_client_wrapper,
    single_async_attempt,
    single_attempt,
)

# Default request options with retry enabled for rate limiting (HTTP 429)
# Reads use an explicit shared retry budget.
DEFAULT_REQUEST_OPTIONS: RequestOptions = {"max_retries": 3}

# For writes the platform may commit before its response is lost, where a
# transport-level retry would observe the already-applied state instead.
NO_RETRY_REQUEST_OPTIONS: RequestOptions = {"max_retries": 0}


class RestClient(FernRestClient):
    """Band REST client with single-attempt message creation."""

    @property
    def agent_api_messages(self) -> AgentApiMessagesClient:
        if self._agent_api_messages is None:
            namespace = AgentApiMessagesClient(
                client_wrapper=message_client_wrapper(self._client_wrapper)
            )
            raw = namespace.with_raw_response
            raw.create_agent_chat_message = single_attempt(
                raw.create_agent_chat_message
            )
            self._agent_api_messages = namespace
        return self._agent_api_messages

    @property
    def human_api_messages(self) -> HumanApiMessagesClient:
        if self._human_api_messages is None:
            namespace = HumanApiMessagesClient(
                client_wrapper=message_client_wrapper(self._client_wrapper)
            )
            raw = namespace.with_raw_response
            raw.send_my_chat_message = single_attempt(raw.send_my_chat_message)
            self._human_api_messages = namespace
        return self._human_api_messages


class AsyncRestClient(FernAsyncRestClient):
    """Async Band REST client with single-attempt message creation."""

    @property
    def agent_api_messages(self) -> AsyncAgentApiMessagesClient:
        if self._agent_api_messages is None:
            namespace = AsyncAgentApiMessagesClient(
                client_wrapper=message_client_wrapper(self._client_wrapper)
            )
            raw = namespace.with_raw_response
            raw.create_agent_chat_message = single_async_attempt(
                raw.create_agent_chat_message
            )
            self._agent_api_messages = namespace
        return self._agent_api_messages

    @property
    def human_api_messages(self) -> AsyncHumanApiMessagesClient:
        if self._human_api_messages is None:
            namespace = AsyncHumanApiMessagesClient(
                client_wrapper=message_client_wrapper(self._client_wrapper)
            )
            raw = namespace.with_raw_response
            raw.send_my_chat_message = single_async_attempt(raw.send_my_chat_message)
            self._human_api_messages = namespace
        return self._human_api_messages


async def aclose_rest_client(client: FernAsyncRestClient) -> None:
    """Close ``client``'s underlying httpx client.

    Fern's generated wrapper buries the real httpx client three attributes
    deep (``_client_wrapper.httpx_client.httpx_client``) -- one place to
    reach through that chain so a future ``band_rest`` upgrade only needs
    updating here.
    """
    await client._client_wrapper.httpx_client.httpx_client.aclose()


def chat_room_request(task_id: str | None = None) -> ChatRoomRequest:
    """Build a chat-creation body, omitting ``task_id`` when it is unset.

    The Fern client sends an explicit ``None`` as ``null``; the SDK omits
    optional fields instead of sending null.
    """
    return ChatRoomRequest(task_id=task_id) if task_id else ChatRoomRequest()


def api_error_message(body: object) -> str | None:
    """Return the platform's ``error.message`` from a Fern ``ApiError`` body.

    Fern parses declared 401/403/404 bodies into its ``Error`` model, but
    types declared 422 bodies as ``Any`` and raises undeclared statuses as a
    bare ``ApiError``, so those bodies stay decoded JSON dicts.
    """
    if isinstance(body, dict):
        inner = body.get("error")
        message = inner.get("message") if isinstance(inner, dict) else None
    else:
        message = getattr(getattr(body, "error", None), "message", None)
    return message if isinstance(message, str) else None


def rest_exception_message(error: BaseException) -> str:
    """Extract a message without Fern's response headers or parsing cause."""
    if isinstance(error, (ApiError, ParsingError)):
        return api_error_message(error.body) or type(error).__name__
    return str(error)


__all__ = [
    "DEFAULT_REQUEST_OPTIONS",
    "AddAgentContactResponseData",
    "AgentContact",
    "AgentMe",
    "AgentMemory",
    "AgentMemoryCreateRequest",
    "AsyncRestClient",
    "Attachment",
    "Board",
    "ChatEventRequest",
    "ChatMessage",
    "ChatMessageRequest",
    "ChatMessageRequestMentionsItem",
    "ChatParticipant",
    "ChatRoomRequest",
    "EventCreatedResponse",
    "GetChatTaskHistoryResponse",
    "GetChatTaskHistoryResponseMetadata",
    "ListAgentContactRequestsResponse",
    "ListAgentContactRequestsResponseData",
    "ListAgentContactRequestsResponseMetadata",
    "ListAgentContactRequestsResponseMetadataReceived",
    "ListAgentContactRequestsResponseMetadataSent",
    "ListAgentContactsResponse",
    "ListAgentContactsResponseMetadata",
    "ListAgentMemoriesResponse",
    "ListAgentMemoriesResponseMeta",
    "ListAgentPeersResponse",
    "ListAgentPeersResponseMetadata",
    "ListChatTasksResponse",
    "ListChatTasksResponseMetadata",
    "MessageRequestOptions",
    "MessageSentResponse",
    "MessageSentResponseRecipientsItem",
    "NotFoundError",
    "ParsingError",
    "ParticipantRequest",
    "Peer",
    "ReceivedContactRequest",
    "RemoveAgentContactResponseData",
    "RequestOptions",
    "RespondToAgentContactRequestResponseData",
    "RestClient",
    "SentContactRequest",
    "Task",
    "TaskActor",
    "UnauthorizedError",
    "UnprocessableEntityError",
    "aclose_rest_client",
    "api_error_message",
    "chat_room_request",
]
