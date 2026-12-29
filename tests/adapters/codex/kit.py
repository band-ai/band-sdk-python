"""Shared doubles and helpers for the Codex adapter tests."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest_asyncio
from pydantic import BaseModel

from band.adapters.codex import CodexAdapter, CodexAdapterConfig, CodexCommand
from band.adapters.codex.approvals import ApprovalDecision, PendingApproval
from band.client.streaming import ControlMode
from band.converters.codex import CODEX_RESUME_RECORD
from band.converters.helpers import HISTORY_REPLAY_HEADING
from band.core.exceptions import InputNotAccepted
from band.core.protocols import AgentToolsProtocol
from band.core.retention import Residency, RetainedRoom
from band.core.types import (
    AgentInput,
    HistoryProvider,
    MessageType,
    PlatformMessage,
)
from band.integrations.codex import (
    DYNAMIC_TOOL_CALL_METHOD,
    TRANSPORT_CLOSED,
    RpcEvent,
)
from band.integrations.codex.types import (
    CodexApprovalMethod,
    CodexItemType,
    CodexMetadataKey,
    CodexRequestMethod,
    CodexSessionState,
)
from band.runtime.decisions import DecisionRegistry
from band.runtime.tools import BandTool
from band.testing import FakeAgentTools
from tests.adapters.codex.codexturns import (
    FIRST_THREAD_ID,
    FakeCodexClient,
    await_released_turn,
    event_notification,
    event_request,
    final_text,
    make_codex_adapter,
    tool_call_request,
    turn_completed,
)
from tests.adapters.dispatch import deliver_event, deliver_message
from tests.adapters.hold import Hold
from tests.adapters.waiting import until
from tests.paths import host_absolute_path

ROOM_ID = "room-1"

#: The ``started_codex`` fixture: start an adapter on scripted processes.
StartCodex = Callable[..., Awaitable[CodexAdapter]]
# An approval wait no test outlasts: the room's human decides first.
PATIENT_APPROVAL_S = 3600
# Bounds a step that would otherwise hang the test if the adapter regressed.
HANG_GUARD_S = 5
# A process close bound a held close overruns.
CLOSE_BOUND_S = 0.5
ALICE = {
    "id": "user-1",
    "name": "Alice",
    "handle": "alice",
    "type": "User",
    "role": "member",
    "status": "active",
}


def make_platform_message(
    room_id: str = ROOM_ID, content: str = "hello"
) -> PlatformMessage:
    return PlatformMessage(
        id=str(uuid4()),
        room_id=room_id,
        content=content,
        sender_id="user-1",
        sender_type="User",
        sender_name="Alice",
        message_type="text",
        metadata={},
        created_at=datetime.now(UTC),
    )


def agent_input(
    content: str,
    tools: AgentToolsProtocol,
    *,
    raw_history: list[dict[str, Any]] | None = None,
    room_id: str = ROOM_ID,
    is_session_bootstrap: bool = True,
) -> AgentInput:
    return AgentInput(
        msg=make_platform_message(room_id=room_id, content=content),
        tools=tools,
        history=HistoryProvider(raw=raw_history or []),
        participants_msg=None,
        contacts_msg=None,
        is_session_bootstrap=is_session_bootstrap,
        room_id=room_id,
    )


def stored(msg: PlatformMessage) -> dict[str, Any]:
    """``msg`` as the platform's room context returns it."""
    return {
        "id": msg.id,
        "content": msg.content,
        "sender_id": msg.sender_id,
        "sender_type": msg.sender_type,
        "sender_name": msg.sender_name,
        "message_type": msg.message_type,
        "inserted_at": msg.created_at.isoformat(),
    }


#: A room's stored history before a test's first turn, and its replay line.
TRANSCRIPT = [stored(make_platform_message(content="earlier context"))]
REPLAYED = "[Alice]: earlier context"


def replayed_history(turn: dict[str, Any]) -> list[str]:
    """The texts of a ``turn/start`` input that replay the room's history."""
    return [
        item["text"]
        for item in turn["input"]
        if item["text"].startswith(HISTORY_REPLAY_HEADING)
    ]


def resume_records(tools: FakeAgentTools) -> list[dict[str, Any]]:
    """The Codex resume records ``tools`` posted, oldest first."""
    return [
        event
        for event in tools.events_sent
        if event["content"] == CODEX_RESUME_RECORD.label
    ]


