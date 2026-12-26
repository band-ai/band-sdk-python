"""A2A Gateway Adapter that exposes Band peers as A2A endpoints."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import ClassVar
from uuid import uuid4

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.types import Task, TaskState, TaskStatus
from band_rest import Peer
from band_rest.core.api_error import ApiError
from band_rest.core.parse_error import ParsingError
from band_sdk_core import AgentFailure
from typing_extensions import Unpack

from band.client.rest import (
    DEFAULT_REQUEST_OPTIONS,
    AsyncRestClient,
    ChatEventRequest,
    ChatMessageRequest,
    ChatMessageRequestMentionsItem,
    ChatRoomRequest,
    ParticipantRequest,
    rest_exception_message,
)
from band.converters.a2a_gateway import GatewayHistoryConverter
from band.core.content import BLANK_CONTENT_ERROR
from band.core.exceptions import MessagePostError, RoomExecutionStoppedError
from band.core.protocols import (
    FAILURE_CODE_TIMEOUT,
    AgentToolsProtocol,
    FailureMetadataKey,
)
from band.core.redaction import redact_credentials, redact_credentials_deep
from band.core.simple_adapter import SimpleAdapter
from band.core.types import (
    Capability,
    Emit,
    FeatureKwargs,
    MessageType,
    PlatformMessage,
)
from band.integrations.a2a.gateway.config import A2AGatewayAdapterConfig
from band.integrations.a2a.gateway.server import GatewayServer
from band.integrations.a2a.gateway.types import GatewaySessionState, PendingA2ATask
from band.integrations.a2a.protocol import snapshot_task
from band.platform.posting import post_event, post_message_id

logger = logging.getLogger(__name__)

_PROVIDER = "a2a-gateway"


@dataclass
class GatewayRequest:
    """Band routing and A2A state for one gateway request."""

    peer: Peer
    room_id: str
    context_id: str
    pending: PendingA2ATask


class BandAgentExecutor(AgentExecutor):
    """Adapt one official A2A handler execution to a Band peer."""

    def __init__(self, adapter: A2AGatewayAdapter, peer_slug: str) -> None:
        self.adapter = adapter
        self.peer_slug = peer_slug

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        await self.adapter._execute_a2a(self.peer_slug, context, event_queue)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        await self.adapter._cancel_a2a(context, event_queue)


def slugify(name: str) -> str:
    """Convert name to URL-safe slug.

    Args:
        name: The name to slugify.

    Returns:
        URL-safe slug (lowercase, alphanumeric with dashes).
    """
    slug = name.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)  # Replace non-alphanumeric with -
    return slug.strip("-")  # Remove leading/trailing dashes


_GATEWAY_ERROR_MAX_CHARS = 240


def _sanitize_gateway_error_message(exc: BaseException) -> str:
    """Redact bearer tokens/API keys before an internal exception message
    reaches an external A2A client, and cap its length."""
    trimmed = rest_exception_message(exc).strip()
    if not trimmed:
        return "Unknown error"
    redacted = redact_credentials(trimmed)
    if len(redacted) <= _GATEWAY_ERROR_MAX_CHARS:
        return redacted
    return f"{redacted[: _GATEWAY_ERROR_MAX_CHARS - 3]}..."


class A2AGatewayAdapter(SimpleAdapter[GatewaySessionState]):
    """Gateway adapter exposing Band peers as A2A endpoints.

    This adapter enables remote A2A agents to interact with Band platform
    peers through standard A2A HTTP endpoints. It acts as a bridge:
    - Receives A2A messages via HTTP server
    - Creates/reuses Band chat rooms for context management
    - Sends messages to peers via REST API
    - Streams responses back via SSE

    Uses direct REST client (not AgentToolsProtocol) because:
    - AgentToolsProtocol is room-bound (passed in on_message with room context)
    - Gateway receives HTTP requests outside of on_message() context
    - Gateway needs to send messages to SPECIFIC rooms

    Example:
        from band import Agent
        from band.integrations.a2a.gateway import (
            A2AGatewayAdapter,
            A2AGatewayAdapterConfig,
        )

        adapter = A2AGatewayAdapter(
            A2AGatewayAdapterConfig(gateway_url="http://localhost:10000", port=10000)
        )
        agent = Agent.create(
            adapter=adapter,
            agent_id="sap-gateway",
            api_key="your-api-key",
        )
        await agent.run()
    """

    SUPPORTED_EMIT: ClassVar[frozenset[Emit]] = frozenset()
    SUPPORTED_CAPABILITIES: ClassVar[frozenset[Capability]] = frozenset()

    @property
    def judges_turns(self) -> bool:
        """Peer messages go back to an A2A caller, not the room: never judged."""
        return False

    def __init__(
        self,
        config: A2AGatewayAdapterConfig | None = None,
        *,
        rest_client: AsyncRestClient | None = None,
        **features: Unpack[FeatureKwargs],
    ) -> None:
        """Initialize gateway adapter.

        Args:
            config: Gateway address, port, and response timeout — see
                :class:`A2AGatewayAdapterConfig`.
            rest_client: Optional ``AsyncRestClient`` injection seam (tests).
                Normally the client is built at startup from the platform
                connection the runtime injects — the credentials given to
                ``Agent.create()`` are not repeated here.
        """
        super().__init__(
            history_converter=GatewayHistoryConverter(),
            **features,
        )
        self.config = config or A2AGatewayAdapterConfig()

        # Direct REST client for room/message operations; built at startup
        # from the injected platform connection unless a seam is provided.
        self._rest: AsyncRestClient | None = rest_client

        # Peers keyed by slug (primary) and UUID (fallback)
        self._peers: dict[str, Peer] = {}  # slug → Peer
        self._peers_by_uuid: dict[str, Peer] = {}  # uuid → Peer
        self._server: GatewayServer | None = None

        # Session state (rehydrated from history)
        self._context_to_room: dict[str, str] = {}
        self._room_participants: dict[str, set[str]] = {}

        # Request/response correlation
        self._pending_tasks: dict[str, PendingA2ATask] = {}  # room_id → task

    async def on_started(self, agent_name: str, agent_description: str) -> None:
        """Fetch peers via REST and start HTTP server.

        Args:
            agent_name: Name of this agent.
            agent_description: Description of this agent.
        """
        await super().on_started(agent_name, agent_description)

        if self._rest is None:
            self._rest = self.build_rest_client()

        # Fetch ALL peers at startup using REST client (with pagination)
        all_peers = await self._fetch_all_peers()

        # Build slug and UUID mappings
        for peer in all_peers:
            slug = slugify(peer.name)
            self._peers[slug] = peer
            self._peers_by_uuid[peer.id] = peer

        logger.info("Discovered %d peers for gateway", len(self._peers))

        # Create and start HTTP server with peer routes
        self._server = GatewayServer(
            peers=self._peers,
            gateway_url=self.config.public_url,
            port=self.config.port,
            executor_factory=partial(BandAgentExecutor, self),
        )
        await self._server.start()

        logger.info("Gateway HTTP server started on port %d", self._server.bound_port)

    @property
    def rest(self) -> AsyncRestClient:
        """The gateway's REST client; raises before the agent starts."""
        return self.require_rest_client(self._rest)

    async def _fetch_all_peers(self) -> list[Peer]:
        """Fetch every peer page using the REST client's retry policy."""
        all_peers: list[Peer] = []
        page = 1
        page_size = 100

        while True:
            response = await self.rest.agent_api_peers.list_agent_peers(
                page=page,
                page_size=page_size,
                request_options=DEFAULT_REQUEST_OPTIONS,
            )
            all_peers.extend(response.data)

            if len(response.data) < page_size:
                return all_peers
            page += 1

    async def on_message(
        self,
        msg: PlatformMessage,
        tools: AgentToolsProtocol,
        history: GatewaySessionState,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> None:
        """Receive Band response, correlate with pending A2A task.

        This is called when a peer responds in a room. We correlate the
        response with the pending A2A task and stream it back via SSE.

        Note: We don't use `tools` here - all operations use self._rest.
        The tools parameter is room-bound and we need room-specific operations.

        Args:
            msg: Platform message from peer.
            tools: Agent tools (not used - we use REST client).
            history: Converted history as GatewaySessionState.
            participants_msg: Participants update message, or None.
            contacts_msg: Contact changes broadcast message, or None.
            is_session_bootstrap: True if this is first message from room.
            room_id: The room identifier.
        """
        # Rehydrate on bootstrap
        if is_session_bootstrap and history:
            self._rehydrate(history)

        # Find pending task for this room.
        pending = self._pending_tasks.get(room_id)
        if pending:
            logger.debug(
                "A2A response received: room=%s task=%s type=%s",
                room_id,
                pending.task.id,
                msg.message_type,
            )
            await self._publish_band_response(pending, msg)
        else:
            logger.debug(
                "Ignoring Band message without pending A2A task: room=%s", room_id
            )

    async def on_cleanup(self, room_id: str) -> None:
        """Clean up resources for a room.

        Args:
            room_id: The room identifier.
        """
        pending = self._pending_tasks.pop(room_id, None)
        if pending:
            await pending.fail("Band room closed before the A2A response completed")
        logger.debug("Cleaned up gateway resources for room %s", room_id)

    async def cleanup_all(self) -> None:
        """Fail responses and join the server's executors, retaining failed steps."""
        errors: list[Exception] = []
        for room_id, pending in list(self._pending_tasks.items()):
            try:
                await pending.fail(
                    "Gateway shut down before the Band response completed"
                )
            except Exception as exc:  # noqa: BLE001 -- retain failed responses and continue teardown
                errors.append(exc)
            else:
                if self._pending_tasks.get(room_id) is pending:
                    del self._pending_tasks[room_id]
        if self._server:
            try:
                await self._server.stop()
            except Exception as exc:  # noqa: BLE001 -- preserve both response and server errors
                errors.append(exc)
            else:
                self._server = None
        if errors:
            raise ExceptionGroup(
                "A2A gateway cleanup failed; retry host shutdown", errors
            )
        logger.info("Gateway adapter stopped")

    def _resolve_peer(self, peer_id: str) -> Peer | None:
        """Resolve peer by slug or UUID.

        Args:
            peer_id: Peer slug or UUID.

        Returns:
            Peer if found, None otherwise.
        """
        # Try slug first (primary)
        if peer_id in self._peers:
            return self._peers[peer_id]
        # Try UUID fallback
        return self._peers_by_uuid.get(peer_id)

    def _make_task(self, context: RequestContext) -> Task:
        """Create the task event emitted before Band execution starts."""
        return Task(
            id=context.task_id,
            context_id=context.context_id,
            status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
        )

    async def _execute_a2a(
        self, peer_id: str, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Bridge one official A2A execution to a Band room."""
        try:
            request = await self._establish_request(peer_id, context, event_queue)
        except Exception:
            logger.exception(
                "A2A request setup failed: peer=%s context=%s",
                peer_id,
                context.context_id,
            )
            raise
        logger.info(
            "A2A request started: peer=%s room=%s context=%s task=%s",
            peer_id,
            request.room_id,
            request.context_id,
            request.pending.task.id,
        )
        try:
            async with self.pending_task(request.room_id, request.pending):
                await self._announce_request(request)
                if not await self._send_to_band(request, context):
                    return
                completed = await self._await_response(request)
        except asyncio.CancelledError:
            logger.debug(
                "A2A request cancelled: room=%s task=%s",
                request.room_id,
                request.pending.task.id,
            )
            raise
        except Exception as exc:
            logger.exception(
                "A2A request failed: room=%s context=%s task=%s",
                request.room_id,
                request.context_id,
                request.pending.task.id,
            )
            failure = AgentFailure(
                _PROVIDER,
                _sanitize_gateway_error_message(exc),
                type(exc).__name__,
            )
            await request.pending.fail("A2A request failed", failure=failure.to_dict())
            raise
        else:
            if completed:
                logger.info(
                    "A2A request completed: room=%s task=%s",
                    request.room_id,
                    request.pending.task.id,
                )

    async def _establish_request(
        self, peer_id: str, context: RequestContext, event_queue: EventQueue
    ) -> GatewayRequest:
        """Resolve the peer and create its Band room and A2A task state."""
        peer = self._resolve_peer(peer_id)
        if not peer:
            logger.warning("A2A request target not found: peer=%s", peer_id)
            raise ValueError(f"Peer not found: {peer_id}")

        room_id, context_id = await self._get_or_create_room(
            context.context_id, peer.id
        )
        task = self._make_task(context)
        return GatewayRequest(
            peer=peer,
            room_id=room_id,
            context_id=context_id,
            pending=PendingA2ATask(task=task, event_queue=event_queue),
        )

    async def _announce_request(self, request: GatewayRequest) -> None:
        """Publish the initial working task and retain its Band context."""
        await request.pending.event_queue.enqueue_event(
            snapshot_task(request.pending.task)
        )
        await self._emit_context_event(request.room_id, request.context_id)

    async def _send_to_band(
        self, request: GatewayRequest, context: RequestContext
    ) -> bool:
        """Send the A2A request text to the selected Band peer."""
        content = context.get_user_input()
        try:
            message_id = await post_message_id(
                rest=self.rest,
                room_id=request.room_id,
                request=ChatMessageRequest(
                    content=f"@{request.peer.name} {content}",
                    mentions=[
                        ChatMessageRequestMentionsItem(
                            id=request.peer.id, name=request.peer.name
                        )
                    ],
                ),
            )
        except (
            MessagePostError,
            ApiError,
            ParsingError,
            RoomExecutionStoppedError,
        ) as exc:
            kind = exc.kind if isinstance(exc, MessagePostError) else None
            failure = AgentFailure(
                _PROVIDER,
                _sanitize_gateway_error_message(exc),
                kind or type(exc).__name__,
            )
            logger.warning(
                "A2A post in room %s failed: %s", request.room_id, failure.message
            )
            # Returning lets the official handler close its stream after
            # delivering the terminal task instead of raising a second error.
            await request.pending.fail("A2A request failed", failure=failure.to_dict())
            return False
        if message_id is None:
            # post_message refused blank content instead of posting -- fail
            # now rather than have _await_response wait out the full
            # response_timeout_s for a reply to a message that was never
            # sent (mirrors ACP's handle_prompt).
            raise ValueError(BLANK_CONTENT_ERROR)
        logger.debug(
            "A2A request sent to Band: room=%s task=%s message=%s",
            request.room_id,
            request.pending.task.id,
            message_id,
        )
        return True

    async def _await_response(self, request: GatewayRequest) -> bool:
        """Wait for a terminal Band reply; False when it timed out instead."""
        try:
            if self.config.response_timeout_s is None:
                await request.pending.done.wait()
            else:
                async with asyncio.timeout(self.config.response_timeout_s):
                    await request.pending.done.wait()
        except TimeoutError:
            logger.warning(
                "A2A response timed out: room=%s task=%s timeout=%ss",
                request.room_id,
                request.pending.task.id,
                self.config.response_timeout_s,
            )
            failure = AgentFailure(
                _PROVIDER,
                "Timed out waiting for a Band response",
                FAILURE_CODE_TIMEOUT,
            )
            await request.pending.fail(failure.message, failure=failure.to_dict())
            return False
        return True

    @asynccontextmanager
    async def pending_task(
        self, room_id: str, pending: PendingA2ATask
    ) -> AsyncIterator[PendingA2ATask]:
        """Register one pending request and always release its room slot."""
        if room_id in self._pending_tasks:
            # The message reaches the remote A2A client; keep the internal
            # room id out of it.
            logger.warning("Rejected concurrent A2A request: room=%s", room_id)
            raise RuntimeError(
                "The peer is still processing a previous request for this context"
            )
        self._pending_tasks[room_id] = pending
        logger.debug(
            "Registered pending A2A task: room=%s task=%s", room_id, pending.task.id
        )
        try:
            yield pending
        finally:
            self._pending_tasks.pop(room_id, None)
            logger.debug(
                "Released pending A2A task: room=%s task=%s", room_id, pending.task.id
            )

    async def _cancel_a2a(
        self, context: RequestContext, event_queue: EventQueue
    ) -> None:
        """Publish the official terminal cancellation event."""
        task = context.current_task or self._make_task(context)
        await PendingA2ATask(task=task, event_queue=event_queue).cancel()

    async def _get_or_create_room(
        self, context_id: str | None, target_peer_id: str
    ) -> tuple[str, str]:
        """Get existing room for context or create a new one.

        Args:
            context_id: A2A context ID (may be None for new conversations).
            target_peer_id: Target peer to add to room.

        Returns:
            Tuple of (room_id, context_id).
        """
        # New or None context_id → create new room
        if context_id is None or context_id not in self._context_to_room:
            # Create new room via REST
            response = await self.rest.agent_api_chats.create_agent_chat(
                chat=ChatRoomRequest(),
                request_options=DEFAULT_REQUEST_OPTIONS,
            )
            room_id = response.data.id

            # Add target peer to room
            await self.rest.agent_api_participants.add_agent_chat_participant(
                chat_id=room_id,
                participant=ParticipantRequest(
                    participant_id=target_peer_id, role="member"
                ),
                request_options=DEFAULT_REQUEST_OPTIONS,
            )

            context_id = context_id or str(uuid4())
            self._context_to_room[context_id] = room_id
            self._room_participants[room_id] = {target_peer_id}

            logger.info(
                "Created new room %s for context %s with peer %s",
                room_id,
                context_id,
                target_peer_id,
            )
        else:
            # Existing context → use existing room
            room_id = self._context_to_room[context_id]

            # Same context, different peer → add to room (multi-agent conversation)
            if target_peer_id not in self._room_participants.get(room_id, set()):
                await self.rest.agent_api_participants.add_agent_chat_participant(
                    chat_id=room_id,
                    participant=ParticipantRequest(
                        participant_id=target_peer_id, role="member"
                    ),
                    request_options=DEFAULT_REQUEST_OPTIONS,
                )
                self._room_participants.setdefault(room_id, set()).add(target_peer_id)

                logger.info(
                    "Added peer %s to existing room %s (context=%s)",
                    target_peer_id,
                    room_id,
                    context_id,
                )

        return room_id, context_id

    def _rehydrate(self, history: GatewaySessionState) -> None:
        """Restore session state from history.

        Args:
            history: Session state extracted from platform history.
        """
        # Restore context → room mappings
        for context_id, room_id in history.context_to_room.items():
            if context_id not in self._context_to_room:
                self._context_to_room[context_id] = room_id
                logger.debug("Restored context mapping: %s → %s", context_id, room_id)

        # Restore room participants
        for room_id, participants in history.room_participants.items():
            existing = self._room_participants.get(room_id, set())
            self._room_participants[room_id] = existing | participants

        logger.info(
            "Rehydrated gateway state: %d contexts, %d rooms",
            len(self._context_to_room),
            len(self._room_participants),
        )

    async def _publish_band_response(
        self, pending: PendingA2ATask, msg: PlatformMessage
    ) -> None:
        """Translate Band's message category into an A2A task intent."""
        if msg.message_type == MessageType.ERROR:
            # The peer's own adapter already built this AgentFailure (see
            # to_failure_event) -- relay it rather than re-tagging its
            # provider as "a2a-gateway", but still redact credentials the
            # peer's own message may embed before it reaches an external
            # A2A client, same as this gateway's own exception path.
            failure = (
                msg.metadata.get(FailureMetadataKey.FAILURE)
                if isinstance(msg.metadata, dict)
                else None
            )
            if isinstance(failure, dict):
                failure = redact_credentials_deep(failure)
            else:
                failure = None
            await pending.fail(redact_credentials(msg.content), failure=failure)
        elif msg.message_type in ("thought", "tool_call", "tool_result"):
            await pending.report_progress(msg.content)
        else:
            await pending.complete_with_message(msg.content)

    async def _emit_context_event(self, room_id: str, context_id: str) -> None:
        """Emit a task event to persist context mapping in history.

        This enables session rehydration when the agent rejoins.

        Args:
            room_id: The room ID.
            context_id: The A2A context ID.
        """
        await post_event(
            rest=self.rest,
            room_id=room_id,
            request=ChatEventRequest(
                content="A2A gateway context",
                message_type="task",
                metadata={
                    "gateway_context_id": context_id,
                    "gateway_room_id": room_id,
                },
            ),
        )
