"""Shared runners, events and forwarders for the bridge tests."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from enum import StrEnum
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from bridge_core.bridge import AgentRunner
from bridge_core.config import (
    AgentConfig,
    HTTPTarget,
    ReconnectConfig,
)
from bridge_core.forwarder import Forwarder

from band.client.streaming import AgentControlPayload
from band.platform.event import (
    MessageEvent,
    ParticipantAddedEvent,
    RoomAddedEvent,
    RoomRemovedEvent,
)
from band.runtime.messages import PlatformMessage


class FakeForwarder:
    """Records all forward() calls; for use in tests."""

    def __init__(self) -> None:
        self.forwarded: list[dict[str, Any]] = []
        self.closed = False
        self.forward_side_effect: Exception | None = None

    async def forward(self, payload: dict[str, Any]) -> None:
        if self.forward_side_effect is not None:
            raise self.forward_side_effect
        self.forwarded.append(payload)

    async def close(self) -> None:
        self.closed = True


def make_http_agent(
    agent_id: str = "agent-1",
    api_key: str = "key-1",
    url: str = "https://example.com/invocations",
) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        api_key=api_key,
        target=HTTPTarget(url=url),
    )


def make_link_mock() -> MagicMock:
    """Build a MagicMock BandLink with all async methods stubbed.

    Used by tests that construct a BandBridge or AgentRunner without
    a real WS connection.
    """
    link = MagicMock()
    link.connect = AsyncMock()
    link.disconnect = AsyncMock()
    link.subscribe_room = AsyncMock()
    link.unsubscribe_room = AsyncMock()
    link.subscribe_agent_rooms = AsyncMock()
    link.get_next_message = AsyncMock(return_value=None)
    link.is_connected = True
    link.rest = MagicMock()
    link.rest.agent_api_chats.list_agent_chats = AsyncMock(
        return_value=MagicMock(data=None)
    )
    return link


def make_message_event(
    message_id: str = "m1",
    room_id: str = "r1",
    sender_id: str = "sender",
    content: str = "hello",
) -> MessageEvent:
    payload = MagicMock()
    payload.id = message_id
    payload.content = content
    payload.sender_id = sender_id
    payload.model_dump = MagicMock(
        return_value={"id": message_id, "content": content, "sender_id": sender_id}
    )
    return MessageEvent(
        type="message_created",
        room_id=room_id,
        payload=payload,
        raw={"event": "message_created", "id": message_id},
    )


def make_room_added_event(room_id: str = "r1") -> RoomAddedEvent:
    payload = MagicMock()
    payload.model_dump = MagicMock(return_value={"id": room_id})
    return RoomAddedEvent(
        type="room_added",
        room_id=room_id,
        payload=payload,
        raw={"event": "room_added"},
    )


def make_room_removed_event(room_id: str = "r1") -> RoomRemovedEvent:
    payload = MagicMock()
    payload.model_dump = MagicMock(return_value={"id": room_id})
    return RoomRemovedEvent(
        type="room_removed",
        room_id=room_id,
        payload=payload,
        raw={"event": "room_removed"},
    )


def make_participant_added_event(
    room_id: str = "r1", participant_id: str = "p1"
) -> ParticipantAddedEvent:
    payload = MagicMock()
    payload.id = participant_id
    payload.model_dump = MagicMock(return_value={"id": participant_id})
    return ParticipantAddedEvent(
        type="participant_added",
        room_id=room_id,
        payload=payload,
        raw={"event": "participant_added"},
    )


AGENT_ID = "agent-1"


def build_runner(
    *,
    agent_id: str = AGENT_ID,
    forwarder: Forwarder | None = None,
    link: MagicMock | None = None,
    shutdown_event: asyncio.Event | None = None,
    messages_only: bool = False,
    max_concurrent_forwards: int = 32,
) -> tuple[AgentRunner, FakeForwarder, MagicMock]:
    fwd = forwarder if forwarder is not None else FakeForwarder()
    lnk = link if link is not None else make_link_mock()
    runner = AgentRunner(
        agent_config=make_http_agent(agent_id=agent_id).model_copy(
            update={"messages_only": messages_only}
        ),
        ws_url="wss://test",
        rest_url="https://test",
        forwarder=fwd,
        reconnect=ReconnectConfig(),
        shutdown_event=shutdown_event or asyncio.Event(),
        link=lnk,
        max_concurrent_forwards=max_concurrent_forwards,
    )
    return runner, fwd, lnk  # type: ignore[return-value]


def make_platform_message(
    message_id: str = "m1",
    room_id: str = "r1",
    sender_id: str = "sender",
    content: str = "hello",
) -> PlatformMessage:
    return PlatformMessage(
        id=message_id,
        room_id=room_id,
        content=content,
        sender_id=sender_id,
        sender_type="User",
        sender_name="Someone",
        message_type="user",
        metadata={},
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def rehydrating_runner(
    forwarder: Forwarder, *backlog: PlatformMessage
) -> tuple[AgentRunner, MagicMock]:
    """A runner whose rooms each hold one backlog message for ``/next``."""
    runner, _, link = build_runner(forwarder=forwarder)
    link.rest.agent_api_chats.list_agent_chats = AsyncMock(
        return_value=MagicMock(data=[SimpleNamespace(id=m.room_id) for m in backlog])
    )
    link.get_next_message.side_effect = list(backlog)
    link.__anext__ = AsyncMock(side_effect=StopAsyncIteration())
    return runner, link


def control_signal(
    mode: str, *, scope: str, room_id: str | None, **kw: Any
) -> AgentControlPayload:
    return AgentControlPayload(
        mode=mode, scope=scope, agent_id="agent-1", room_id=room_id, **kw
    )


class HangingForwarder:
    """Hangs on the first forward() until cancelled; forwards normally after.

    ``started`` lets a test wait until the forward call has actually begun
    before issuing a control signal, avoiding a race between task creation
    and the signal arriving before there's anything in flight to cancel.
    """

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.hang = True
        self.forwarded: list[dict[str, Any]] = []

    async def forward(self, payload: dict[str, Any]) -> None:
        if self.hang:
            self.started.set()
            await asyncio.Event().wait()
        self.forwarded.append(payload)

    async def close(self) -> None:
        return


class MultiRoomHangingForwarder:
    """Hangs forever, independently, for each of a fixed set of rooms, and
    forwards any other room's payload at once."""

    def __init__(self, rooms: list[str]) -> None:
        self.started: dict[str, asyncio.Event] = {r: asyncio.Event() for r in rooms}
        self.forwarded: list[dict[str, Any]] = []

    async def forward(self, payload: dict[str, Any]) -> None:
        room_id = payload.get("room_id")
        if room_id in self.started:
            self.started[room_id].set()
            await asyncio.Event().wait()
        self.forwarded.append(payload)

    async def close(self) -> None:
        return