def recorded_thread(thread_id: str, room_id: str = ROOM_ID) -> dict[str, Any]:
    """The history entry of a room's Codex resume record."""
    return {
        "message_type": MessageType.TASK,
        "content": CODEX_RESUME_RECORD.label,
        "metadata": {
            CodexMetadataKey.ROOM: room_id,
            CodexMetadataKey.THREAD: thread_id,
        },
    }


class ToolSchemaFakeTools(FakeAgentTools):
    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("participants", [ALICE])
        super().__init__(**kwargs)

    def get_openai_tool_schemas(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "band_send_message",
                    "description": "Send a message",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string"},
                            "mentions": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "required": ["content", "mentions"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "band_send_event",
                    "description": "Send an event",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string"},
                            "message_type": {"type": "string"},
                        },
                        "required": ["content", "message_type"],
                    },
                },
            },
        ]


#: Why FailingNoticeTools cannot post a notice.
NOTICE_REJECTED = "platform rejected the notice"


class FailingNoticeTools(ToolSchemaFakeTools):
    """Room tools whose every notice the platform rejects."""

    async def send_notice(
        self, content: str, mentions: list[dict[str, str]] | None = None
    ) -> Any:
        raise RuntimeError(NOTICE_REJECTED)


# model/list as codex-cli reports it: per-model efforts, including ones newer
# than the SDK ever knew about.
LIVE_EFFORTS_MODEL_LIST: dict[str, Any] = {
    "data": [
        {
            "id": "gpt-6-sol",
            "supportedReasoningEfforts": [
                {"reasoningEffort": "low"},
                {"reasoningEffort": "max"},
                {"reasoningEffort": "ultra"},
            ],
        },
        {"id": "other", "supportedReasoningEfforts": [{"reasoningEffort": "minimal"}]},
    ]
}


def patch_codex_clients_by_room(
    adapter: CodexAdapter, clients: dict[str, FakeCodexClient]
) -> None:
    """Give each room its own fake app-server, as the real adapter does."""

    def _build(_workspace: str) -> FakeCodexClient:
        room_id = adapter._active_room.get()
        assert room_id is not None
        return clients[room_id]

    adapter._build_client = _build  # type: ignore[method-assign]


def residency_of(adapter: CodexAdapter, room_id: str) -> RetainedRoom | None:
    """The room's residency owner handle, or None once the room is forgotten."""
    room = adapter._room_clients.get(room_id)
    return room.retained if room is not None else None


def thread_of(adapter: CodexAdapter, room_id: str) -> str | None:
    """The Codex thread the room is on, or None while it has none."""
    return adapter._room_threads.get(room_id)


def wire_codex_room(
    adapter: CodexAdapter,
    client: FakeCodexClient,
    room_id: str = ROOM_ID,
) -> None:
    adapter._room_client(room_id).client = client
    adapter._active_room.set(room_id)


async def start_room_process(adapter: CodexAdapter, room_id: str = ROOM_ID) -> None:
    """Bring up ``room_id``'s Codex process through a local command's lease."""
    await deliver_message(
        adapter,
        make_platform_message(room_id=room_id, content=f"/{CodexCommand.MODEL}"),
        ToolSchemaFakeTools(),
        CodexSessionState(),
        None,
        None,
        is_session_bootstrap=False,
        room_id=room_id,
    )


@dataclass(frozen=True)
class CodexTurn:
    """What one driven turn left behind, as the projections tests assert on."""

    adapter: CodexAdapter
    client: FakeCodexClient
    tools: FakeAgentTools

    @property
    def tool_response(self) -> tuple[int | str, dict[str, Any]]:
        """``(request_id, payload)`` of the first tool-call response sent back."""
        return self.client.responses[0]

    @property
    def content_items(self) -> list[dict[str, Any]]:
        """Content items the adapter returned for the first tool call."""
        return self.tool_response[1]["contentItems"]


async def run_codex_turn(
    *,
    events: list[RpcEvent],
    tools: FakeAgentTools | None = None,
    config: CodexAdapterConfig | None = None,
    **adapter_kwargs: Any,
) -> CodexTurn:
    """Drive one full Codex turn against ``events`` and return what it produced.

    Wraps the scaffolding a turn test otherwise repeats -- fake transport,
    adapter wired to it, ``on_started``, one bootstrap ``on_message`` -- so a
    test states only the events it scripts and the outcome it asserts.
    """
    client = FakeCodexClient(events=events)
    adapter = make_codex_adapter(client, config=config, **adapter_kwargs)
    room_tools = tools if tools is not None else ToolSchemaFakeTools()

    await adapter.on_started("Codex Agent", "A coding agent")
    await send_bootstrap(adapter, tools=room_tools)
    return CodexTurn(adapter=adapter, client=client, tools=room_tools)


