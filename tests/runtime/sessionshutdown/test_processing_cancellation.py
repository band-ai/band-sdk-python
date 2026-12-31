"""``stop()`` cancels a room whose handler is running."""

from __future__ import annotations

import asyncio

import pytest

from band.runtime.execution import ExecutionContext
from band.runtime.sessionconfig import SessionConfig
from tests.support.events import make_message_event


class TestCancellationDuringProcessing:
    """Tests for cancellation during event processing."""

    @pytest.fixture
    def ctx_with_slow_handler(self, mock_link):
        """Create ExecutionContext with slow handler."""

        async def slow_handler(ctx, event):
            await asyncio.sleep(10)  # Would take 10 seconds

        return ExecutionContext(
            room_id="room-123",
            link=mock_link,
            on_execute=slow_handler,
            config=SessionConfig(enable_context_hydration=False),
        )

    @pytest.mark.asyncio
    async def test_stop_cancels_processing(self, ctx_with_slow_handler):
        """stop() should cancel event processing."""
        ctx = ctx_with_slow_handler
        await ctx.start()

        # Wait for sync to complete
        await asyncio.sleep(0.05)

        # Enqueue an event to trigger processing
        event = make_message_event(room_id="room-123", msg_id="msg-001")
        await ctx.on_event(event)

        # Give time to start processing
        await asyncio.sleep(0.05)

        # Stop should cancel processing
        start = asyncio.get_running_loop().time()
        await ctx.stop()
        elapsed = asyncio.get_running_loop().time() - start

        # Should complete quickly (not wait 10 seconds for handler)
        assert elapsed < 1.0, f"stop() took {elapsed}s - should cancel processing"