async def await_cancelled(task: asyncio.Task[None]) -> None:
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def drain_control_tasks(runner: Any) -> None:
    """Await the background tasks a ``play`` signal spawns (it's fire-and-forget
    off the receive path, so tests must let the nudges finish before asserting).
    """
    tasks = tuple(runner._control_tasks)
    if tasks:
        await asyncio.gather(*tasks)


class Mark(StrEnum):
    """Ordering tags a gated forward records."""

    START = "start"
    END = "end"


class GatedForwarder:
    """Hold selected forwards, optionally through cancellation cleanup, and record ordering."""

    def __init__(
        self, held: tuple[str, ...], *, held_cleanup: tuple[str, ...] = ()
    ) -> None:
        self.started = {key: asyncio.Event() for key in held}
        self.release = {key: asyncio.Event() for key in held}
        self.settling = {key: asyncio.Event() for key in held_cleanup}
        self.release_cleanup = {key: asyncio.Event() for key in held_cleanup}
        self.events: list[tuple[str, str]] = []

    async def forward(self, payload: dict[str, Any]) -> None:
        key = payload["payload"]["id"]
        self.events.append((Mark.START, key))
        if key in self.started:
            self.started[key].set()
            try:
                await self.release[key].wait()
            finally:
                if key in self.settling:
                    self.settling[key].set()
                    await self.release_cleanup[key].wait()
        self.events.append((Mark.END, key))

    async def close(self) -> None:
        return


async def accept_event(
    runner: AgentRunner, event: object, accepted: asyncio.Event
) -> None:
    """Signal entry; the runner registers before its first suspension."""
    accepted.set()
    await runner._safe_handle_event(event)


def retained_rooms(runner: AgentRunner) -> frozenset[str | None]:
    return runner._forwards.active_rooms()