async def send_bootstrap(
    adapter: CodexAdapter,
    *,
    room_id: str = ROOM_ID,
    content: str = "hello",
    tools: FakeAgentTools | None = None,
    history: CodexSessionState | None = None,
) -> None:
    """Deliver a room's session-bootstrap message to ``adapter``."""
    await deliver_message(
        adapter,
        make_platform_message(room_id=room_id, content=content),
        tools if tools is not None else ToolSchemaFakeTools(),
        history or CodexSessionState(),
        participants_msg=None,
        contacts_msg=None,
        is_session_bootstrap=True,
        room_id=room_id,
    )


class CodexRoom:
    """A Codex room fed messages one at a time, as Band delivers them: each
    ``send`` gets its own tools and returns once the adapter hands the room
    back -- its turn done, or parked on a human decision."""

    def __init__(self, adapter: CodexAdapter, client: FakeCodexClient) -> None:
        self.adapter = adapter
        self.client = client
        self.deliveries: list[FakeAgentTools] = []

    @property
    def chat(self) -> list[str]:
        """Room messages, grouped by the delivery whose tools posted them."""
        return [
            message["content"]
            for tools in self.deliveries
            for message in tools.messages_sent
        ]

    @property
    def approval_token(self) -> str:
        """The most recently advertised approval token in this room."""
        return approval_tokens_from_chat(self.chat)[-1]

    @property
    def pending_approval_count(self) -> int:
        return self.adapter._approvals.open_count(ROOM_ID)

    @property
    def events_sent(self) -> list[dict[str, Any]]:
        return [event for tools in self.deliveries for event in tools.events_sent]

    @property
    def turn(self) -> asyncio.Task[None]:
        return self.adapter._turn_tasks[ROOM_ID].task

    async def send(self, content: str) -> None:
        self.deliveries.append(tools := ToolSchemaFakeTools())
        await deliver_event(
            self.adapter,
            agent_input(content, tools, is_session_bootstrap=len(self.deliveries) == 1),
        )

    async def settled(self) -> None:
        """Wait for a turn a human decision released to finish."""
        await await_released_turn(self.adapter, ROOM_ID)


def delegated_to(thread_id: str) -> RpcEvent:
    """The turn's collab item naming the sub-agent thread it spawned."""
    return event_notification(
        "item/completed",
        {
            "item": {
                "type": CodexItemType.COLLAB_AGENT_TOOL_CALL,
                "id": f"spawn-{thread_id}",
                "tool": "spawnAgent",
                "status": "completed",
                "receiverThreadIds": [thread_id],
            }
        },
    )


def started_sub_agent(thread_id: str) -> RpcEvent:
    """The item ``multi_agent_v2`` sends when the turn spawns a sub-agent."""
    return event_notification(
        "item/completed",
        {
            "item": {
                "type": CodexItemType.SUB_AGENT_ACTIVITY,
                "id": f"activity-{thread_id}",
                "kind": "started",
                "agentThreadId": thread_id,
            }
        },
    )


def asked_by_sub_agent(request_id: int, thread_id: str) -> RpcEvent:
    """An approval a sub-agent asks under its own thread and turn."""
    return event_request(
        request_id,
        CodexApprovalMethod.COMMAND_EXECUTION,
        {"threadId": thread_id, "turnId": f"{thread_id}-turn", "command": "make"},
    )


def asked_by_autonomous_turn() -> tuple[RpcEvent, RpcEvent]:
    """A Band tool call (41) and a command approval (42) from a native turn
    the room's thread started on its own, not from any Band turn."""
    autonomous = {"threadId": FIRST_THREAD_ID, "turnId": "autonomous"}
    return (
        event_request(
            41,
            DYNAMIC_TOOL_CALL_METHOD,
            {
                **autonomous,
                "callId": "c-41",
                "tool": BandTool.SEND_MESSAGE,
                "arguments": {"content": "unasked", "mentions": ["@a"]},
            },
        ),
        event_request(
            42, CodexApprovalMethod.COMMAND_EXECUTION, {**autonomous, "command": "x"}
        ),
    )


async def refusals_of_autonomous_turn(
    client: FakeCodexClient,
) -> tuple[bool, dict[str, Any]]:
    """Whether the tool call (41) succeeded, and the approval (42) answer."""
    return (await answer_to(client, 41))["success"], await answer_to(client, 42)


