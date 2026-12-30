"""Configuration for the Letta adapter."""

from __future__ import annotations

import warnings
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import SettingsConfigDict

from band.core.adapterconfig import BaseAdapterConfig, EnvAdapterConfig
from band.core.exceptions import BandConfigError
from band.integrations.mcp.local_server import LOCAL_MCP_HOST

MCPTransport = Literal["sse", "streamable_http"]

# Single source of truth for the Letta Cloud endpoint: both the base_url
# field default and self-hosted detection (org_scoped auto-detection, the
# Cloud+org_scoped=True construction guard) read this constant.
LETTA_CLOUD_BASE_URL = "https://api.letta.com"
_LETTA_CLOUD_HOSTNAME = urlsplit(LETTA_CLOUD_BASE_URL).hostname


def is_letta_cloud_url(base_url: str) -> bool:
    """Whether ``base_url`` points at Letta Cloud rather than a self-hosted server.

    Compares hostnames, not raw strings, so casing and a trailing slash never
    cause a Cloud URL to be misclassified as self-hosted; ``.strip()`` closes
    the same gap for incidental whitespace (e.g. an unquoted .env value).
    ``urlsplit`` only parses a hostname out of a scheme-relative or absolute
    URL, so a scheme-less value (e.g. a ``LETTA_BASE_URL`` config typo like
    ``"api.letta.com"``) gets a synthetic ``//`` prefix first — otherwise its
    hostname reads back ``None``, silently misclassifying Cloud as self-hosted.
    """
    url = base_url.strip()
    if "://" not in url:
        url = f"//{url}"
    try:
        return urlsplit(url).hostname == _LETTA_CLOUD_HOSTNAME
    except ValueError:
        return False


class LettaMCPConfig(BaseAdapterConfig):
    """How the Letta server reaches the Band MCP tools.

    Two modes:

    - ``self_host`` (default): the adapter starts an in-process
      ``LocalMCPServer`` and registers it with Letta.  Tool calls execute
      in-process as the adapter's own agent, resolved per room at call time —
      no separate server, no extra credentials.  ``bind_host`` sets the
      listening interface; a non-loopback bind (``"0.0.0.0"``) exposes the
      agent's tools to the local network, so only opt in on an isolated host —
      it is needed when the Letta server runs in a container and reaches back
      via ``host.docker.internal``, which is what ``advertised_host`` names.
      The registration stores the server's bearer token in its
      ``custom_headers``, readable through the Letta API by anyone in the
      same Letta organization; the token is minted each time the adapter
      starts and stops working when the process exits.
    - ``external``: register a separately-run Band MCP server (e.g. band-mcp)
      at ``server_url``.  Required for Letta Cloud, which cannot reach a
      laptop-local server.  That server runs the tools outside the turn, so
      it cannot refuse the model's tool calls after a decline as self-hosting
      does.

    Attributes:
        mode: ``"self_host"`` or ``"external"`` (see above).
        server_url: external mode: URL of the running Band MCP server (ignored
            when self-hosted — the adapter advertises its own server's URL).
        server_name: Registration name in Letta. ``None`` resolves to
            ``"band"`` in external mode and to a fresh unique
            ``"band-{suffix}"`` per registration when self-hosted: Letta
            soft-deletes registrations, so a deregistered name can never be
            reused (unique-constraint conflict), and fresh names also keep
            concurrent adapter instances on one Letta server from cross-wiring
            their tools. A fixed name in self-host mode skips deregistration on
            shutdown (so the name is not poisoned) but ties the row to one
            server URL; the in-process MCP server binds an OS-assigned port
            each start, so a process restart usually changes the URL and
            ``register()`` fails until the stale row is removed from Letta
            manually. Prefer ``None`` unless the advertised URL is stable
            across restarts.
        bind_host: self_host mode: interface the local server binds.
        advertised_host: self_host mode: hostname Letta uses to reach the
            local server (defaults to ``bind_host``). Set
            ``"host.docker.internal"`` for a dockerized Letta.
        transport: MCP transport Letta uses to reach the server.
    """

    mode: Literal["self_host", "external"] = "self_host"
    server_url: str = "http://localhost:8002/sse"
    server_name: str | None = None
    bind_host: str = LOCAL_MCP_HOST
    advertised_host: str | None = None
    transport: MCPTransport = "sse"

    @property
    def is_external(self) -> bool:
        """Whether a separate server, not this process, runs the Band tools."""
        return self.mode == "external"


