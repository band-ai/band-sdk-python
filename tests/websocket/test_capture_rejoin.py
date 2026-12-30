"""A room rejoin can lose the terminal delivery frame."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from band.client.streaming import (
    DeliveryStatus,
    MessageCreatedPayload,
    RoomReadiness,
    WebSocketClient,
)
from band.client.streaming.client import WireEvent
from band.testing import fake_phoenix_server
from tests.e2e.baseline.toolkit.capture import ReplyCapture, reply_capture
from tests.e2e.baseline.toolkit.user_ops import UserOps
from tests.e2e.baseline.toolkit.ws import TrackingWebSocketClient
from tests.platform.recovery.kit import ROOM_ID, ROOM_TOPIC
from tests.runtime.helpers import page, rest_client_over
from tests.sessionpolicies import millisecond_backoff
from tests.websocket.client.kit import VALID_MESSAGE_CREATED_PAYLOAD

AGENT = "agent-1"
MSG = VALID_MESSAGE_CREATED_PAYLOAD["id"]


def delivery(status: DeliveryStatus) -> dict:
    return {
        **VALID_MESSAGE_CREATED_PAYLOAD,
        "metadata": {"delivery_status": {AGENT: {"status": status.value}}},
    }


def reply() -> dict:
    return {
        **VALID_MESSAGE_CREATED_PAYLOAD,
        "id": "reply",
        "sender_type": "Agent",
        "sender_id": AGENT,
    }


def messages(status: DeliveryStatus) -> Callable[[httpx.Request], httpx.Response]:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"/api/v1/me/chats/{ROOM_ID}/messages"
        return page([delivery(status)])

    return respond


class TestCaptureRejoin:
    async def test_missed_completion_recovers_without_inventing_frames(self) -> None:
        async with (
            fake_phoenix_server() as server,
            WebSocketClient(
                server.url, "test-key", session_policy=millisecond_backoff()
            ) as client,
            TrackingWebSocketClient(client) as ws,
            rest_client_over(messages(DeliveryStatus.PROCESSED)) as rest,
            reply_capture(ws, ROOM_ID, user_ops=UserOps(rest), deadline_s=5) as capture,
        ):
            await server.push(
                ROOM_TOPIC,
                WireEvent.MESSAGE_UPDATED,
                delivery(DeliveryStatus.PROCESSING),
            )
            await capture.wait_for_delivery(
                MSG, AGENT, until={DeliveryStatus.PROCESSING}
            )
            await server.abort_connection()
            await capture.wait_for_processed(MSG, AGENT)
            assert capture.delivery_history(MSG, AGENT) == [DeliveryStatus.PROCESSING]
            assert capture.delivery_status(MSG, AGENT) is DeliveryStatus.PROCESSING

            await server.push(
                ROOM_TOPIC,
                WireEvent.MESSAGE_CREATED,
                reply(),
            )
            replies = await capture.wait_for_reply(MSG, AGENT)
            assert [message.id for message in replies] == ["reply"]

    @pytest.mark.looptime
    async def test_recovered_completion_still_requires_a_new_reply(self) -> None:
        async with rest_client_over(messages(DeliveryStatus.PROCESSED)) as rest:
            capture = ReplyCapture(ROOM_ID, user_ops=UserOps(rest))
            capture._on_message(MessageCreatedPayload(**reply()))
            cursor = capture.messages.snapshot()
            capture._on_ready(RoomReadiness(ROOM_ID, generation=2))
            with pytest.raises(TimeoutError, match="but captured no reply"):
                await capture.wait_for_reply(MSG, AGENT, since=cursor)

    @pytest.mark.looptime
    async def test_rejoin_with_unfinished_delivery_still_times_out(self) -> None:
        async with rest_client_over(messages(DeliveryStatus.PROCESSING)) as rest:
            capture = ReplyCapture(ROOM_ID, user_ops=UserOps(rest))
            capture._on_ready(RoomReadiness(ROOM_ID, generation=2))
            with pytest.raises(TimeoutError, match="did not process"):
                await capture.wait_for_processed(MSG, AGENT)

    @pytest.mark.looptime
    async def test_live_completion_interrupts_a_stalled_snapshot(self) -> None:
        reading = asyncio.Event()
        cancelled = asyncio.Event()

        async def stalled(request: httpx.Request) -> httpx.Response:
            reading.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            raise AssertionError("unreachable")

        async with rest_client_over(stalled) as rest, asyncio.TaskGroup() as tasks:
            capture = ReplyCapture(ROOM_ID, user_ops=UserOps(rest))
            capture._on_ready(RoomReadiness(ROOM_ID, generation=2))
            waiter = tasks.create_task(
                capture.wait_for_processed(MSG, AGENT, deadline_s=1)
            )
            await reading.wait()
            capture._on_message_updated(
                MessageCreatedPayload(**delivery(DeliveryStatus.PROCESSED))
            )
            await waiter
            assert cancelled.is_set()
            assert capture.delivery_history(MSG, AGENT) == [DeliveryStatus.PROCESSED]