#: How Band answers a Codex approval request.
DECLINED = {"decision": "decline"}
ACCEPTED = {"decision": "accept"}

#: How a native turn no Band turn started is answered.
REFUSED_AUTONOMOUS_TURN = (False, DECLINED)


def answered_turn(turn_id: str = "turn-1") -> list[RpcEvent]:
    """A turn explicitly completed through a Band decline tool."""
    return [
        tool_call_request(1, BandTool.NO_REPLY),
        final_text("Done."),
        turn_completed(turn_id),
    ]


def parked_on_approval(*then: RpcEvent) -> tuple[RpcEvent, ...]:
    """A turn that asks the room to approve one command, then plays ``then``."""
    return (
        event_request(10, CodexApprovalMethod.COMMAND_EXECUTION, {"command": "a"}),
        *then,
    )


class CodexApprovalRoom:
    """One room's manual approvals on a started Codex adapter, observed
    through the room's chat: each ask runs as its own turn, and replies go
    through the room's approval commands."""

    def __init__(self, adapter: CodexAdapter) -> None:
        self.adapter = adapter
        self.tools = FakeAgentTools(participants=[ALICE])
        self.adapter._room_client(ROOM_ID)
        self.asks: list[asyncio.Task[ApprovalDecision]] = []

    @property
    def pending(self) -> DecisionRegistry[PendingApproval]:
        return self.adapter._approvals.pending(ROOM_ID)

    @property
    def approval_tokens(self) -> list[str]:
        """The answer tokens advertised by the room's approval prompts."""
        return approval_tokens_from_chat(
            [message["content"] for message in self.tools.messages_sent]
        )

    def ask(
        self, approval_id: str, *, request_id: int
    ) -> asyncio.Task[ApprovalDecision]:
        self.adapter._room_client(ROOM_ID)
        params = {"approvalId": approval_id, "command": "npm test"}
        self.asks.append(
            ask := asyncio.create_task(
                self._ask(
                    tools=self.tools,
                    audience=[{"id": "user-1", "name": "Alice"}],
                    room_id=ROOM_ID,
                    event=event_request(
                        request_id, CodexApprovalMethod.COMMAND_EXECUTION, params
                    ),
                    summary="npm test",
                    params=params,
                )
            )
        )
        return ask

    async def _ask(self, **kwargs: Any) -> ApprovalDecision:
        async with self.adapter._resolve_manual_approval(**kwargs) as decision:
            return decision

    @asynccontextmanager
    async def prompted(self, *, count: int = 1) -> AsyncIterator[None]:
        """Asks made inside the block have each been registered and their
        room prompt sent by the time it exits."""
        prefix = "Approval requested"
        before = sum(
            message["content"].startswith(prefix)
            for message in self.tools.messages_sent
        )
        prompts = [self.tools.hold_message(prefix) for _ in range(count)]
        yield
        for prompt in prompts:
            async with prompt:
                pass
        await self.tools.until_said(prefix, times=before + len(prompts))

    async def reply(self, command: CodexCommand, approval_id: str = "") -> str:
        """Send an approval command to the room; the room's answer."""
        await self.adapter._handle_approval_command(
            tools=self.tools,
            msg=make_platform_message(room_id=ROOM_ID),
            room_id=ROOM_ID,
            command=command,
            args=approval_id,
        )
        return self.tools.messages_sent[-1]["content"]


def requested_approval_token(tools: FakeAgentTools) -> str:
    """The token the room's approval prompt asks its user to answer."""
    return approval_tokens_from_chat(
        [message["content"] for message in tools.messages_sent]
    )[-1]


def approval_tokens_from_chat(chat: list[str]) -> list[str]:
    """The tokens advertised by approval commands in the chat."""
    command = re.compile(r"`/" + re.escape(CodexCommand.APPROVE) + r" ([^`]+)`")
    return [
        match.group(1)
        for message in chat
        if (match := command.search(message)) is not None
    ]


SKILL_ROOT = host_absolute_path("opt", "band", "skills")


REGISTER_SKILL_ROOT = (
    CodexRequestMethod.SKILLS_EXTRA_ROOTS_SET,
    {"extraRoots": [SKILL_ROOT]},
)


class StayQuietInput(BaseModel):
    """Say nothing this turn."""


