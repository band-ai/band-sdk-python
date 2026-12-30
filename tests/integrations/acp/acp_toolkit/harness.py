"""Harness + result view: drive a real ACPClientAdapter against a fake agent."""

from __future__ import annotations

import asyncio
import contextlib
import re
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal, NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import NAMESPACE_URL, uuid5

from acp import connect_to_agent
from acp.agent.connection import AgentSideConnection
from acp.schema import NewSessionResponse, PromptResponse

from band.adapters.cursor_acp import CursorACPAdapter
from band.converters.acp_client import ACPClientMetadataKey
from band.core.protocols import AgentToolsProtocol, TurnResultAlreadyReported
from band.core.retention import Residency
from band.core.types import (
    AgentInput,
    HistoryProvider,
    MessageType,
    PlatformMessage,
)
from band.integrations.acp.client_adapter import (
    ACPClientAdapter,
    ACPClientAdapterConfig,
    _resolve_launcher,
)
from band.integrations.acp.client_runtime import ACPRuntime
from band.integrations.acp.client_types import ACPClientSessionState, ACPRoom
from band.integrations.acp.cursor import ROOM_COMMAND, CursorCommandWord
from band.integrations.acp.types import ToolCallRoomEvent, ToolResultRoomEvent
from band.runtime.formatters import format_current_inputs
from band.testing import FakeAgentTools
from tests.adapters.waiting import until
from tests.integrations.acp.acp_toolkit.agent import (
    END_TURN_STOP,
    EXIT_RECORD,
    FakeACPAgent,
    Gate,
)
from tests.testing.support import seeded_participant

# The room ``AcpSession.send`` talks to unless told otherwise.
DEFAULT_ROOM = "room-1"

_SESSION_EVENT_MARKER = ACPClientMetadataKey.SESSION  # the adapter's resume record

RELEASED = frozenset({Residency.SUSPENDED, Residency.CLOSED})

# A command naming a pending Cursor decision, capturing its word and token.
_DECISION_COMMAND = re.compile(
    re.escape(f"`{ROOM_COMMAND} ")
    + f"({'|'.join(map(re.escape, CursorCommandWord))})"
    + r" ([^`\s]+)"
)


class DecisionCommand(NamedTuple):
    """The first command a Cursor decision prompt asks the room to reply with."""

    word: CursorCommandWord
    token: str


@dataclass(frozen=True)
class RoomActivity:
    """One room write, retained in the order the adapter made it."""

    kind: Literal["message", "event"]
    content: str
    message_type: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        """A compact, human-readable tag for asserting transcript shape/order.

        e.g. ``"message"``, ``"thought"``, ``"tool_call"``, ``"task"``, and
        ``"tool_call (permission)"`` for a synthetic permission event.
        """
        if self.kind == "message":
            return "message"
        suffix = " (permission)" if self.metadata.get("permission_request") else ""
        return f"{self.message_type}{suffix}"