class LettaAdapterConfig(EnvAdapterConfig):
    """Configuration for the Letta adapter.

    Works with both Letta Cloud and self-hosted Letta.  For Letta Cloud
    (the default), provide a ``provider_key`` and optionally set ``project``
    to scope to a specific project.  For self-hosted, set ``base_url``
    to your server (e.g. ``"http://localhost:8283"``) — no ``provider_key``
    is required.

    Most fields can also be set via a ``LETTA_``-prefixed environment
    variable (e.g. ``LETTA_BASE_URL``, ``LETTA_MODEL``, ``LETTA_EMBEDDING``);
    ``provider_key`` additionally accepts ``LETTA_API_KEY``, matching Letta
    Cloud's own naming. An explicit value always wins over the environment.

    Attributes:
        agent_id: Existing Letta agent to resume; in shared mode, a bootstrap
            hint for the lone agent.
        model: Letta model handle for created agents.
        provider_key: Letta API key. Required for Letta Cloud; omit for
            self-hosted.
        base_url: Letta server URL.
        custom_section: Extra instructions appended to the system prompt.
        include_base_instructions: Include the Band base instructions in the
            system prompt.
        persona: Full override of the created agent's persona block.
        turn_timeout_s: Seconds a Letta round-trip may take before the turn
            fails with a ``timeout``.
        memory_blocks: Extra memory blocks for created agents.
        summary_max_length: Max characters of the per-turn summary.
        project: Letta Cloud project scoping (ignored for self-hosted).
        org_scoped: Self-hosted only: provision a dedicated Letta organization
            and user per adapter instance so MCP tool storage never collides
            between instances sharing one server (Letta dedupes MCP-discovered
            Tool rows by ``(name, organization_id)``; with no scoping, a second
            instance silently re-points the first instance's tool to its own
            MCP server). ``None`` auto-enables for a self-hosted ``base_url``
            and stays off for Letta Cloud; ``False`` opts a self-hosted
            deployment out. ``True`` against Letta Cloud raises
            ``BandConfigError``: Cloud does not expose the admin API this needs.
        embedding: Embedding model passed on agent create. Letta's Docker
            server requires one; Cloud picks its own default when ``None``.
        model_settings: Letta ``model_settings`` passed on agent create, e.g.
            ``{"provider_type": "openai", "reasoning": {"reasoning_effort":
            "low"}}``. Letta fills omitted fields with its own settings
            defaults rather than the model's (for OpenAI: temperature 0.7,
            parallel and strict tool calls), so state every value to keep.
            ``None`` keeps Letta's per-model defaults, which run OpenAI
            GPT-5.1+ models at reasoning effort ``"none"``.
        mcp: How the Letta server reaches the Band MCP tools.
        mcp_server_url: Deprecated; use ``mcp=LettaMCPConfig(...)``.
        mcp_server_name: Deprecated; use ``mcp=LettaMCPConfig(...)``.
        auto_relay: Relay the agent's plain assistant text into the room when
            it did not call the MCP send tool. Keeps the agent responsive when
            the model skips tools, but can mask a dead MCP tool path — disable
            to drop the text instead, so a turn that neither replied nor did
            real work is reported as a missing reply.
        delete_agents_on_cleanup: Delete the room's Letta agent on cleanup.
            Off by default: persisted agents are what makes resume-by-id work
            across restarts. Per_room mode only — the shared agent outlives
            any single room.
        consolidate_memory_on_cleanup: Ask Letta to consolidate room context
            into memory on cleanup. Another live Letta/LLM call during
            teardown, so CI can disable it without changing turn behavior.
        teardown_timeout_s: Upper bound for best-effort Letta teardown calls,
            which can stall when the server closes MCP sessions.
        mode: ``per_room`` creates one Letta agent per room; ``shared`` uses
            one agent with per-room Conversations for isolation.
    """

    # populate_by_name: an aliased field stays constructible by its field name
    # and keeps its prefix-derived environment variable.
    model_config = SettingsConfigDict(env_prefix="LETTA_", populate_by_name=True)

    agent_id: str | None = None
    model: str | None = None
    # A validation_alias names an environment variable verbatim (env_prefix is
    # not applied), so it must be the full LETTA_* name — an unprefixed alias
    # would read a bare env var and could swallow an unrelated secret.
    provider_key: str | None = Field(
        default=None, validation_alias=AliasChoices("LETTA_API_KEY"), repr=False
    )
    base_url: str = LETTA_CLOUD_BASE_URL
    custom_section: str = ""
    include_base_instructions: bool = True
    persona: str | None = None
    turn_timeout_s: float = 300.0
    memory_blocks: tuple[dict[str, str], ...] = ()
    summary_max_length: int = 150
    project: str | None = None
    org_scoped: bool | None = None
    embedding: str | None = None
    model_settings: dict[str, Any] | None = None
    mcp: LettaMCPConfig = Field(default_factory=LettaMCPConfig)
    mcp_server_url: str | None = None
    mcp_server_name: str | None = None
    auto_relay: bool = True
    delete_agents_on_cleanup: bool = False
    consolidate_memory_on_cleanup: bool = True
    teardown_timeout_s: float = 10.0
    mode: Literal["per_room", "shared"] = "per_room"

    def __init__(self, **data: Any) -> None:
        # Deprecated kwarg-only alias for provider_key, handled before field
        # validation so it is never a model field: a field is exposed to the
        # environment, and a bare "api_key" is too generic a name to read
        # from the environment safely.
        api_key = data.pop("api_key", None)
        if api_key is not None:
            warnings.warn(
                "api_key is deprecated on LettaAdapterConfig, use provider_key instead",
                DeprecationWarning,
                stacklevel=2,
            )
            if data.get("provider_key") is not None:
                raise BandConfigError("Cannot pass both provider_key and api_key")
            data["provider_key"] = api_key
        super().__init__(**data)

    @model_validator(mode="before")
    @classmethod
    def _fold_deprecated_mcp_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        server_url = data.get("mcp_server_url")
        server_name = data.get("mcp_server_name")
        if server_url is None and server_name is None:
            return data
        warnings.warn(
            "mcp_server_url and mcp_server_name are deprecated on "
            "LettaAdapterConfig, use mcp=LettaMCPConfig(...) instead",
            DeprecationWarning,
            stacklevel=2,
        )
        mcp = LettaMCPConfig.model_validate(data.get("mcp", {}))
        folded = LettaMCPConfig(
            mode="external",
            server_url=mcp.server_url if server_url is None else server_url,
            server_name=mcp.server_name if server_name is None else server_name,
            transport=mcp.transport,
        )
        return {**data, "mcp": folded, "mcp_server_url": None, "mcp_server_name": None}

    @model_validator(mode="after")
    def _reject_org_scoped_cloud(self) -> LettaAdapterConfig:
        if self.org_scoped and is_letta_cloud_url(self.base_url):
            raise BandConfigError(
                "org_scoped=True is not supported against Letta Cloud "
                f"(base_url={self.base_url!r}) — it provisions organizations "
                "and users via a self-hosted-only admin API that Letta Cloud "
                "does not expose. Leave org_scoped unset (Cloud stays "
                "unscoped) or set base_url to a self-hosted server."
            )
        return self
