"""Stopping and resuming a room."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from band.runtime.execution import ExecutionContext
from band.runtime.execution.delivery import TurnOutcome
from band.runtime.execution.scheduler import ResyncOutcome
from tests.runtime.executioninterrupt.kit import auxiliary_context, backlog_message
from tests.runtime.helpers import LifecyclePlatform, rest_client_over
from tests.runtime.scheduler.driver import attempt_delivery
from tests.support.blockinghandler import BlockingHandler
from tests.support.events import make_message_event


class TestStopRoomResumeRoom:
    async def test_stop_room_sets_flag_and_interrupts(self, mock_link):
        """stop_room aborts the in-flight cycle and sets the local _stopped flag."""
        handler = BlockingHandler()
        ctx = ExecutionContext("room-123", mock_link, handler, agent_id="agent-123")
        proc = asyncio.create_task(
            attempt_delivery(ctx, make_message_event(msg_id="x"))
        )
        await handler.started.wait()

        ctx.stop_room()
        result = await proc

        assert ctx._stopped is True
        assert result is TurnOutcome.PAUSED
        mock_link.mark_processed.assert_not_awaited()

    async def test_stopped_room_skips_new_message(self):
        """A WS trigger arriving while stopped is left actionable (never claimed
        or marked), not processed."""
        peer = LifecyclePlatform()
        peer.add_message("while-stopped")
        handler = BlockingHandler(block=False)
        async with rest_client_over(peer.answer) as rest:
            ctx = auxiliary_context(rest, handler)
            ctx.stop_room()
            result = await attempt_delivery(ctx, peer.event("while-stopped"))

        assert result is TurnOutcome.PAUSED
        assert handler.invoked == []
        assert peer.requested_marks == []
        assert [message["id"] for message in peer.messages] == ["while-stopped"]

    async def test_resume_room_clears_flag_and_requests_resync(self, mock_link):
        """play clears _stopped and enqueues a resync sentinel (the /next
        rehydration catch-up)."""
        ctx = ExecutionContext("room-123", mock_link, AsyncMock(), agent_id="agent-123")
        ctx._stopped = True

        await ctx.resume_room()

        assert ctx._stopped is False
        # A resync sentinel was enqueued (request_resync) for the loop to catch up.
        assert ctx.queue.qsize() == 1

    async def test_stopped_sync_does_not_use_processing_list(self, mock_link):
        """A stopped /next response does not fall back to an ungated list."""
        mock_link.get_stale_processing_messages = AsyncMock(
            return_value=[backlog_message("stuck-in-processing")]
        )
        handler = BlockingHandler(block=False)
        ctx = ExecutionContext("room-123", mock_link, handler, agent_id="agent-123")
        ctx._stopped = True

        ok = await ctx.scheduler.run_pass(recovery=True)

        assert ok is ResyncOutcome.STOPPED
        assert handler.invoked == []  # adapter not invoked while stopped
        mock_link.get_stale_processing_messages.assert_not_awaited()

    async def test_resume_replays_and_responds(self, mock_link):
        """After play, the loop catches up via /next and the adapter runs for
        the replayed backlog message."""
        # Backlog has one message waiting (the one left actionable while stopped).
        replayed = backlog_message("replayed-1")
        calls = {"n": 0}

        async def get_next(room_id):
            calls["n"] += 1
            return replayed if calls["n"] == 1 else None

        mock_link.get_next_message = AsyncMock(side_effect=get_next)
        handler = BlockingHandler(block=False)
        ctx = ExecutionContext("room-123", mock_link, handler, agent_id="agent-123")
        # Simulate: was stopped, now resuming.
        ctx._stopped = False
        ok = await ctx.scheduler.run_pass(recovery=True)

        assert ok is ResyncOutcome.WORK
        assert handler.completed == ["replayed-1"]

    async def test_stop_does_not_poison_retry_budget(self, mock_link):
        """A cycle aborted by stop must not count against the message's retry
        budget — at the real default of one retry, the replayed backlog
        message (delivered again via /next after play) must still reach the
        handler instead of immediately landing in permanently_failed."""
        # First attempt hangs (gets stopped); the redelivered replay completes.
        handler = BlockingHandler(block=1)

        # Real default (SessionConfig().max_message_retries == 1) — no
        # generous override, so a poisoned attempt count would trip this.
        ctx = ExecutionContext("room-123", mock_link, handler, agent_id="agent-123")

        proc = asyncio.create_task(
            attempt_delivery(ctx, make_message_event(msg_id="p1"))
        )
        await handler.started.wait()
        ctx.stop_room()
        assert await proc is TurnOutcome.PAUSED
        mock_link.mark_processed.assert_not_awaited()

        # Resume, then the platform replays the still-"processing" message via
        # /next — same message id, now delivered through the backlog path.
        handler.started.clear()
        await ctx.resume_room()
        result = await attempt_delivery(ctx, backlog_message("p1"))

        assert result is TurnOutcome.ADVANCED
        assert handler.completed == ["p1"]  # handler actually ran this time
        assert not ctx._retry_tracker.is_permanently_failed("p1")
