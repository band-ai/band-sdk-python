"""Slack bridge adapter — wrapping shape.

Wraps an inner framework adapter (the agent's brain) and adds Slack
ingress/egress. One process, one Band identity, two transports:

- **Band WS path** (normal): platform delivers ``on_message`` →
  ``SlackAdapter.on_message`` delegates to ``inner.on_message``. If the
  room is bound to a Slack thread, the tools are wrapped so the brain's
  outgoing ``send_message`` is also posted to Slack.
- **Slack webhook path**: ``SlackAdapter`` synthesises a
  ``PlatformMessage`` from the Slack event and runs it as a judged turn
  (``inner.run_judged_turn``) with REST-backed tools that tee replies
  back to the originating Slack thread.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self

from pydantic import Field, model_validator
from typing_extensions import Unpack

from band.client.rest import (
    DEFAULT_REQUEST_OPTIONS,
    AsyncRestClient,
    ChatEventRequest,
    ChatRoomRequest,
)
from band.converters.slack import SlackHistoryConverter
from band.core.adapterconfig import BaseAdapterConfig
from band.core.protocols import AgentToolsProtocol, TurnResultAlreadyReported
from band.core.simple_adapter import SimpleAdapter
from band.core.types import (
    AdapterFeatures,
    AgentInput,
    Capability,
    Emit,
    FeatureKwargs,
    PlatformMessage,
)
from band.integrations.slack.block_kit import (
    DEFAULT_WRITE_TOOL_NAMES,
    PlanState,
    PlanTask,
    TaskState,
    humanize_tool_name,
    plan_fallback_text,
    render_plan_blocks,
)
from band.integrations.slack.server import build_router
from band.integrations.slack.types import SlackApp, SlackRoomBinding
from band.platform.posting import post_event
from band.runtime.activity.toolactivity import tool_activity
from band.runtime.startup import (
    accept_adapter,
    arm_adapter,
    dispose_adapter,
    dispose_framework,
)
from band.runtime.tools import AgentTools, ToolCallOutcome, TurnEffect
from band.runtime.tools.agent import usable_identity
from band.runtime.tools.schema import is_failed_tool_output

if TYPE_CHECKING:
    from slack_sdk.web.async_client import AsyncWebClient
    from starlette.routing import Router

    from band.integrations.slack.socket import SlackSocketListener


SlackTransport = Literal["http", "socket"]

logger = logging.getLogger(__name__)

# Factory signature: takes a SlackApp config and returns the AsyncWebClient
# to use for outbound Slack API calls. Exposed for test injection.
WebClientFactory = Callable[[SlackApp], "AsyncWebClient"]

# Status string shown via ``assistant.threads.setStatus`` while the
# brain is working. Empty string clears the status.
STATUS_THINKING = "is thinking…"

# Name of the Slack-only outbound tool exposed to the brain when the
# room is bound to a Slack thread.
SLACK_SEND_MESSAGE_TOOL_NAME = "slack_send_message"

_SLACK_SEND_MESSAGE_DESCRIPTION = (
    "Send a plain-text reply to the Slack user who triggered this "
    "conversation. The message is posted into the originating Slack thread. "
    "Use this for the final answer and any user-facing updates. Does not "
    "post to the Band room.\n\n"
    "Use band_send_message (which requires @mentions) to talk to other "
    "Band peers in the room."
)

_SLACK_SEND_MESSAGE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "content": {
            "type": "string",
            "description": "The plain-text message to send to the Slack user.",
        },
    },
    "required": ["content"],
}

SLACK_CONTEXT_NOTE = (
    "[Slack] This conversation originated from Slack. The triggering user is "
    "not a Band peer and cannot be @-mentioned. To reply to them, call "
    f"{SLACK_SEND_MESSAGE_TOOL_NAME}(content=...). "
    "Use band_send_message(content, mentions=[...]) only to coordinate "
    "with other Band peers in this room."
)


def _merge_context_note(existing: str | None, note: str) -> str:
    """Combine an existing participants_msg (if any) with the Slack note.

    Returns ``note`` if there is no existing message; otherwise prepends
    ``note`` followed by a blank line so the upstream message stays
    readable to the brain.
    """
    if not existing:
        return note
    return f"{note}\n\n{existing}"


class SlackTeeingTools(AgentTools):
    """``AgentTools`` subclass that adds a Slack-only ``slack_send_message`` tool.

    The brain sees two outbound options:

    - ``band_send_message`` (inherited, unchanged) — real Band message
      to peers in the current room. Still requires ≥1 mention.
    - ``slack_send_message`` (new) — posts directly to the bound Slack thread
      via ``chat.postMessage``. Bypasses Band entirely.

    The brain decides which to use based on intent. The system-prompt
    note (passed via ``participants_msg``) tells it when to pick each.
    """

    def __init__(
        self,
        *,
        wrap: AgentTools,
        slack: AsyncWebClient,
        binding: SlackRoomBinding,
        write_tool_names: frozenset[str] | set[str] | None = None,
        show_tool_progress: bool = True,
        resolve_sender_from_rest: bool = False,
    ) -> None:
        super().__init__(
            room_id=wrap.room_id,
            rest=wrap.rest,
            participants=list(wrap.participants),
            hub_room_id=wrap._hub_room_id,
            agent_id=wrap.agent_id,
        )
        # Carry ExecutionContext over so any tool methods that lean on
        # it (e.g. lookup_peers) keep working, and share the turn so the
        # adapter judging ``wrap`` sees what the brain did through this tee.
        self._ctx = wrap._ctx
        # Who may act, and as whom: a wrapped worker's own revocation counts.
        self._scope = wrap._scope
        self._resource = wrap._resource
        self._origin = wrap._origin
        self._activity_observer = wrap._activity_observer
        self.turn = wrap.turn
        self._slack = slack
        self._binding = binding
        self._write_tool_names: frozenset[str] = (
            frozenset(write_tool_names)
            if write_tool_names is not None
            else DEFAULT_WRITE_TOOL_NAMES
        )
        self._show_tool_progress = show_tool_progress
        self._resolve_sender_from_rest = resolve_sender_from_rest
        self._plan = PlanState()

    async def _get_sender_id(self) -> str | None:
        if not self._resolve_sender_from_rest:
            return await super()._get_sender_id()
        self._check_post_scope()
        response = await self.rest.agent_api_identity.get_agent_me(
            request_options=DEFAULT_REQUEST_OPTIONS,
        )
        self._check_post_scope()
        return usable_identity(response.data.id if response.data else None)

    async def _show_result(
        self, task: PlanTask, state: TaskState, error_message: str | None = None
    ) -> None:
        """Mark ``task`` finished in the thread, unless its owner was retired
        while the tool ran; the plan then stays as last posted."""
        if not self._may_act:
            return
        task.state = state
        task.error_message = error_message
        await self._upsert_plan_message()

    async def _upsert_plan_message(self) -> None:
        blocks = render_plan_blocks(self._plan)
        fallback = plan_fallback_text(self._plan)
        try:
            if self._plan.message_ts is None:
                response = await self._slack.chat_postMessage(
                    channel=self._binding.channel,
                    thread_ts=self._binding.thread_ts,
                    blocks=blocks,
                    text=fallback,
                )
                # slack-sdk's SlackResponse is dict-like; AsyncMock returns dict.
                ts: str | None = None
                try:
                    ts = response["ts"]  # type: ignore[index]
                except (KeyError, TypeError):
                    ts = getattr(response, "ts", None)
                if ts:
                    self._plan.message_ts = ts
            else:
                await self._slack.chat_update(
                    channel=self._binding.channel,
                    ts=self._plan.message_ts,
                    blocks=blocks,
                    text=fallback,
                )
        except Exception:
            logger.exception(
                "Failed to upsert Slack plan message (channel=%s thread_ts=%s)",
                self._binding.channel,
                self._binding.thread_ts,
            )

    async def slack_send_message(self, content: str) -> dict[str, Any]:
        """Post a plain-text reply to the bound Slack thread.

        Returns ``{"ok": True}`` on success, ``{"ok": False, "error": ...}``
        on failure — the LLM can inspect the result and react if posting
        failed (e.g. the channel was deleted, the bot was kicked).
        """
        try:
            async with tool_activity(self, SLACK_SEND_MESSAGE_TOOL_NAME):
                self._check_post_scope()
                await self._slack.chat_postMessage(
                    channel=self._binding.channel,
                    text=content,
                    thread_ts=self._binding.thread_ts,
                )
        except Exception as exc:
            logger.exception(
                "slack_send_message failed (channel=%s thread_ts=%s)",
                self._binding.channel,
                self._binding.thread_ts,
            )
            return {"ok": False, "error": str(exc)}
        self.turn.record(TurnEffect.REPLY)
        return {"ok": True}

    # ── Schema injection ────────────────────────────────────────────

    def get_tool_schemas(
        self,
        format: str,
        *,
        capabilities: frozenset[Capability] | None = None,
    ) -> list[dict[str, Any]] | list[Any]:
        """Return the base schemas plus our ``slack_send_message`` entry."""
        base = super().get_tool_schemas(format, capabilities=capabilities)
        if format == "openai":
            slack_schema: dict[str, Any] = {
                "type": "function",
                "function": {
                    "name": SLACK_SEND_MESSAGE_TOOL_NAME,
                    "description": _SLACK_SEND_MESSAGE_DESCRIPTION,
                    "parameters": _SLACK_SEND_MESSAGE_INPUT_SCHEMA,
                },
            }
        else:  # anthropic
            slack_schema = {
                "name": SLACK_SEND_MESSAGE_TOOL_NAME,
                "description": _SLACK_SEND_MESSAGE_DESCRIPTION,
                "input_schema": _SLACK_SEND_MESSAGE_INPUT_SCHEMA,
            }
        return [*base, slack_schema]

    # ── Dispatch ────────────────────────────────────────────────────

    async def execute_tool_call_structured(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> ToolCallOutcome:
        """Route ``slack_send_message`` to our handler; render plan blocks
        in Slack as a side effect of every other tool call.

        Plan rendering is observed directly here (not by intercepting
        ``send_event``) so it's independent of the brain's
        ``Emit.TOOL_CALLS`` setting. The two emit/visibility knobs are
        fully orthogonal:

        - Brain's ``Emit.TOOL_CALLS`` → controls Band-side recording
          of ``tool_call``/``tool_result`` events.
        - ``SlackAdapter.show_tool_progress`` → controls Slack-side
          plan-block rendering. Lives on this object as
          ``_show_tool_progress``.

        Adapters that need the ``ok`` flag call this method directly.
        ``execute_tool_call`` unwraps ``value``.
        """
        # Our own Slack-only tool — not a "progress task" because it IS
        # the user-facing reply, not work-in-progress.
        if tool_name == SLACK_SEND_MESSAGE_TOOL_NAME:
            content = arguments.get("content")
            if not isinstance(content, str) or not content:
                message = (
                    f"Error: {SLACK_SEND_MESSAGE_TOOL_NAME} requires a "
                    "non-empty 'content' string."
                )
                return ToolCallOutcome(value=message, ok=False, error_message=message)
            posted = await self.slack_send_message(content)
            # outcome.ok matches the delivery dict. The Anthropic decline
            # guard reads ok, so a failed post must stay False or a sibling
            # band_no_reply ends the turn before the model sees this dict.
            failed = is_failed_tool_output(posted)
            error = posted.get("error")
            return ToolCallOutcome(
                value=posted,
                ok=not failed,
                error_message=error if failed and isinstance(error, str) else None,
            )

        self._check_post_scope()
        # Mark in_progress before executing, mark completed/error after.
        task: PlanTask | None = None
        if self._show_tool_progress:
            task = PlanTask(
                id=str(uuid.uuid4()),
                label=humanize_tool_name(tool_name),
                state=TaskState.IN_PROGRESS,
                is_write=tool_name in self._write_tool_names,
            )
            self._plan.tasks.append(task)
            self._plan.tasks_by_id[task.id] = task
            await self._upsert_plan_message()
            # A stop can land while Slack answers the post.
            self._check_post_scope()

        # Success/failure comes from the ``ok`` flag rather than sniffing the
        # returned string — the base tools have no single ``Error:`` prefix
        # (failures surface as "Invalid arguments for …", "Error executing …",
        # "Unknown tool: …"), so prefix matching would silently mark failed
        # calls ✅.
        try:
            outcome = await super().execute_tool_call_structured(tool_name, arguments)
        except Exception as exc:
            if task is not None:
                await self._show_result(task, TaskState.ERROR, str(exc))
            raise

        if task is not None:
            state = TaskState.COMPLETED if outcome.ok else TaskState.ERROR
            await self._show_result(task, state, outcome.error_message)
        return outcome


class SlackAdapterConfig(BaseAdapterConfig):
    """Settings for the Slack bridge.

    Attributes:
        apps: The Slack apps served by the bridge; at least one, with unique
            slugs.
        transport: ``"http"`` (default) serves events via a mountable
            Starlette router; the developer points their Slack app's Event
            Subscriptions URL at the bridge. ``"socket"`` opens a Socket Mode
            websocket to Slack per app — no public URL or signing secret is
            needed; each ``SlackApp`` must supply ``app_token`` (``xapp-...``).
        write_tool_names: Tool names rendered as writes in Slack tool
            progress.
        show_tool_progress: Render the brain's tool calls as a live plan in
            the Slack thread.
        mirror_slack_context: Mirror each inbound Slack user turn into the
            bound Band room as a context-only ``thought`` event, so the Band
            UI audit timeline reflects the Slack-side conversation. These
            events are tagged ``slack_mirror`` and never loop back into the
            brain's history or trigger peer replies. ``False`` leaves bridged
            rooms holding only the bootstrap context event.
    """

    apps: tuple[SlackApp, ...] = Field(min_length=1)
    transport: SlackTransport = "http"
    write_tool_names: frozenset[str] = DEFAULT_WRITE_TOOL_NAMES
    show_tool_progress: bool = True
    mirror_slack_context: bool = True

    @model_validator(mode="after")
    def _app_slugs_are_unique(self) -> Self:
        slugs = [app.slug for app in self.apps]
        duplicates = sorted({slug for slug in slugs if slugs.count(slug) > 1})
        if duplicates:
            raise ValueError(f"Duplicate SlackApp slug: {', '.join(duplicates)}")
        return self

    @model_validator(mode="after")
    def _apps_carry_transport_tokens(self) -> Self:
        token = "signing_secret" if self.transport == "http" else "app_token"
        missing = [
            app.slug
            for app in self.apps
            if not getattr(app, token) or not app.bot_token
        ]
        if missing:
            raise ValueError(
                f"transport={self.transport!r} requires {token} and bot_token "
                f"on every SlackApp; missing for: {', '.join(missing)}"
            )
        return self


class SlackAdapter(SimpleAdapter[Any]):
    """Wraps an inner framework adapter and adds Slack I/O.

    Example:
        from band import Agent
        from band.adapters import AnthropicAdapter, AnthropicAdapterConfig
        from band.integrations.slack import (
            SlackAdapter,
            SlackAdapterConfig,
            SlackApp,
        )

        brain = AnthropicAdapter(AnthropicAdapterConfig(model="claude-sonnet-5-5"))
        slack = SlackAdapter(
            SlackAdapterConfig(
                apps=(
                    SlackApp(
                        slug="dev",
                        signing_secret="...",
                        bot_token="xoxb-...",
                    ),
                ),
            ),
            inner=brain,
        )
        agent = Agent.create(adapter=slack, agent_id="...", api_key="...")
        # mount slack.router into your ASGI app on the side, e.g.:
        #   starlette_app.mount("/slack", slack.router)
        await agent.run()
    """

    SUPPORTED_EMIT: ClassVar[frozenset[Emit]] = frozenset()
    SUPPORTED_CAPABILITIES: ClassVar[frozenset[Capability]] = frozenset()

    def __init__(
        self,
        config: SlackAdapterConfig,
        *,
        inner: SimpleAdapter[Any],
        web_client_factory: WebClientFactory | None = None,
        rest_client: AsyncRestClient | None = None,
        **features: Unpack[FeatureKwargs],
    ) -> None:
        """Initialize the Slack adapter.

        Args:
            config: Slack apps, transport, and presentation settings — see
                :class:`SlackAdapterConfig`.
            inner: The framework adapter that does the actual reasoning
                (e.g. ``AnthropicAdapter``, ``LangGraphAdapter``).
            web_client_factory: Optional factory for injecting mock
                ``AsyncWebClient`` instances in tests.
            rest_client: Optional ``AsyncRestClient`` injection seam.
            **features: Optional override for adapter features (emit,
                capabilities, ...). Omitted entirely (the default), the
                bridge adopts the inner adapter's features verbatim so the
                brain's capabilities flow through unchanged; passing any
                feature kwarg here replaces that wholesale.

        Raises:
            ImportError: If ``slack-sdk`` is not installed.
        """
        try:
            import slack_sdk  # noqa: F401, PLC0415
        except ImportError as exc:
            raise ImportError(
                "slack-sdk is required for SlackAdapter. "
                "Install with: uv add band-sdk[slack]"
            ) from exc

        # Mirror the inner adapter's declared support *before* super().__init__
        # runs its construction-time validation, so a feature kwarg the brain
        # supports (but this wrapper's own empty ClassVars would reject) is
        # validated against the brain's real capabilities instead.
        self.SUPPORTED_EMIT = inner.SUPPORTED_EMIT  # type: ignore[read-only]
        self.SUPPORTED_CAPABILITIES = inner.SUPPORTED_CAPABILITIES  # type: ignore[read-only]
        # Set before super().__init__() so _resolve_features (below) can read it.
        self._inner = inner

        # Use the inner adapter's history converter so the brain sees its
        # native history type.
        super().__init__(
            history_converter=inner.history_converter or SlackHistoryConverter(),
            **features,
        )
        self.config = config
        self._router: Router | None = None
        self._socket_listeners: list[SlackSocketListener] = []
        self._listener_close_lock = asyncio.Lock()
        self._web_client_factory: WebClientFactory = (
            web_client_factory or self._default_web_client_factory
        )
        self._web_clients: dict[str, AsyncWebClient] = {}
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._accepting_events = True

        # Band-side state.
        self._rest: AsyncRestClient | None = rest_client
        self._rest_injected = rest_client is not None
        self._apps_by_slug: dict[str, SlackApp] = {a.slug: a for a in config.apps}
        self._thread_to_room: dict[str, str] = {}
        self._room_to_binding: dict[str, SlackRoomBinding] = {}
        # Per-thread locks serialise room creation so two concurrent Slack
        # events for the same thread can't both miss the map and create
        # duplicate rooms. Keyed by the same ``_thread_key`` as
        # ``_thread_to_room``.
        self._room_locks: dict[str, asyncio.Lock] = {}
        # Resolved Slack ``bot_id`` per app (from ``auth.test``), used to
        # distinguish this bridge's own prior replies from other bots /
        # webhooks when backfilling thread history. Resolved lazily.
        self._bot_ids: dict[str, str | None] = {}

        # Best-effort label caches for the context mirror. Slack user/
        # channel identities are stable, so resolve each once and reuse.
        # value: (display_name, handle)
        self._user_label_cache: dict[str, tuple[str, str]] = {}
        # value: channel display label (e.g. "#general" or "DM")
        self._channel_label_cache: dict[str, str] = {}

    def _resolve_features(
        self,
        *,
        emit: Emit | Iterable[Emit] | None = None,
        capabilities: Capability | Iterable[Capability] | None = None,
        include_tools: Iterable[str] | None = None,
        exclude_tools: Iterable[str] | None = None,
        include_categories: Iterable[str] | None = None,
    ) -> AdapterFeatures:
        """Adopt the inner adapter's resolved features, merging any overrides.

        No override kwarg given: reuse ``inner.features`` directly rather
        than re-deriving from the mirrored ``SUPPORTED_EMIT``/
        ``SUPPORTED_CAPABILITIES`` — the inner adapter may have narrowed
        itself further than what it merely supports (e.g. constructed with
        ``emit=()``), and that narrowing must carry through unchanged.

        A partial override merges over ``inner.features`` field by field,
        for the same reason: adding ``capabilities=`` must not resurrect
        emissions the inner was constructed to silence, or drop its tool
        filters. Only the fields actually supplied change.

        The merged result is written onto ``inner.features`` too: a turn
        dispatches straight to ``self._inner.on_message(...)``, whose body
        reads its own ``self.features`` (the inner instance's), not this
        wrapper's — so the override has to live there to actually take
        effect, not just be reflected on the wrapper's own ``self.features``.
        """
        if (
            emit is None
            and capabilities is None
            and include_tools is None
            and exclude_tools is None
            and include_categories is None
        ):
            return self._inner.features
        inner_features = self._inner.features
        resolved = super()._resolve_features(
            emit=inner_features.emit if emit is None else emit,
            capabilities=(
                inner_features.capabilities if capabilities is None else capabilities
            ),
            include_tools=(
                inner_features.include_tools if include_tools is None else include_tools
            ),
            exclude_tools=(
                inner_features.exclude_tools if exclude_tools is None else exclude_tools
            ),
            include_categories=(
                inner_features.include_categories
                if include_categories is None
                else include_categories
            ),
        )
        self._inner.features = resolved
        return resolved

    def apply_effective_features(self, features: AdapterFeatures) -> None:
        """Mirror post-negotiation features onto the wrapped inner adapter too.

        ``_resolve_features`` mirrors into ``self._inner.features`` only once,
        at construction, so this keeps it in sync afterward. Delegates to the
        inner's own hook (not a direct assignment) so an inner adapter that
        overrides it for its own caching still runs.
        """
        super().apply_effective_features(features)
        self._inner.apply_effective_features(features)

    @property
    def inner(self) -> SimpleAdapter[Any]:
        """The wrapped framework adapter (the brain)."""
        return self._inner

    @property
    def _owns_cleanup(self) -> bool:
        return super()._owns_cleanup or self._inner._owns_cleanup

    def _accept_cleanup(self, owner: object, *, exclusive: bool) -> None:
        accept_adapter(self._inner, owner, exclusive=exclusive)

    async def _finalize_cleanup(self) -> None:
        # HTTP ingress may be mounted before framework startup is attempted.
        self._accepting_events = False
        await self._settle_handlers()
        await dispose_adapter(self._inner)

    @property
    def judges_turns(self) -> bool:
        """The brain answers each turn, so whether it is judged is the brain's."""
        return self._inner.judges_turns

    @property
    def transport(self) -> SlackTransport:
        """Which inbound transport this adapter was configured with."""
        return self.config.transport

    @property
    def router(self) -> Router:
        """Starlette router serving the configured Slack apps.

        Only meaningful for ``transport="http"``. In Socket Mode the
        bridge has no HTTP surface to mount, so accessing ``router`` is
        almost certainly a misconfiguration.
        """
        if self.config.transport != "http":
            raise RuntimeError(
                "SlackAdapter.router is only available for transport='http'; "
                f"this adapter is using transport={self.config.transport!r}."
            )
        if self._router is None:
            self._router = build_router(
                self.config.apps, dispatcher=self._dispatch_event
            )
        return self._router

    @property
    def rest(self) -> AsyncRestClient:
        """The adapter's REST client; raises before the agent starts."""
        return self.require_rest_client(self._rest)

    @property
    def _rest_agent_id(self) -> str | None:
        """The agent ``rest`` acts as; ``None`` when it was injected, since its
        credential can belong to another agent."""
        return None if self._rest_injected else self.require_platform().agent_id

    async def wait_idle(self) -> None:
        """Wait for all background event handlers to complete."""
        while self._background_tasks:
            tasks = list(self._background_tasks)
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _settle_handlers(self) -> None:
        for task in self._background_tasks:
            task.cancel()
        await self.wait_idle()

    async def on_started(self, agent_name: str, agent_description: str) -> None:
        """Build the REST client and start the inner adapter."""
        # SUPPORTED_EMIT/SUPPORTED_CAPABILITIES were already mirrored from
        # inner in __init__ (before construction-time validation ran); we
        # adopt inner.features wholesale and delegate all reasoning to it, so
        # the inner -- not this wrapper -- is what actually acts on emit/
        # capability values.
        await super().on_started(agent_name, agent_description)

        if self._rest is None:
            self._rest = self.build_rest_client()

        # Propagate the platform connection to the inner adapter. ``Agent.start``
        # injects it on us before calling ``on_started``; the inner adapter
        # needs it too (e.g. to dedup its own messages by agent id).
        if self.platform is not None:
            # setattr rather than assignment: FrameworkAdapter is a Protocol, so
            # a duck-typed adapter may not declare the attribute.
            setattr(self._inner, "platform", self.platform)  # noqa: B010

        self._accepting_events = True
        arm_adapter(self._inner)
        await self._inner.on_started(agent_name, agent_description)

        if self.config.transport == "socket":
            # Lazy import so HTTP-only installs don't pay the aiohttp /
            # Socket Mode import cost.
            from band.integrations.slack.socket import (  # noqa: PLC0415
                start_socket_listeners,
            )

            await start_socket_listeners(
                apps=self.config.apps,
                listeners=self._socket_listeners,
                web_client_factory=self._get_client,
                dispatcher=self._dispatch_event,
            )

        logger.info(
            "Slack adapter started: %s (apps=%d, transport=%s)",
            agent_name,
            len(self.config.apps),
            self.config.transport,
        )

    async def close(self) -> None:
        """Tear down transport-owned resources.

        For Socket Mode this closes SDK clients and waits for their work to settle.
        For HTTP it's a no-op — the developer's ASGI server owns the
        HTTP lifecycle. Safe to call multiple times.
        """
        for error in await self._close_listeners():
            logger.error("Failed to stop Slack Socket Mode listener", exc_info=error)

    async def _close_listeners(self) -> list[Exception]:
        errors: list[Exception] = []
        async with self._listener_close_lock:
            for listener in list(self._socket_listeners):
                try:
                    await listener.stop()
                except Exception as exc:  # noqa: BLE001 -- retain failures and close other listeners
                    exc.add_note(f"Slack listener app: {listener.app.slug}")
                    errors.append(exc)
                else:
                    self._socket_listeners.remove(listener)
        return errors

    async def cleanup_all(self) -> None:
        """Close ingress and join accepted handlers before inner framework teardown."""
        self._accepting_events = False
        errors = await self._close_listeners()
        await self._settle_handlers()
        if self._inner._disposal.builtin_started:
            try:
                await dispose_framework(self._inner)
            except Exception as exc:  # noqa: BLE001 -- preserve listener and inner failures
                errors.append(exc)
        if errors:
            raise ExceptionGroup("Slack cleanup failed; retry host shutdown", errors)

    async def on_event(self, inp: AgentInput) -> None:
        """Rehydrate Slack binding on bootstrap, then delegate as normal.

        The wrapped inner adapter (Anthropic, LangGraph, ...) owns its own
        history converter for the brain. To recover the Slack ↔ Band
        thread mapping after a restart we run :class:`SlackHistoryConverter`
        over the same raw history first, fold any recovered binding into
        ``_thread_to_room`` + ``_room_to_binding``, then hand off to
        ``SimpleAdapter.on_event`` so the inner converter still runs and
        ``on_message`` sees the brain's native history type.
        """
        if inp.is_session_bootstrap:
            self._rehydrate_room(inp.room_id, inp.history.raw)
        await super().on_event(inp)

    def _rehydrate_room(self, room_id: str, raw_history: list[dict[str, Any]]) -> None:
        """Restore ``_thread_to_room`` and ``_room_to_binding`` for one room.

        No-op when the history has no Slack bootstrap event (e.g. the
        room was created outside this bridge), and when the recovered
        binding points at an app slug we no longer have configured we
        still record the binding so other diagnostics surface the
        mismatch — :py:meth:`on_message` already gates outbound calls
        on ``_apps_by_slug``.
        """
        state = SlackHistoryConverter().convert(raw_history)
        if state.binding is None:
            return
        if room_id in self._room_to_binding:
            return
        binding = state.binding
        thread_key = self._thread_key(
            binding.app_slug, binding.channel, binding.thread_ts
        )
        # Don't trample an active mapping for the same thread — the
        # live in-memory binding is authoritative.
        self._thread_to_room.setdefault(thread_key, room_id)
        self._room_to_binding[room_id] = binding
        logger.info(
            "Rehydrated Slack binding: room=%s app=%s thread=%s",
            room_id,
            binding.app_slug,
            thread_key,
        )

    def is_control_message(self, msg: PlatformMessage) -> bool:
        return self._inner.is_control_message(msg)

    async def try_handle_control(
        self, msg: PlatformMessage, tools: AgentToolsProtocol
    ) -> bool:
        return await self._inner.try_handle_control(msg, tools)

    async def on_message(
        self,
        msg: PlatformMessage,
        tools: AgentToolsProtocol,
        history: Any,
        participants_msg: str | None,
        contacts_msg: str | None,
        *,
        is_session_bootstrap: bool,
        room_id: str,
    ) -> None:
        """Delegate to the inner brain, teeing replies to Slack if bound."""
        binding = self._room_to_binding.get(room_id)
        slack_client: AsyncWebClient | None = None
        if binding is not None and isinstance(tools, AgentTools):
            app = self._apps_by_slug.get(binding.app_slug)
            if app is not None:
                slack_client = self._get_client(app)
                tools = SlackTeeingTools(
                    wrap=tools,
                    slack=slack_client,
                    binding=binding,
                    write_tool_names=self.config.write_tool_names,
                    show_tool_progress=self.config.show_tool_progress,
                )
            else:
                logger.warning(
                    "Room %s bound to unknown app %s; not teeing",
                    room_id,
                    binding.app_slug,
                )

        if await self.try_handle_control(msg, tools):
            return

        # Status indicator only meaningful in Slack-bound rooms.
        # Prepend the Slack-context note to participants_msg so the brain
        # knows which outbound tool to use for the user-facing reply.
        if slack_client is not None and binding is not None:
            await self._set_status(
                slack_client, binding.channel, binding.thread_ts, STATUS_THINKING
            )
            participants_msg = _merge_context_note(participants_msg, SLACK_CONTEXT_NOTE)
        try:
            await self._inner.on_message(
                msg,
                tools,
                history,
                participants_msg,
                contacts_msg,
                is_session_bootstrap=is_session_bootstrap,
                room_id=room_id,
            )
        finally:
            if slack_client is not None and binding is not None:
                await self._set_status(
                    slack_client, binding.channel, binding.thread_ts, ""
                )

    async def on_cleanup(self, room_id: str) -> None:
        """Drop per-room state and forward to the inner adapter."""
        binding = self._room_to_binding.pop(room_id, None)
        if binding is not None:
            thread_key = self._thread_key(
                binding.app_slug, binding.channel, binding.thread_ts
            )
            self._thread_to_room.pop(thread_key, None)
            self._room_locks.pop(thread_key, None)
        await self._inner.on_cleanup(room_id)

    # ── Slack ingress (HTTP webhook) ──────────────────────────────────

    async def _dispatch_event(self, app: SlackApp, payload: dict[str, Any]) -> None:
        """Schedule a Slack event for background processing and return.

        Slack requires HTTP 200 within 3 seconds; we fire the actual
        work into a task so the route handler can ack immediately.
        """
        if not self._accepting_events:
            logger.warning("Dropping Slack event for app %s: shutting down", app.slug)
            return
        task = asyncio.create_task(self._handle_event(app, payload))
        self._background_tasks.add(task)
        task.add_done_callback(self._on_background_task_done)

    def _on_background_task_done(self, task: asyncio.Task[None]) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.exception("Slack background event handler crashed", exc_info=exc)

    async def _handle_event(self, app: SlackApp, payload: dict[str, Any]) -> None:
        event = payload.get("event") or {}
        event_type = event.get("type")

        if event.get("bot_id") or event.get("subtype") == "bot_message":
            return

        if (
            event_type == "app_mention"
            or event_type == "message"
            and event.get("channel_type") == "im"
        ):
            await self._invoke_brain_for_slack_event(app, event)

    async def _invoke_brain_for_slack_event(
        self, app: SlackApp, event: dict[str, Any]
    ) -> None:
        """Synthesize a ``PlatformMessage`` and run it as the brain's judged turn."""
        text = event.get("text", "")
        channel = event.get("channel")
        slack_user = event.get("user", "")
        ts = event.get("ts", "")
        thread_ts = event.get("thread_ts") or ts

        if not channel or not text or not thread_ts:
            logger.debug(
                "Skipping Slack event for app %s: missing channel/text/thread_ts",
                app.slug,
            )
            return

        room_id, is_new_room = await self._get_or_create_room(
            app=app,
            channel=channel,
            thread_ts=thread_ts,
            slack_user=slack_user,
        )

        binding = self._room_to_binding[room_id]
        synthesized = PlatformMessage(
            id=f"slack:{ts}",
            room_id=room_id,
            content=text,
            sender_id=f"slack:{slack_user}",
            sender_type="user",
            sender_name=slack_user or "slack-user",
            message_type="text",
            metadata={
                "slack_app_slug": app.slug,
                "slack_channel_id": channel,
                "slack_thread_ts": thread_ts,
                "slack_user_id": slack_user,
            },
            created_at=datetime.now(UTC),
        )

        # Mirror the user turn into the Band room for audit visibility.
        # Best-effort and tagged context-only; happens before the brain
        # runs so the timeline ordering matches reality.
        if self.config.mirror_slack_context:
            await self._mirror_user_turn_to_room(
                room_id=room_id,
                app=app,
                channel=channel,
                thread_ts=thread_ts,
                slack_user=slack_user,
                ts=ts,
                text=text,
            )

        slack_client = self._get_client(app)
        agent_id = self._rest_agent_id
        real_tools = AgentTools(
            room_id=room_id, rest=self.rest, participants=[], agent_id=agent_id
        )
        tools = SlackTeeingTools(
            wrap=real_tools,
            slack=slack_client,
            binding=binding,
            write_tool_names=self.config.write_tool_names,
            show_tool_progress=self.config.show_tool_progress,
            resolve_sender_from_rest=agent_id is None,
        )

        if await self.try_handle_control(synthesized, tools):
            return

        # Pull thread context from Slack on every event that lands inside
        # an existing thread (``thread_ts != ts``). Slack does NOT deliver
        # prior turns with the event payload, and its own Bolt JS
        # reference implementation calls ``conversations.replies`` per
        # user message for exactly this reason — see
        # https://docs.slack.dev/tools/bolt-js/tutorials/ai-assistant/.
        # Caching the fetched result across turns would break stateless
        # brains (Anthropic, etc.) on every follow-up message. Top-level
        # mentions and brand-new DMs (``thread_ts == ts``) have no prior
        # context to fetch.
        raw_history: list[dict[str, Any]] = []
        if thread_ts != ts:
            raw_history = await self._fetch_thread_history(
                app=app,
                slack=slack_client,
                channel=channel,
                thread_ts=thread_ts,
                exclude_ts=ts,
            )

        if self._inner.history_converter is not None:
            history = self._inner.history_converter.convert(raw_history)
        else:
            history = None

        await self._set_status(slack_client, channel, thread_ts, STATUS_THINKING)
        try:
            await self._inner.run_judged_turn(
                msg=synthesized,
                tools=tools,
                history=history,
                participants_msg=SLACK_CONTEXT_NOTE,
                contacts_msg=None,
                is_session_bootstrap=is_new_room,
                room_id=room_id,
            )
        except TurnResultAlreadyReported:
            # The room already has the failure, and a Slack event has no
            # delivery to mark FAILED.
            logger.debug("Room %s: Slack turn failure already reported", room_id)
        finally:
            await self._set_status(slack_client, channel, thread_ts, "")

    # ── Room management ──────────────────────────────────────────────

    @staticmethod
    def _thread_key(app_slug: str, channel: str, thread_ts: str) -> str:
        # Include ``app_slug`` so two SlackApps that happen to see the same
        # workspace-scoped ``channel:thread_ts`` tuple map to distinct rooms
        # and never cross-route replies into the wrong app/workspace.
        return f"{app_slug}:{channel}:{thread_ts}"

    async def _get_or_create_room(
        self,
        *,
        app: SlackApp,
        channel: str,
        thread_ts: str,
        slack_user: str,
    ) -> tuple[str, bool]:
        """Return ``(room_id, is_new_room)`` for the given Slack thread."""
        thread_key = self._thread_key(app.slug, channel, thread_ts)
        existing = self._thread_to_room.get(thread_key)
        if existing is not None:
            return existing, False

        # Serialise creation per thread. Every Slack event runs in its own
        # background task, so without this two events for one thread can
        # both miss the map above, both create a room, and race on the
        # write below — leaving one orphaned room with a bootstrap event
        # and no traffic. The lock + re-check collapses that to one room.
        lock = self._room_locks.setdefault(thread_key, asyncio.Lock())
        async with lock:
            existing = self._thread_to_room.get(thread_key)
            if existing is not None:
                return existing, False

            response = await self.rest.agent_api_chats.create_agent_chat(
                chat=ChatRoomRequest(),
                request_options=DEFAULT_REQUEST_OPTIONS,
            )
            room_id = response.data.id

            # Persist Slack thread context as a ``task`` event so
            # ``SlackHistoryConverter`` can rehydrate ``thread_to_room`` after
            # the agent restarts.
            await self._emit_context_event(
                room_id=room_id,
                app=app,
                channel=channel,
                thread_ts=thread_ts,
                slack_user=slack_user,
            )

            self._thread_to_room[thread_key] = room_id
            self._room_to_binding[room_id] = SlackRoomBinding(
                app_slug=app.slug,
                channel=channel,
                thread_ts=thread_ts,
            )

        logger.info(
            "Created Band room %s for Slack thread %s (app=%s)",
            room_id,
            thread_key,
            app.slug,
        )
        return room_id, True

    async def _emit_context_event(
        self,
        *,
        room_id: str,
        app: SlackApp,
        channel: str,
        thread_ts: str,
        slack_user: str,
    ) -> None:
        await post_event(
            rest=self.rest,
            room_id=room_id,
            request=ChatEventRequest(
                content="Slack thread context",
                message_type="task",
                metadata={
                    "slack_app_slug": app.slug,
                    "slack_channel_id": channel,
                    "slack_thread_ts": thread_ts,
                    "slack_user_id": slack_user,
                    "slack_room_id": room_id,
                },
            ),
        )

    # ── Slack context mirroring (audit timeline) ─────────────────────

    async def _mirror_user_turn_to_room(
        self,
        *,
        room_id: str,
        app: SlackApp,
        channel: str,
        thread_ts: str,
        slack_user: str,
        ts: str,
        text: str,
    ) -> None:
        """Mirror an inbound Slack user turn into the room as a ``thought``.

        Slack-bridged rooms otherwise hold only the bootstrap ``task``
        event, so the Band UI audit timeline is blank while
        real conversations happen on Slack. This posts each triggering
        user message as a ``thought`` event carrying the Slack thread
        identity so the timeline reflects what was actually said.

        Emitted as a ``thought`` (which history converters skip) and
        tagged ``slack_mirror`` in metadata so it never loops back into
        the brain's history or triggers peer replies. Best-effort: any
        failure here is logged and swallowed so it can't break the reply
        path.
        """
        slack_client = self._get_client(app)
        display_name, handle = await self._resolve_user_label(slack_client, slack_user)
        channel_label = await self._resolve_channel_label(slack_client, channel)

        # Friendly, human-readable line for the Band audit timeline.
        # Raw ids / thread ts stay in metadata; the visible content shows
        # who said what and where.
        if display_name and handle:
            who = f"{display_name} (@{handle})"
        elif display_name or handle:
            who = display_name or f"@{handle}"
        else:
            who = "Slack user"
        content = f"💬 Slack · {channel_label} — {who}: {text}"

        try:
            await post_event(
                rest=self.rest,
                room_id=room_id,
                request=ChatEventRequest(
                    content=content,
                    message_type="thought",
                    metadata={
                        "slack_mirror": True,
                        "slack_app_slug": app.slug,
                        "slack_channel_id": channel,
                        "slack_channel_label": channel_label,
                        "slack_thread_ts": thread_ts,
                        "slack_user_id": slack_user,
                        "slack_user_handle": handle,
                        "slack_user_name": display_name,
                        "slack_ts": ts,
                    },
                ),
            )
        except Exception:
            logger.exception(
                "Failed to mirror Slack user turn to room %s (channel=%s thread_ts=%s)",
                room_id,
                channel,
                thread_ts,
            )

    async def _resolve_user_label(
        self, slack: AsyncWebClient, user_id: str
    ) -> tuple[str, str]:
        """Return ``(display_name, handle)`` for a Slack user id.

        Cached and best-effort: on any failure (missing scope, unknown
        user) returns empty strings so the caller falls back gracefully.
        """
        if not user_id:
            return "", ""
        cached = self._user_label_cache.get(user_id)
        if cached is not None:
            return cached
        display_name, handle = "", ""
        try:
            resp = await slack.users_info(user=user_id)
            user = resp.get("user", {}) or {}
            profile = user.get("profile", {}) or {}
            display_name = (
                profile.get("display_name")
                or profile.get("real_name")
                or user.get("real_name")
                or ""
            )
            handle = user.get("name", "") or ""
        except Exception as exc:  # noqa: BLE001 -- one malformed Slack event must not stop processing of subsequent events
            logger.debug("users.info failed for %s: %s", user_id, exc)
        label = (display_name, handle)
        self._user_label_cache[user_id] = label
        return label

    async def _resolve_channel_label(
        self, slack: AsyncWebClient, channel_id: str
    ) -> str:
        """Return a friendly channel label (``#name``, or ``DM``).

        Cached and best-effort: on failure falls back to the raw id.
        """
        if not channel_id:
            return "unknown channel"
        cached = self._channel_label_cache.get(channel_id)
        if cached is not None:
            return cached
        label = channel_id
        try:
            resp = await slack.conversations_info(channel=channel_id)
            ch = resp.get("channel", {}) or {}
            if ch.get("is_im"):
                label = "DM"
            elif ch.get("name"):
                label = f"#{ch['name']}"
        except Exception as exc:  # noqa: BLE001 -- one malformed Slack event must not stop processing of subsequent events
            logger.debug("conversations.info failed for %s: %s", channel_id, exc)
        self._channel_label_cache[channel_id] = label
        return label

    # ── Slack thread history backfill ────────────────────────────────

    async def _fetch_thread_history(
        self,
        *,
        app: SlackApp,
        slack: AsyncWebClient,
        channel: str,
        thread_ts: str,
        exclude_ts: str,
    ) -> list[dict[str, Any]]:
        """Pull a Slack thread's prior messages via ``conversations.replies``.

        Returns raw history dicts in the same shape as
        ``format_history_for_llm()`` output, so the inner adapter's
        ``history_converter`` can ingest them with no special-casing.

        Only messages authored by *this app's own bot* (matched on the
        ``bot_id`` resolved via ``auth.test``) are mapped to
        ``sender_type="Agent"`` / ``role="assistant"`` so converters treat
        them as the brain's prior turns. Other bots and webhooks in the
        thread are included as external context with a
        ``slack-bot:<id>`` sender so they can never be mistaken for our
        own assistant turns.

        Requires the Slack ``channels:history`` (public channels) and
        ``groups:history`` (private channels) scopes for non-DM mentions.
        If the call fails (missing scope, deleted channel, etc.) we log
        and return an empty list — backfill is best-effort, not a hard
        requirement for replying to the trigger.
        """
        logger.info(
            "Fetching Slack thread history (channel=%s thread_ts=%s)",
            channel,
            thread_ts,
        )
        try:
            response = await slack.conversations_replies(
                channel=channel,
                ts=thread_ts,
            )
        except Exception as exc:
            # Pull the Slack-level error code out of SlackApiError so the
            # diagnosis ("missing_scope, needed: groups:history") shows up
            # on the headline log line instead of buried in the traceback.
            slack_err: dict[str, Any] = {}
            response_obj = getattr(exc, "response", None)
            if response_obj is not None:
                data = getattr(response_obj, "data", None)
                if isinstance(data, dict):
                    slack_err = {
                        k: data.get(k) for k in ("error", "needed", "provided")
                    }
            logger.exception(
                "conversations.replies FAILED (channel=%s thread_ts=%s) "
                "slack_error=%s — usually means missing scope "
                "(channels:history for public channels, groups:history "
                "for private channels, im:history for DMs, mpim:history "
                "for group DMs) or the bot is not a member of the channel",
                channel,
                thread_ts,
                slack_err or "<unknown>",
            )
            return []

        try:
            messages: list[dict[str, Any]] = list(response["messages"])  # type: ignore[index]
        except (KeyError, TypeError):
            messages = list(getattr(response, "messages", []) or [])
        logger.info(
            "conversations.replies returned %d message(s) for thread %s:%s",
            len(messages),
            channel,
            thread_ts,
        )

        own_bot_id = await self._resolve_bot_id(app, slack)
        raw: list[dict[str, Any]] = []
        agent_name = self.agent_name or "agent"
        for m in messages:
            if m.get("ts") == exclude_ts:
                continue
            text = m.get("text", "") or ""
            if not text:
                continue
            msg_bot_id = m.get("bot_id")
            is_bot = bool(msg_bot_id) or m.get("subtype") == "bot_message"
            # Only this bridge's own bot counts as our prior assistant turns.
            # ``own_bot_id`` is None when auth.test failed — then we can't
            # prove ownership, so treat every bot message as external.
            is_own_bot = is_bot and own_bot_id is not None and msg_bot_id == own_bot_id
            # Skip the bridge's own Block Kit progress/plan/status messages.
            # Those are posted with ``blocks`` and a placeholder fallback
            # ("Working on it…"/"Done"); re-ingesting them would feed the
            # brain fake assistant turns on every follow-up. Real replies
            # (slack_send_message) are plain text with no blocks, so they're
            # kept. Other apps' block messages are dropped too — arbitrary
            # block payloads don't convert to useful plain-text history.
            if is_own_bot and m.get("blocks"):
                continue
            if is_own_bot:
                sender_name = agent_name
                sender_type = "Agent"
                role = "assistant"
            elif is_bot:
                # Another bot/webhook in the thread — external context, never
                # our own assistant turn. Identify it so the brain can tell
                # it apart from human users.
                bot_label = msg_bot_id or m.get("username") or "unknown"
                sender_name = f"slack-bot:{bot_label}"
                sender_type = "user"
                role = "user"
            else:
                slack_user = m.get("user") or "slack-user"
                sender_name = f"slack:{slack_user}"
                sender_type = "user"
                role = "user"
            raw.append(
                {
                    "role": role,
                    "content": text,
                    "sender_name": sender_name,
                    "sender_type": sender_type,
                    "message_type": "text",
                    "metadata": {
                        "slack_channel_id": channel,
                        "slack_thread_ts": thread_ts,
                        "slack_ts": m.get("ts"),
                    },
                }
            )
        logger.info(
            "Slack thread backfill: %d message(s) kept for brain "
            "(channel=%s thread_ts=%s, trigger ts=%s excluded)",
            len(raw),
            channel,
            thread_ts,
            exclude_ts,
        )
        return raw

    # ── Slack assistant-pane status indicators ────────────────────────

    @staticmethod
    async def _set_status(
        slack: AsyncWebClient,
        channel: str,
        thread_ts: str,
        status: str,
    ) -> None:
        """Set or clear the Slack assistant-pane status indicator.

        ``assistant.threads.setStatus`` only takes effect in the Slack
        Agents & AI Apps assistant pane (and requires the
        ``assistant:write`` scope). For DMs/channels outside that
        surface, Slack returns an error which we swallow at DEBUG —
        the bot still works, the user just doesn't see "thinking…".
        """
        try:
            await slack.assistant_threads_setStatus(
                channel_id=channel,
                thread_ts=thread_ts,
                status=status,
            )
        except Exception:
            logger.debug(
                "assistant.threads.setStatus failed (status=%r channel=%s thread_ts=%s)",
                status,
                channel,
                thread_ts,
                exc_info=True,
            )

    # ── Slack web client management ──────────────────────────────────

    @staticmethod
    def _default_web_client_factory(app: SlackApp) -> AsyncWebClient:
        # slack extra kept out of this module's unconditional import surface;
        # TYPE_CHECKING above supplies the annotation without a runtime cost
        from slack_sdk.web.async_client import AsyncWebClient  # noqa: PLC0415

        return AsyncWebClient(token=app.bot_token)

    def _get_client(self, app: SlackApp) -> AsyncWebClient:
        client = self._web_clients.get(app.slug)
        if client is None:
            client = self._web_client_factory(app)
            self._web_clients[app.slug] = client
        return client

    async def _resolve_bot_id(self, app: SlackApp, slack: AsyncWebClient) -> str | None:
        """Return this app's own Slack ``bot_id`` (via ``auth.test``).

        Cached per app slug. Used by :meth:`_fetch_thread_history` to tell
        *our* prior replies apart from other bots/webhooks in the thread —
        only messages from this bot id are mapped to assistant history.
        Best-effort: on failure we cache ``None`` so foreign bot messages
        are treated as external context rather than our own turns.
        """
        if app.slug in self._bot_ids:
            return self._bot_ids[app.slug]
        bot_id: str | None = None
        try:
            resp = await slack.auth_test()
            bot_id = resp.get("bot_id") or None
        except Exception as exc:  # noqa: BLE001 -- one malformed Slack event must not stop processing of subsequent events
            logger.debug("auth.test failed for app %s: %s", app.slug, exc)
        self._bot_ids[app.slug] = bot_id
        return bot_id
