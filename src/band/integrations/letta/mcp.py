"""The Band MCP tool path for the Letta adapter.

``LettaMCPBridge`` owns everything between the adapter and the Letta server's
tool surface: the self-hosted in-process ``LocalMCPServer``, its registration
in Letta (lookup/create with conflict recovery), tool discovery, and the
resolved send-tool names.  It lives apart from the adapter because this is
where the Letta-server behavioral quirks are handled — soft-deleted
registration names, the deregister-then-die teardown wedge, create/retry
races — see the method docstrings.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Sequence
from http import HTTPStatus
from typing import Any
from uuid import uuid4

from band.integrations.letta.config import LettaMCPConfig
from band.integrations.letta.prompts import (
    SEND_EVENT_TOOL_NAMES,
    SEND_MESSAGE_TOOL_NAMES,
)
from band.integrations.mcp import (
    BandMCPBackend,
    BandMCPBackendSettings,
    SharedBandMCPBackend,
)
from band.integrations.mcp.engine import RoomCallScope, RoomToolResolver
from band.integrations.mcp.local_server import LOCAL_MCP_HTTP_PATH, LOCAL_MCP_SSE_PATH
from band.runtime.tools import ToolDefinition

logger = logging.getLogger(__name__)

# Transport -> the LocalMCPServer mount path serving it.
_MCP_URL_PATHS: dict[str, str] = {
    "sse": LOCAL_MCP_SSE_PATH,
    "streamable_http": LOCAL_MCP_HTTP_PATH,
}


# How a failed Letta API call is described: its class and HTTP status only.
API_FAILURE_WITH_STATUS = "{name} (HTTP {status})"


def _echoes_request(error: Exception) -> bool:
    """Whether ``error`` is a Letta API error, whose text carries the response
    ``body``, which can echo the submitted config and its bearer token."""
    return hasattr(error, "body")


def _status_code(error: Exception) -> int | None:
    """The HTTP status a Letta API error carries, if any."""
    return getattr(error, "status_code", None)


def _registration_failure(error: Exception) -> str:
    """``error``, described without a Letta API error's text."""
    if not _echoes_request(error):
        return str(error)
    status = _status_code(error)
    name = type(error).__name__
    if status is None:
        return name
    return API_FAILURE_WITH_STATUS.format(name=name, status=status)


def _safe_cause(error: Exception) -> Exception | None:
    """``error`` to chain, or ``None`` for a Letta API error: a logged
    traceback prints the whole chain."""
    return None if _echoes_request(error) else error


async def bounded_teardown(
    operation: Awaitable[Any], *, timeout_s: float, action: str
) -> bool:
    """Run a Letta teardown operation without letting it fail or wedge shutdown."""
    try:
        await asyncio.wait_for(operation, timeout=timeout_s)
        return True
    except TimeoutError:
        logger.warning(
            "Timed out after %.2fs while trying to %s; continuing teardown",
            timeout_s,
            action,
        )
    except Exception as e:  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
        logger.warning("Failed to %s during Letta teardown: %s", action, e)
    return False


