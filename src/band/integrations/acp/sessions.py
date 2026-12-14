"""Session operations on a connected ACP agent."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable
from typing import TypeVar, cast

from acp.exceptions import RequestError
from acp.schema import (
    LoadSessionResponse,
    NewSessionResponse,
    SetSessionConfigOptionResponse,
    StopReason,
    TextContentBlock,
)

from band.integrations.acp.collecting import ACPCollectingClient
from band.integrations.acp.permissions import ElicitationHandler, PermissionHandler
from band.integrations.acp.session_config import (
    SessionConfigOption,
    session_config_options,
)
from band.integrations.acp.stream import TurnSink
from band.integrations.acp.transport import ACPConnectionProtocol
from band.integrations.acp.types import CollectedChunk
from band.integrations.mcp.backends import BandMCPTransport

logger = logging.getLogger(__name__)
ACP_SESSION_LOAD_TIMEOUT_SECONDS = 5.0
# session/cancel is a notification; only a wedged agent that stops reading
# stdin can hold its write, and a turn unwinding behind it holds its room.
ACP_SESSION_CANCEL_TIMEOUT_SECONDS = 5.0
Response = TypeVar("Response")


class ACPSessionRestoreError(RuntimeError):
    """A retained session could not be restored; its identity is kept."""

    def __init__(self, session_id: str, reason: str) -> None:
        super().__init__(f"ACP session {session_id} could not be restored: {reason}")
        self.session_id = session_id


def request_error_text(error: RequestError) -> str:
    """Return the error's message with the ``data.details`` an agent attached.

    TypeScript ACP agents (OMP among them) answer a request whose handler threw
    with a generic ``Internal error`` and put the handler's message in
    ``data.details``, so the message alone does not say what failed.
    """
    details = error.data.get("details") if isinstance(error.data, dict) else None
    if not isinstance(details, str) or not details:
        return str(error)
    return f"{error} ({details})"


class ACPSessionOperations(ABC):
    """Control sessions through a lifecycle-owned connection."""

    def __init__(self) -> None:
        self._client: ACPCollectingClient | None = None
        self._connection_failed = False
        self._agent_mcp_transport = BandMCPTransport.HTTP
        self._agent_supports_session_load = False
        self._agent_supports_session_close = False
        self._config_lock = asyncio.Lock()

    @abstractmethod
    async def ensure_connection(self) -> ACPConnectionProtocol:
        """Return the lifecycle owner's active connection."""
        raise NotImplementedError

    async def create_session(self, *, cwd: str, mcp_servers: list[object]) -> str:
        session = await self.create_session_response(cwd=cwd, mcp_servers=mcp_servers)
        return session.session_id

    async def create_session_response(
        self, *, cwd: str, mcp_servers: list[object]
    ) -> NewSessionResponse:
        conn = await self.ensure_connection()
        response = cast(
            NewSessionResponse,
            await self._request(conn.new_session(cwd=cwd, mcp_servers=mcp_servers)),
        )
        self._record_config_options(response.session_id, response)
        return response

    async def load_session(
        self,
        *,
        cwd: str,
        session_id: str,
        mcp_servers: list[object],
    ) -> bool:
        return (
            await self.load_session_response(
                cwd=cwd,
                session_id=session_id,
                mcp_servers=mcp_servers,
            )
        ) is not None

    async def load_session_response(
        self,
        *,
        cwd: str,
        session_id: str,
        mcp_servers: list[object],
    ) -> LoadSessionResponse | None:
        """Load a persisted session; ``None`` only when the agent has no such session.

        ``None`` means the connection does not advertise ``loadSession`` or the
        agent explicitly rejected the id as missing, so the caller may start a
        fresh session. Silence or any other refusal raises, because the load may
        still complete on this process and a replacement beside it is unsafe.

        Raises:
            ACPSessionRestoreError: The agent did not answer the load or
                refused it for a reason other than a missing session.
        """
        try:
            return await self.restore_session_response(
                cwd=cwd, session_id=session_id, mcp_servers=mcp_servers
            )
        except ACPSessionRestoreError as error:
            match error.__cause__:
                case None:
                    return None
                case RequestError() as cause if self._is_missing_session_error(cause):
                    logger.info("ACP session %s is no longer available", session_id)
                    return None
                case _:
                    raise

    async def restore_session_response(
        self,
        *,
        cwd: str,
        session_id: str,
        mcp_servers: list[object],
    ) -> LoadSessionResponse:
        """Load exactly ``session_id``; any refusal raises instead of falling back.

        Raises:
            ACPSessionRestoreError: The connection does not advertise
                ``loadSession`` (no cause), or the agent refused or did not
                answer the load (its cause).
        """
        if not self._agent_supports_session_load:
            raise ACPSessionRestoreError(
                session_id, "the connection does not advertise loadSession"
            )
        conn = await self.ensure_connection()
        try:
            async with asyncio.timeout(ACP_SESSION_LOAD_TIMEOUT_SECONDS):
                response = cast(
                    LoadSessionResponse,
                    await self._request(
                        conn.load_session(
                            cwd=cwd, session_id=session_id, mcp_servers=mcp_servers
                        )
                    ),
                )
        except TimeoutError as error:
            raise ACPSessionRestoreError(
                session_id,
                f"no answer within {ACP_SESSION_LOAD_TIMEOUT_SECONDS} seconds",
            ) from error
        except RequestError as error:
            raise ACPSessionRestoreError(
                session_id, request_error_text(error)
            ) from error
        self._record_config_options(session_id, response)
        return response

    async def set_config_option(
        self,
        *,
        session_id: str,
        config_id: str,
        value: str,
    ) -> SetSessionConfigOptionResponse | None:
        """Set one advertised select option and return the refreshed catalog."""
        conn = await self.ensure_connection()
        response = await self._request(
            conn.set_config_option(
                session_id=session_id,
                config_id=config_id,
                value=value,
            )
        )
        self._record_config_options(session_id, response)
        return response

    def config_options(self, session_id: str) -> tuple[SessionConfigOption, ...]:
        """The session's live catalog: its setup response, then every change."""
        if self._client is None:
            return ()
        return self._client.config_options(session_id)

    @property
    def config_lock(self) -> asyncio.Lock:
        """Held across a runtime switch."""
        return self._config_lock

    def _record_config_options(self, session_id: str, response: object) -> None:
        options = session_config_options(response)
        if options is not None and self._client is not None:
            self._client.record_config_options(session_id, options)

    async def close_session(self, session_id: str) -> None:
        """Close a session when the agent advertised lifecycle support."""
        if self._client is not None:
            self._client.forget_session(session_id)
        if not self._agent_supports_session_close:
            return
        conn = await self.ensure_connection()
        await self._request(conn.close_session(session_id))

    async def prompt(
        self,
        *,
        session_id: str,
        prompt_text: str,
        sink: TurnSink | None = None,
    ) -> list[CollectedChunk]:
        """Run one prompt to its end and return the chunks it collected."""
        await self.prompt_turn(
            session_id=session_id, prompt_text=prompt_text, sink=sink
        )
        return self.get_collected_chunks(session_id)

    async def prompt_turn(
        self,
        *,
        session_id: str,
        prompt_text: str,
        sink: TurnSink | None = None,
    ) -> StopReason:
        """Run one prompt to its end and return why the agent stopped."""
        conn = await self.ensure_connection()
        if sink is not None and self._client is not None:
            self._client.set_sink(session_id, sink)
        try:
            response = await self._request(
                conn.prompt(
                    session_id=session_id, prompt=[TextContentBlock(text=prompt_text)]
                )
            )
            if self._client is not None:
                await self._client.flush(session_id)
        finally:
            if self._client is not None:
                self._client.set_sink(session_id, None)
        return response.stop_reason

    async def cancel_turn(self, session_id: str) -> None:
        """Tell the agent to stop a room's in-flight prompt."""
        conn = await self.ensure_connection()
        async with asyncio.timeout(ACP_SESSION_CANCEL_TIMEOUT_SECONDS):
            await self._request(conn.cancel(session_id))

    async def _request(self, operation: Awaitable[Response]) -> Response:
        try:
            return await operation
        except ConnectionError:
            self._connection_failed = True
            raise

    def reset_session(self, session_id: str) -> None:
        if self._client is not None:
            self._client.reset_session(session_id)

    def set_permission_handler(
        self,
        session_id: str,
        handler: PermissionHandler | None,
    ) -> None:
        if self._client is not None:
            self._client.set_permission_handler(session_id, handler)

    def set_elicitation_handler(
        self,
        session_id: str,
        handler: ElicitationHandler | None,
    ) -> None:
        if self._client is not None:
            self._client.set_elicitation_handler(session_id, handler)

    def get_collected_chunks(self, session_id: str) -> list[CollectedChunk]:
        if self._client is None:
            return []
        return self._client.get_collected_chunks(session_id)

    @property
    def client(self) -> ACPCollectingClient | None:
        """The active client for operations beyond the runtime session interface."""
        return self._client

    @property
    def agent_mcp_transport(self) -> BandMCPTransport:
        """The MCP transport the connected agent negotiated during ``start()``."""
        return self._agent_mcp_transport

    @staticmethod
    def _is_missing_session_error(error: RequestError) -> bool:
        """Whether an ACP ``session/load`` failure means the session is absent."""
        text = request_error_text(error).lower()
        return error.code == -32002 or ("session" in text and "not found" in text)