async def answer_to(client: FakeCodexClient, request_id: int | str) -> dict[str, Any]:
    """The response the adapter sent ``request_id``, once it has."""
    await until(
        lambda: request_id in client.answers,
        failure=f"Request {request_id} was never answered",
    )
    return client.answers[request_id]


class SlowTurnStartClient(FakeCodexClient):
    """An app-server whose turn/start answer trails the turn's first events."""

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        retry_on_overload: bool = True,
    ) -> dict[str, Any]:
        result = await super().request(
            method, params, retry_on_overload=retry_on_overload
        )
        if method == CodexRequestMethod.TURN_START:
            await self.read_by_adapter()
        return result


class CompletesWhileRefusingClient(SlowTurnStartClient):
    """An app-server that completes its turn while the adapter answers a
    request no turn owns."""

    async def respond(self, request_id: int | str, result: dict[str, Any]) -> None:
        await super().respond(request_id, result)
        self.emit(turn_completed())
        await self.read_by_adapter()


class StopsReadingAfterTurnClient(SlowTurnStartClient):
    """An app-server that asks one more thing after its turn completes, then
    never reads the answer."""

    def _release_turn_events(self, turn_id: str) -> None:
        super()._release_turn_events(turn_id)
        self.emit(
            event_request(
                9,
                DYNAMIC_TOOL_CALL_METHOD,
                {"turnId": turn_id, "tool": BandTool.SEND_MESSAGE},
            )
        )

    async def respond(self, request_id: int | str, result: dict[str, Any]) -> None:
        await asyncio.Event().wait()


# The notice a client queues once its Codex process has exited.
PROCESS_EXIT_REASON = "Codex process exited unexpectedly"
PROCESS_EXITED = event_notification(TRANSPORT_CLOSED, {"reason": PROCESS_EXIT_REASON})


class ExitsWhileAskedClient(FakeCodexClient):
    """An app-server that exits while the room decides what it asked: an
    answer can no longer be written to it, as with a real exited child."""

    async def respond(self, request_id: int | str, result: dict[str, Any]) -> None:
        raise ConnectionResetError("Connection lost")


class RefusalFailsClient(FakeCodexClient):
    """An app-server that can no longer take an error answer."""

    async def respond_error(
        self,
        request_id: int | str,
        *,
        code: int,
        message: str,
        data: Any | None = None,
    ) -> None:
        raise ConnectionResetError("Connection lost")


#: Why a CountingCloseClient refuses to close.
CLOSE_FAILURE = "Codex process close failed"


class CountingCloseClient(FakeCodexClient):
    """Counts process starts and physical closes, optionally holding each
    close open or refusing it."""

    def __init__(
        self,
        *,
        events: list[RpcEvent],
        hold: bool = False,
        interrupt_error: Exception | None = None,
        turn_start_error: Exception | None = None,
        turn_start_error_once: bool = True,
    ) -> None:
        super().__init__(
            events=events,
            interrupt_error=interrupt_error,
            turn_start_error=turn_start_error,
            turn_start_error_once=turn_start_error_once,
        )
        self.starts = 0
        self.closes = 0
        self.refuse_close = False
        self.closing = asyncio.Event()
        self.finish_close = asyncio.Event()
        self.close_finished = asyncio.Event()
        if not hold:
            self.finish_close.set()

    async def initialize(self, **kwargs: Any) -> dict[str, Any]:
        self.starts += 1
        return await super().initialize(**kwargs)

    async def close(self) -> None:
        self.closes += 1
        self.closing.set()
        await self.finish_close.wait()
        if self.refuse_close:
            raise RuntimeError(CLOSE_FAILURE)
        await super().close()
        self.close_finished.set()


class HeldStartClient(CountingCloseClient):
    """An app-server whose initialize handshake waits until released."""

    def __init__(self, *, events: list[RpcEvent]) -> None:
        super().__init__(events=events)
        self.finish_start = asyncio.Event()

    async def initialize(self, **kwargs: Any) -> dict[str, Any]:
        await self.finish_start.wait()
        return await super().initialize(**kwargs)


class HeldTurnClient(CountingCloseClient):
    """An app-server whose turn/start waits until released."""

    def __init__(self, *, events: list[RpcEvent], hold: bool = False) -> None:
        super().__init__(events=events, hold=hold)
        self.turn_started = asyncio.Event()
        self.finish_turn = asyncio.Event()

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        retry_on_overload: bool = True,
    ) -> dict[str, Any]:
        if method == CodexRequestMethod.TURN_START:
            self.turn_started.set()
            await self.finish_turn.wait()
        return await super().request(
            method, params, retry_on_overload=retry_on_overload
        )