class TranscriptTools(FakeAgentTools):
    """Fake tools that retain the complete order of room writes."""

    def __init__(self) -> None:
        super().__init__(
            participants=[
                seeded_participant(sender, handle=f"@{sender}")
                for sender in ("peer-1", "alice", "bob", "carol", "user")
            ]
        )
        self.transcript: list[RoomActivity] = []

    @property
    def reply(self) -> Reply:
        return Reply(
            messages=self.messages_sent,
            events=self.events_sent,
            transcript=self.transcript,
            memories=self.memories,
        )

    async def send_message(
        self, content: str, mentions: list[str] | list[dict[str, str]] | None = None
    ) -> dict[str, Any]:
        message = await super().send_message(content, mentions)
        self.transcript.append(RoomActivity(kind="message", content=content))
        return message

    async def send_event(
        self,
        content: str,
        message_type: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event = await super().send_event(content, message_type, metadata)
        self.transcript.append(
            RoomActivity(
                kind="event",
                content=content,
                message_type=message_type,
                metadata=dict(metadata or {}),
            )
        )
        return event


# ---------------------------------------------------------------------------
# Low-level transport-seam double (spy over ACPRuntime's spawn_process contract).
# Use FakeSpawn to unit-test the runtime/adapter's own call sequence (initialize,
# transport_kwargs, capability selection) with a scripted connection; use the
# higher-level FakeACPAgent + acp_adapter (below) to test behavior over a real wire.
# ---------------------------------------------------------------------------


# What a scripted connection's prompt answers: the turn ended normally.
END_TURN = PromptResponse(stop_reason=END_TURN_STOP)


def make_acp_connection(*, http: bool = True, sse: bool = False) -> AsyncMock:
    """A scripted ACP connection whose init advertises the given MCP capabilities."""
    conn = AsyncMock()
    conn.prompt = AsyncMock(return_value=END_TURN)
    conn.initialize = AsyncMock(
        return_value=MagicMock(
            agent_capabilities=MagicMock(mcp_capabilities=MagicMock(http=http, sse=sse))
        )
    )
    return conn


@dataclass
class FakeSpawn:
    """A fake ``spawn_process`` seam: records calls (spy) and yields a scripted conn.

    Drop-in for the injectable ``spawn_process`` on ``ACPRuntime``
    so tests exercise the real transport seam by dependency injection instead of
    patching module globals. The instance *is* the callable and returns an async
    context manager, matching the runtime's contract:
    ``spawn(client, *command, env=..., cwd=..., transport_kwargs=...) -> CM yielding (conn, proc)``.
    """

    conn: Any = field(default_factory=make_acp_connection)
    proc: Any = field(default_factory=MagicMock)
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = field(default_factory=list)

    @asynccontextmanager
    async def __call__(
        self, client: Any, *args: Any, **kwargs: Any
    ) -> AsyncIterator[tuple[Any, Any]]:
        self.calls.append((args, kwargs))
        yield self.conn, self.proc

    @property
    def last_call(self) -> tuple[tuple[Any, ...], dict[str, Any]]:
        return self.calls[-1]

    @property
    def last_kwargs(self) -> dict[str, Any]:
        return self.calls[-1][1]


SCRIPTED_SESSION = "acp-session-123"


def scripted_session_spawn(session_id: str = SCRIPTED_SESSION) -> FakeSpawn:
    """A spawn whose scripted connection opens ``session_id`` for every room."""
    conn = make_acp_connection()
    conn.new_session = AsyncMock(return_value=NewSessionResponse(session_id=session_id))
    return FakeSpawn(conn=conn)


@asynccontextmanager
async def torn_down(adapter: ACPClientAdapter) -> AsyncIterator[None]:
    """Tear down every room ``adapter`` opened, on exit."""
    try:
        yield
    finally:
        await adapter.cleanup_all()


@dataclass(frozen=True)
class Launch:
    """How an adapter launched and set up its agent process for one room."""

    command: tuple[str, ...]
    env: dict[str, str] | None
    cwd: str | None
    use_unstable_protocol: bool
    auth_method: str | None
    client_capabilities: object | None


class SlowFailureReports(TranscriptTools):
    """Room tools whose first ``lost`` failure posts are lost, as in a REST
    outage, and whose next one lands only once ``reporting`` is released."""

    def __init__(self, *, lost: int) -> None:
        super().__init__()
        self.reporting = Gate()
        self._lost = lost

    async def send_event(
        self, content: str, message_type: str, metadata: dict[str, Any] | None = None
    ) -> Any:
        if message_type == MessageType.ERROR:
            if self._lost:
                self._lost -= 1
                raise ConnectionError("Band REST unavailable")
            await self.reporting.hold()
        return await super().send_event(content, message_type, metadata)


def pending_decisions(adapter: CursorACPAdapter) -> dict[str, list[str]]:
    """The open decision tokens of each room that has any."""
    return {
        room_id: list(decisions)
        for room_id, decisions in adapter._pending_decisions.items()
        if decisions
    }


async def started_runtime(
    adapter: ACPClientAdapter, room: str = DEFAULT_ROOM
) -> ACPRuntime:
    """A started runtime built by ``adapter`` for ``room``, outside residency."""
    runtime = adapter._build_runtime(room_holder(adapter, room), 1)
    await runtime.start()
    return runtime


async def released(room: ACPRoom) -> None:
    """Let a release already started for ``room`` confirm closure."""
    await until(
        lambda: room.retained.snapshot.state in RELEASED,
        failure=f"{room.room_id} never released",
    )


def accepted_work(room: ACPRoom) -> list[asyncio.Task[Any]]:
    """The tasks ``room`` holds as accepted work, such as a turn still running
    detached after its message returned."""
    current = asyncio.current_task()
    return [
        task
        for task in asyncio.all_tasks()
        if task is not current and room.retained.enrolls(task)
    ]


async def accepted_work_finished(room: ACPRoom) -> None:
    """Wait for every task ``room`` holds as accepted work."""
    await asyncio.gather(*accepted_work(room), return_exceptions=True)


def room_holder(adapter: ACPClientAdapter, room: str = DEFAULT_ROOM) -> ACPRoom:
    """A holder for ``room`` with its workspace, not registered for residency."""
    return ACPRoom(room_id=room, workspace=adapter._workspaces.claim(room))


def decision_command(text: str) -> DecisionCommand | None:
    """The command ``text`` asks the room to reply with, when it is a Cursor
    decision prompt."""
    match = _DECISION_COMMAND.search(text)
    return (
        None
        if match is None
        else DecisionCommand(CursorCommandWord(match[1]), match[2])
    )


def decision_token(prompt: str) -> str:
    """The token a Cursor decision prompt asks the room to answer with."""
    command = decision_command(prompt)
    assert command is not None, prompt
    return command.token


async def launch_for(adapter: ACPClientAdapter, room: str = DEFAULT_ROOM) -> Launch:
    """Start ``room``'s runtime through the adapter's real ``_build_runtime`` and
    record the subprocess launch, which is replaced by a scripted connection."""
    spawn = FakeSpawn()
    with (
        patch("band.integrations.acp.client_adapter.spawn_agent_process", spawn),
        patch("band.integrations.acp.client_adapter.shutil.which", return_value=None),
    ):
        runtime = await started_runtime(adapter, room)
    await runtime.stop()
    command, kwargs = spawn.last_call
    authenticate = spawn.conn.authenticate.await_args
    return Launch(
        command=command,
        env=kwargs["env"],
        cwd=kwargs["cwd"],
        use_unstable_protocol=kwargs.get("use_unstable_protocol", False),
        auth_method=None if authenticate is None else authenticate.kwargs["method_id"],
        client_capabilities=spawn.conn.initialize.await_args.kwargs.get(
            "client_capabilities"
        ),
    )


def inject_acp_spawn(
    adapter: ACPClientAdapter, spawn: FakeSpawn | Callable[..., Any]
) -> None:
    """Patch ``adapter._build_runtime`` so each room runtime uses ``spawn``."""

    def _build_runtime(room: ACPRoom, generation: int) -> ACPRuntime:
        return ACPRuntime(
            command=_resolve_launcher(adapter._spawn_command(room.workspace)),
            env=adapter._spawn_env(room.room_id),
            cwd=room.workspace,
            auth_method=adapter.config.auth_method,
            client_factory=partial(adapter._runtime_client_factory, room, generation),
            spawn_process=spawn,
            pass_builtin_transport_options=False,
        )

    adapter._build_runtime = _build_runtime  # type: ignore[method-assign]


@dataclass
class Reply:
    """A readable view of what the adapter posted back for one turn."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    transcript: list[RoomActivity] = field(default_factory=list)
    memories: list[dict[str, Any]] = field(default_factory=list)

    @property
    def outline(self) -> list[str]:
        """The room writes as ordered, human-readable labels (see RoomActivity.label).

        Lets a test assert the shape and order of a turn — e.g.
        ``["tool_call (permission)", "message", "tool_result (permission)", "task"]``
        — without index and metadata bookkeeping.
        """
        return [activity.label for activity in self.transcript]

    def _events_of(self, message_type: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e.get("message_type") == message_type]

    @property
    def texts(self) -> list[str]:
        return [m["content"] for m in self.messages]

    @property
    def thoughts(self) -> list[str]:
        return [e["content"] for e in self._events_of("thought")]

    @property
    def errors(self) -> list[str]:
        return [e["content"] for e in self._events_of("error")]

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        return [
            e
            for e in self._events_of("tool_call")
            if not (e.get("metadata") or {}).get("permission_request")
        ]

    @property
    def tool_results(self) -> list[dict[str, Any]]:
        return self._events_of("tool_result")

    @property
    def tool_call_names(self) -> list[str]:
        """Narrated tool_call names in order — the canonical vocabulary
        consumers match on. Parsed through the room-payload model, so a
        malformed event fails loudly here rather than passing vacuously."""
        return [
            ToolCallRoomEvent.model_validate_json(e["content"]).name
            for e in self.tool_calls
        ]

    @property
    def tool_call_args(self) -> list[dict[str, Any]]:
        """Narrated tool_call arguments in order (see ``tool_call_names``)."""
        return [
            ToolCallRoomEvent.model_validate_json(e["content"]).args
            for e in self.tool_calls
        ]

    @property
    def parsed_tool_results(self) -> list[ToolResultRoomEvent]:
        """Narrated tool_result payloads in order."""
        return [
            ToolResultRoomEvent.model_validate_json(e["content"])
            for e in self.tool_results
        ]

    @property
    def tool_result_names(self) -> list[str]:
        """Narrated tool_result names in order (see ``tool_call_names``)."""
        return [result.name for result in self.parsed_tool_results]

    @property
    def plans(self) -> list[str]:
        # Task events, minus the adapter's trailing "ACP client session" bookkeeping.
        return [
            e["content"]
            for e in self._events_of("task")
            if _SESSION_EVENT_MARKER not in (e.get("metadata") or {})
        ]

    @property
    def permissions(self) -> list[dict[str, Any]]:
        return [
            e
            for e in self._events_of("tool_call")
            if (e.get("metadata") or {}).get("permission_request")
        ]


class AcpSession:
    """Driver over a started ACPClientAdapter — send messages, read back effects."""

    def __init__(self, adapter: ACPClientAdapter, agent: FakeACPAgent) -> None:
        self.adapter = adapter
        self.agent = agent
        self._last_tools: TranscriptTools | None = None

    @property
    def last_reply(self) -> Reply:
        """What the most recent ``send`` posted, even if it raised.

        A genuine provider failure now fails the turn (raises out of
        ``on_message``) instead of returning normally, so a test covering
        that path can't get the posted error event from ``send``'s return
        value — it reads this instead.
        """
        assert self._last_tools is not None, "send() has not been called yet"
        return self._last_tools.reply

    async def send(
        self,
        content: str,
        *,
        room: str = DEFAULT_ROOM,
        history: ACPClientSessionState | None = None,
        bootstrap: bool = False,
        room_context: list[dict[str, Any]] | None = None,
        participants_msg: str | None = None,
        contacts_msg: str | None = None,
        tools: TranscriptTools | None = None,
    ) -> Reply:
        """Deliver ``content`` to ``room`` and return what the adapter posted back.

        ``bootstrap=True`` with a ``history`` models the first message after an
        adapter (re)start, when the runtime hands over the room's converted
        platform history. ``room_context`` seeds what the platform returns if
        the adapter re-fetches the room transcript itself (the off-bootstrap
        rehydration path). ``participants_msg``/``contacts_msg`` model the
        change-triggered roster/contacts updates the runtime attaches to a turn.
        """
        tools = tools or TranscriptTools()
        if room_context is not None:
            tools.set_room_context(room_context)
        self._last_tools = tools
        await self.adapter.on_message(
            live_message(content, room_id=room),
            tools,
            history or ACPClientSessionState(),
            participants_msg=participants_msg,
            contacts_msg=contacts_msg,
            is_session_bootstrap=bootstrap,
            room_id=room,
        )
        return tools.reply

    async def send_batch(
        self,
        *messages: PlatformMessage,
        room: str = DEFAULT_ROOM,
        bootstrap: bool = False,
    ) -> Reply:
        """Deliver ``messages`` to ``room`` as one turn through the batch entry.

        The scripted peer answers in text rather than through a Band tool, so
        the turn's reply verdict is not what a test observes here and is let go.
        """
        tools = TranscriptTools()
        self._last_tools = tools
        with contextlib.suppress(TurnResultAlreadyReported):
            await self.adapter.on_messages(
                AgentInput(
                    msg=messages[0],
                    messages=messages,
                    tools=tools,
                    history=HistoryProvider(raw=[]),
                    participants_msg=None,
                    contacts_msg=None,
                    is_session_bootstrap=bootstrap,
                    room_id=room,
                )
            )
        return tools.reply

    async def send_judged(
        self,
        content: str,
        *,
        room: str = DEFAULT_ROOM,
        tools: TranscriptTools | None = None,
    ) -> Reply:
        """Deliver ``content`` through ``on_event``, as the runtime does, so
        its turn is judged; return what the adapter posted back."""
        tools = self._last_tools = tools or TranscriptTools()
        await self.adapter.on_event(
            AgentInput(
                msg=live_message(content, room_id=room),
                tools=tools,
                history=HistoryProvider(raw=[]),
                participants_msg=None,
                contacts_msg=None,
                is_session_bootstrap=False,
                room_id=room,
            )
        )
        return tools.reply

    def room(self, room: str = DEFAULT_ROOM) -> ACPRoom:
        return self.adapter._rooms[room]

    def session_id(self, room: str) -> str:
        session = self.room(room).session
        assert session is not None, f"{room} has no session"
        return session.session_id

    def runtime(self, room: str = DEFAULT_ROOM) -> ACPRuntime:
        runtime = self.room(room).runtime
        assert runtime is not None, f"{room} has no process"
        return runtime

    def runtime_keeps_output_of(self, session_id: str, *, room: str) -> bool:
        """Whether the room's runtime still holds what a turn collected for
        ``session_id``; a retired session's must not linger."""
        return bool(self.runtime(room).get_collected_chunks(session_id))

    async def retired_sessions_closed(self, room: str = DEFAULT_ROOM) -> None:
        """Wait for the room's background closes of retired sessions."""
        await asyncio.gather(*self.room(room).session_closes)


def fake_agent_config(**settings: Any) -> ACPClientAdapterConfig:
    """Settings for an adapter paired in process with a ``FakeACPAgent``.

    The command is never spawned; Band tool injection is off unless asked for.
    """
    return ACPClientAdapterConfig(
        **{"command": "fake-agent", "inject_band_tools": False, **settings}
    )


@asynccontextmanager
async def acp_adapter(
    agent: FakeACPAgent,
    config: ACPClientAdapterConfig | None = None,
    **adapter_kwargs: Any,
) -> AsyncIterator[AcpSession]:
    """A started ``ACPClientAdapter`` wired to ``agent`` over an in-process socketpair.

    Yields an :class:`AcpSession`; tears the adapter down on exit.
    """
    adapter = ACPClientAdapter(config or fake_agent_config(), **adapter_kwargs)
    async with started_acp_adapter(adapter, agent) as session:
        yield session


@asynccontextmanager
async def started_acp_adapter(
    adapter: ACPClientAdapter, agent: FakeACPAgent
) -> AsyncIterator[AcpSession]:
    """Start any ``ACPClientAdapter`` (or subclass) wired to ``agent`` in process.

    Yields an :class:`AcpSession`; tears the adapter down on exit.
    """
    pair_in_process(adapter, agent)
    try:
        await adapter.on_started("Fake Agent", "in-process fake")
        yield AcpSession(adapter, agent)
    finally:
        await adapter.stop()


def pair_in_process(adapter: ACPClientAdapter, agent: FakeACPAgent) -> None:
    """Wire every room runtime ``adapter`` opens to ``agent`` in process."""
    inject_acp_spawn(adapter, spawn_in_process(agent))


def spawn_in_process(agent: FakeACPAgent) -> Callable[..., Any]:
    """A ``spawn_process`` that pairs the adapter's client with ``agent`` over a
    socketpair — real ACP JSON-RPC on real asyncio streams, no subprocess."""

    @asynccontextmanager
    async def _spawn(
        client: Any,
        *args: Any,
        env: Any = None,
        cwd: Any = None,
        transport_kwargs: Any = None,
    ) -> AsyncIterator[tuple[Any, Any]]:
        del env, cwd, transport_kwargs
        agent.launch_command = args
        async with AsyncExitStack() as stack:
            client_sock, agent_sock = socket.socketpair()
            stack.callback(client_sock.close)
            stack.callback(agent_sock.close)
            reader_c, writer_c = await asyncio.open_connection(sock=client_sock)
            stack.push_async_callback(close_stream, writer_c)
            reader_a, writer_a = await asyncio.open_connection(sock=agent_sock)
            stack.push_async_callback(close_stream, writer_a)
            agent_conn = AgentSideConnection(
                agent, writer_a, reader_a, use_unstable_protocol=True
            )
            stack.push_async_callback(close_connection, agent_conn)
            conn = connect_to_agent(
                client,
                writer_c,
                reader_c,
                observers=[agent.record_client_send],
                use_unstable_protocol=True,
            )
            stack.push_async_callback(close_connection, conn)
            stack.callback(agent.lifecycle.append, EXIT_RECORD)
            agent.hang_up = writer_a.close
            if (cancel_error := agent._cancel_error) is not None:

                async def broken_cancel(session_id: str, **kwargs: Any) -> None:
                    del session_id, kwargs
                    raise cancel_error

                conn.cancel = broken_cancel  # type: ignore[method-assign]
            try:
                yield conn, agent_conn
            finally:
                await _exit(agent)

    return _spawn


async def close_stream(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


async def close_connection(connection: Any) -> None:
    with contextlib.suppress(Exception):
        await connection.close()


async def _exit(agent: FakeACPAgent) -> None:
    if (gate := agent.exit_gate) is not None:
        await gate.hold()
    if (failure := agent.exit_failure) is not None:
        agent.exit_failure = None
        raise failure


LIVE_SENDER_NAME = "Peer"
LIVE_TIMESTAMP = datetime(2024, 1, 1, tzinfo=UTC)


def live_message(
    content: str,
    *,
    room_id: str = DEFAULT_ROOM,
    sender_id: str = "peer-1",
    sender_name: str = LIVE_SENDER_NAME,
) -> PlatformMessage:
    """The message ``AcpSession.send`` delivers for ``content``.

    Deterministic, so a test can name the exact record the model must be shown.
    """
    return PlatformMessage(
        id=str(uuid5(NAMESPACE_URL, content)),
        room_id=room_id,
        content=content,
        sender_id=sender_id,
        sender_type="Agent",
        sender_name=sender_name,
        message_type="text",
        metadata={},
        created_at=LIVE_TIMESTAMP,
    )


def live_line(content: str) -> str:
    """The current-input record ``AcpSession.send`` delivers for ``content``.

    The adapter's contract puts it last in every prompt, so tests assert
    position against this projection instead of hand-building the record.
    """
    return format_current_inputs([live_message(content)]).splitlines()[-1]


async def send_to(
    adapter: ACPClientAdapter,
    room_id: str,
    tools: AgentToolsProtocol | None = None,
    *,
    content: str = "Hello",
) -> None:
    """Deliver one non-bootstrap message to ``room_id``, as the runtime does."""
    await adapter.on_message(
        live_message(content, room_id=room_id),
        tools or TranscriptTools(),
        ACPClientSessionState(),
        None,
        None,
        is_session_bootstrap=False,
        room_id=room_id,
    )