class LettaMCPBridge:
    """One adapter instance's Band MCP tool path.

    The bridge talks to the adapter through exactly two seams: the room-scoped
    ``get_tools`` and ``call_scope`` it hands the self-hosted server, and the resolved
    ``send_message_tool``/``send_event_tool`` names the adapter's prompt and
    silent-reporting set read back.  The Letta client is passed per call — the
    adapter owns its lifecycle.
    """

    def __init__(
        self,
        config: LettaMCPConfig,
        *,
        tool_definitions: Sequence[ToolDefinition],
        get_tools: RoomToolResolver,
        call_scope: RoomCallScope,
        teardown_timeout_s: float,
    ) -> None:
        self._config = config
        self._tool_definitions = list(tool_definitions)
        self._get_tools = get_tools
        self._call_scope = call_scope
        self._teardown_timeout_s = teardown_timeout_s

        # Self-hosted MCP backend, never started in external mode.
        self.backend = SharedBandMCPBackend(self._backend_settings)
        # Registration id and tool ids in Letta (populated by ensure_ready).
        self.server_id: str | None = None
        self.tool_ids: list[str] = []
        # The URL this process last registered or repointed a row at.
        self._last_server_url: str | None = None
        # Send-tool names resolved from the registered server's discovered
        # tools; the first known alias is the pre-discovery fallback.
        self.send_message_tool: str = SEND_MESSAGE_TOOL_NAMES[0]
        self.send_event_tool: str = SEND_EVENT_TOOL_NAMES[0]

    @property
    def ready(self) -> bool:
        """Whether the tool path is registered, discovered, and (self-hosted)
        registered at the URL of a server that is still running."""
        if self.server_id is None:
            return False
        backend = self.backend.current
        return backend is None or (
            backend.is_running and self._last_server_url == self._served_url(backend)
        )

    @property
    def _self_hosted(self) -> bool:
        return self._config.mode == "self_host"

    @property
    def silent_reporting_tools(self) -> frozenset[str]:
        """Tools not reported as tool_call/tool_result execution events.

        Their execution already produces visible output (a message or event)
        on the platform, so reporting them would be duplicate noise.
        """
        return frozenset({self.send_message_tool, self.send_event_tool})

    async def ensure_ready(self, client: Any) -> None:
        """Make the Band MCP tool path available to the Letta server.

        External mode registers the configured server once.  Self-host mode
        starts the in-process server (reusing a still-running one after
        ``release``, replacing a dead one) and registers its advertised URL
        under a fresh unique name (see ``LettaMCPConfig.server_name``), or
        repoints the existing registration at a replacement's URL.
        Idempotent once ready.
        """
        if self.ready:
            return

        if self._config.mode == "external":
            await self.register(
                client,
                server_name=self._config.server_name or "band",
                server_url=self._config.server_url,
            )
            return

        # The backend is kept (never stopped) on failure: a half-committed
        # registration may still point at it, and Letta only tolerates a
        # registration whose server stays alive (see release). The retry on
        # the next message reuses it under a fresh name.
        backend = await self.backend.ensure()
        server_url = self._served_url(backend)
        if self.server_id is not None:
            await self._point_registration_at(client, self.server_id, server_url)
            return
        await self.register(
            client,
            server_name=self._config.server_name or f"band-{uuid4().hex[:8]}",
            server_url=server_url,
        )

    async def register(self, client: Any, *, server_name: str, server_url: str) -> None:
        """Register a Band MCP server with Letta and discover its tools.

        Uses lookup-or-create to handle adapter restarts where the MCP server
        name is already registered in Letta.  A row pointing anywhere else goes
        through ``_adopt_or_replace`` — otherwise a replaced backend can wire
        agents to a dead port, or two instances can cross-delete each other's
        row.
        """
        try:
            effective_name = server_name
            server = await self._find(client, effective_name)
            if server is not None:
                existing_url = self._registered_url(server)
                if existing_url and existing_url != server_url:
                    server = await self._adopt_or_replace(
                        client,
                        server,
                        name=effective_name,
                        existing_url=existing_url,
                        server_url=server_url,
                    )
                    if server is None:
                        effective_name = f"band-{uuid4().hex[:8]}"
                else:
                    logger.info(
                        "Found existing MCP server %r (id=%s)",
                        effective_name,
                        server.id,
                    )
                    if self._self_hosted:
                        # The row may carry an earlier process's token, and
                        # Letta's read-back of headers is not relied on.
                        await self._point_registration_at(client, server.id, server_url)
            if server is None:
                server = await self._create(client, effective_name, server_url)

            server_id = server.id

            # Discover available tools from the MCP server, then keep only the
            # names this bridge was built with. Self-host LocalMCPServer already
            # advertises that filtered set; external/Cloud band-mcp may list the
            # full platform surface, so attach must honor exclude_tools here.
            tools = await client.mcp_servers.tools.list(mcp_server_id=server_id)
            allowed = {definition.name for definition in self._tool_definitions}
            # External band-mcp may advertise legacy create_agent_chat_* aliases
            # for the same send/event tools; keep those attachable whenever the
            # modern names remain allowed after exclude_tools.
            if SEND_MESSAGE_TOOL_NAMES[0] in allowed:
                allowed.update(SEND_MESSAGE_TOOL_NAMES)
            if SEND_EVENT_TOOL_NAMES[0] in allowed:
                allowed.update(SEND_EVENT_TOOL_NAMES)
            selected = [
                tool
                for tool in tools
                if getattr(tool, "id", None) and getattr(tool, "name", None) in allowed
            ]
            self.tool_ids = [tool.id for tool in selected]
            tool_names = [tool.name for tool in selected]
            self.resolve_send_tools(tool_names)
            # Ready only once discovery succeeded — a half-registered server
            # must not short-circuit the next ensure_ready into running
            # agents with no tools.
            self.server_id = server_id
            self._last_server_url = server_url
            logger.info("Discovered %d MCP tools: %s", len(self.tool_ids), tool_names)
        except Exception as e:  # noqa: BLE001 -- re-raised, chained only when its text cannot echo the token
            failure = _registration_failure(e)
            logger.error("Failed to register MCP server: %s", failure)
            raise RuntimeError(
                f"MCP server registration failed. Ensure the Band MCP server "
                f"is reachable by Letta at {server_url}: {failure}"
            ) from _safe_cause(e)

    async def release(self, client: Any) -> None:
        """Relinquish the local tool-path cache without deregistering from Letta.

        **External mode** — no-op.  The registration names a long-lived server
        this process does not own (often the shared default ``"band"``).

        **Self-host** (fixed or ephemeral name) — clear ``server_id`` /
        ``tool_ids`` only; never delete the Letta row.  Letta stores MCP tools
        keyed by tool *name* at organization scope, so every adapter registered
        against the same org shares the same tool rows regardless of its
        registration name.  Deregistering cascade-deletes those shared rows and
        strips the tools from sibling agents still running in the org — the
        failure this method used to cause.  Keeping the row is safe: the tools
        stay valid, the next ``ensure_ready`` re-adopts (fixed name) or
        registers a fresh ``band-{suffix}`` against the still-running in-process
        server (ephemeral), and a row orphaned by a changed port is inert (see
        ``LettaMCPConfig.server_name``).  State is cleared before any await so a
        concurrent message can re-register.

        ``client`` is accepted for signature stability with the deregistering
        past; it is unused now that release never calls the server.
        """
        del client  # no server call — see docstring
        if self._config.mode == "external":
            return
        self._forget_registration()

    async def reregister(self, client: Any) -> None:
        """Re-register from scratch to recover tool ids that died in the org.

        On a stale-tool 404 (the registration's org tool rows were deleted out
        from under us — e.g. by an external sweep), re-listing the existing
        server yields nothing; only a fresh registration re-syncs attachable
        tools.  Drops the cache and runs ``ensure_ready``, which registers a new
        server against the still-running backend and rediscovers its tools.
        """
        self._forget_registration()
        await self.ensure_ready(client)

    def _forget_registration(self) -> None:
        self.server_id = None
        self.tool_ids = []

    def resolve_send_tools(self, tool_names: list[str]) -> None:
        """Derive the send/event tool names from the server's discovered tools.

        Keeps the enforcement prompt and silent-reporting set aligned with
        whatever Band MCP surface is registered instead of hardcoding one
        surface's names.
        """
        names = set(tool_names)
        self.send_message_tool = next(
            (name for name in SEND_MESSAGE_TOOL_NAMES if name in names),
            SEND_MESSAGE_TOOL_NAMES[0],
        )
        self.send_event_tool = next(
            (name for name in SEND_EVENT_TOOL_NAMES if name in names),
            SEND_EVENT_TOOL_NAMES[0],
        )
        if self.send_message_tool not in names:
            logger.warning(
                "Registered MCP server exposes no known send-message tool "
                "(looked for %s in %s); replies will depend on auto-relay",
                list(SEND_MESSAGE_TOOL_NAMES),
                tool_names,
            )

    def advertised_url(self, port: int) -> str:
        """The URL Letta uses to reach the self-hosted MCP server."""
        if self._config.advertised_host:
            host = self._config.advertised_host
        elif self._config.bind_host in ("0.0.0.0", "::"):
            # 0.0.0.0 is a listen wildcard, not routable back to this host.
            host = "127.0.0.1"
        else:
            host = self._config.bind_host
        return f"http://{host}:{port}{_MCP_URL_PATHS[self._config.transport]}"

    def _registration_config(self, server_url: str) -> dict[str, Any]:
        """The config Letta stores on a registration, on create and update alike.

        A self-hosted registration carries the Band MCP server's bearer
        headers; external mode starts no backend and sends none.
        """
        config: dict[str, Any] = {
            "mcp_server_type": self._config.transport,
            "server_url": server_url,
        }
        if (backend := self.backend.current) is not None:
            config["custom_headers"] = backend.headers
        return config

    def _served_url(self, backend: BandMCPBackend) -> str:
        return self.advertised_url(backend.local_server.port)

    @staticmethod
    def _registered_url(server: Any) -> str | None:
        """The server URL stored on a Letta MCP registration, if any."""
        config = getattr(server, "config", None)
        if config is not None:
            url = getattr(config, "server_url", None)
            if url:
                return str(url)
            if isinstance(config, dict) and config.get("server_url"):
                return str(config["server_url"])
        url = getattr(server, "server_url", None)
        return str(url) if url else None

    async def _adopt_or_replace(
        self,
        client: Any,
        server: Any,
        *,
        name: str,
        existing_url: str,
        server_url: str,
    ) -> Any | None:
        """Resolve a registration that points somewhere else.

        Returns the row to keep, or ``None`` to register under a fresh
        ephemeral name. A row at this process's own last URL is repointed (a
        crashed backend replaced on a new port); any other row may belong to
        another instance, so it is never touched.
        """
        if existing_url == self._last_server_url:
            await self._point_registration_at(client, server.id, server_url)
            return server
        logger.warning(
            "MCP registration %r points at %s, expected %s",
            name,
            existing_url,
            server_url,
        )
        if self._self_hosted and self._config.server_name is None:
            return None
        raise RuntimeError(
            f"MCP registration {name!r} points at "
            f"{existing_url!r} but this adapter advertises "
            f"{server_url!r}. Remove the stale registration "
            f"from Letta or use an ephemeral self-hosted name "
            f"(omit mcp.server_name)."
        )

    async def _point_registration_at(
        self, client: Any, server_id: str, server_url: str
    ) -> None:
        """Rewrite an existing registration's URL in place.

        Letta resolves an MCP tool's server by name and reads its URL on every
        call, so updating the row reconnects every attached tool with no new
        tool ids or re-attach -- unlike a fresh registration, which retags
        the org's tool rows. A failed update keeps the registration so the next
        ``ensure_ready`` retries the same row; only a 404 (the row is gone)
        forgets it, so a transient error never leaves a second ``band-xxxx``
        row behind.
        """
        try:
            await client.mcp_servers.update(
                server_id, config=self._registration_config(server_url)
            )
        except Exception as error:  # noqa: BLE001 -- re-raised, chained only when its text cannot echo the token
            if _status_code(error) == HTTPStatus.NOT_FOUND:
                self._forget_registration()
            raise RuntimeError(
                f"Repointing MCP server registration {server_id} failed: "
                f"{_registration_failure(error)}"
            ) from _safe_cause(error)
        self._last_server_url = server_url
        logger.info("Repointed MCP server registration %s at %s", server_id, server_url)

    def _backend_settings(self) -> BandMCPBackendSettings:
        # Ephemeral OS-assigned port (rarely reused): the Letta server dials
        # back across a network proxy (docker host-gateway), and re-binding a
        # just-freed scanned port can leave that hop stalled on stale state.
        return BandMCPBackendSettings(
            tool_definitions=self._tool_definitions,
            get_tools=self._get_tools,
            host=self._config.bind_host,
            port_min=0,
            port_max=0,
            call_scope=self._call_scope,
        )

    async def _find(self, client: Any, server_name: str) -> Any | None:
        """The registered MCP server named ``server_name``, or None."""
        servers = await client.mcp_servers.list()
        return next(
            (
                s
                for s in servers
                if getattr(s, "server_name", None) == server_name
                or getattr(s, "name", None) == server_name
            ),
            None,
        )

    async def _create(self, client: Any, server_name: str, server_url: str) -> Any:
        """Create the MCP server registration, riding out a create/retry race.

        Letta's create synchronously syncs tools from the server and can
        exceed the HTTP client's timeout under load; the client then retries
        and conflicts with its own committed first attempt.  A post-conflict
        lookup recovers the committed registration instead of failing the
        turn.
        """
        try:
            server = await client.mcp_servers.create(
                server_name=server_name, config=self._registration_config(server_url)
            )
        except Exception:
            server = await self._find(client, server_name)
            if server is None:
                raise
            logger.info(
                "MCP server %r create conflicted; recovered committed "
                "registration (id=%s)",
                server_name,
                server.id,
            )
            return server
        logger.info(
            "Registered MCP server %r (id=%s) at %s",
            server_name,
            server.id,
            server_url,
        )
        return server