class UnansweredRequestClient(CountingCloseClient):
    """Hold one RPC until the test releases it or the connection closes."""

    def __init__(
        self,
        *,
        events: list[RpcEvent],
        held: CodexRequestMethod,
        settle_on_close: bool = False,
    ) -> None:
        super().__init__(events=events)
        self.held = held
        self.unanswered = Hold()
        self.unanswered_finished = asyncio.Event()
        self.unanswered_params: dict[str, Any] | None = None
        self._settle_on_close = settle_on_close

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        retry_on_overload: bool = True,
    ) -> dict[str, Any]:
        held = method == self.held and self.unanswered_params is None
        try:
            if held:
                self.unanswered_params = dict(params or {})
                await self.unanswered.wait()
                if self._settle_on_close and self.closed:
                    raise ConnectionError("Codex process closed during the request")
            return await super().request(
                method, params, retry_on_overload=retry_on_overload
            )
        finally:
            if held:
                self.unanswered_finished.set()

    async def close(self) -> None:
        await super().close()
        if self._settle_on_close and self.unanswered.reached.is_set():
            self.unanswered.released.set()
            await self.unanswered_finished.wait()


class CleaningTurnInput(BaseModel):
    """Run work whose cancellation needs asynchronous cleanup."""


class CleaningTurnClient(FakeCodexClient):
    """An app-server requesting a tool whose cancelled work needs cleanup."""

    def __init__(self) -> None:
        super().__init__(events=[tool_call_request(1, "cleaningturn")])
        self.started = asyncio.Event()
        self.cleaning = asyncio.Event()
        self.release = asyncio.Event()
        self.cleanups = 0

    async def run_tool(self, args: CleaningTurnInput) -> str:
        self.started.set()
        try:
            await asyncio.Future[None]()
        finally:
            self.cleaning.set()
            await self.release.wait()
            self.cleanups += 1
        raise AssertionError("The cancelled tool cannot finish")


@dataclass
class CleaningTurn:
    """A room whose cancelled turn is still running its worker cleanup."""

    room: CodexRoom
    client: CleaningTurnClient

    async def stop_twice(self) -> None:
        """Deliver two concurrent room STOP callbacks."""
        await asyncio.gather(
            *(
                self.room.adapter.on_interrupt(ROOM_ID, ControlMode.STOP)
                for _ in range(2)
            )
        )


#: The shutdown tests' room with a turn parked in turn/start, and a room
#: that tries to start while shutdown runs.
HELD_ROOM = "room-a"
NEW_ROOM = "room-b"
TRANSITION_TIMEOUT_S = 1.0


@dataclass
class TwoRooms:
    """A started adapter whose held room has a turn parked in turn/start."""

    adapter: CodexAdapter
    held: HeldTurnClient
    new: CountingCloseClient
    held_turn: asyncio.Task[None]

    async def finish(self) -> None:
        self.held.finish_turn.set()
        self.held.finish_close.set()
        await asyncio.gather(self.held_turn, return_exceptions=True)


async def refused(attempt: Awaitable[None]) -> bool:
    """Whether ``attempt`` was refused as not-accepted input."""
    try:
        await attempt
    except InputNotAccepted:
        return True
    return False


# Adapters run their turns on the loop that started them, so setup, the test
# and teardown share the test's own loop.
@pytest_asyncio.fixture(loop_scope="function")
async def codex_room() -> AsyncIterator[Callable[..., Awaitable[CodexRoom]]]:
    """Open a room on a started manual-approval Codex adapter whose server
    plays ``events``; every room is cleaned up at the end."""
    rooms: list[CodexRoom] = []

    async def open_room(
        *events: RpcEvent, client: FakeCodexClient | None = None, **config: Any
    ) -> CodexRoom:
        client = client or FakeCodexClient(events=list(events))
        adapter = make_codex_adapter(
            client, config=CodexAdapterConfig(**{"approval_mode": "manual", **config})
        )
        await adapter.on_started("Agent", "A coding agent")
        rooms.append(room := CodexRoom(adapter, client))
        return room

    yield open_room
    for room in rooms:
        await room.adapter.on_cleanup(ROOM_ID)


async def disposed(residency: RetainedRoom) -> None:
    """Wait until an owned disposal that outlived its caller has finished."""
    await until(
        lambda: residency.snapshot.state == Residency.CLOSED,
        failure="The room's disposal never finished",
    )
