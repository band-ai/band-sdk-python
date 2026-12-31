"""``stop()`` cancels a room still catching up."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from band.runtime.execution import ExecutionContext


class TestCancellationDuringSync:
    """Tests for cancellation during synchronization phase."""

    @pytest.fixture
    def mock_link_slow_sync(self):
        """Create mock BandLink with slow /next that can be cancelled."""
        link = MagicMock()
        link.rest = MagicMock()
        link.rest.agent_api_participants = MagicMock()
        link.rest.agent_api_participants.list_agent_chat_participants = AsyncMock(
            return_value=MagicMock(data=[])
        )
        link.rest.agent_api_context = MagicMock()
        link.rest.agent_api_context.get_agent_chat_context = AsyncMock(
            return_value=MagicMock(data=[])
        )

        # Simulate slow /next API that can be cancelled
        async def slow_get_next(room_id):
            await asyncio.sleep(10)  # Would take 10 seconds if not cancelled

        link.get_next_message = slow_get_next
        link.mark_processed = AsyncMock()
        link.mark_failed = AsyncMock()
        return link

    @pytest.fixture
    def slow_sync_ctx(self, mock_link_slow_sync):
        """Create ExecutionContext with slow sync."""

        async def handler(ctx, event):
            pass

        return ExecutionContext(
            room_id="room-123",
            link=mock_link_slow_sync,
            on_execute=handler,
        )

    @pytest.mark.asyncio
    async def test_stop_cancels_sync_immediately(self, slow_sync_ctx):
        """stop() should cancel sync phase immediately."""
        await slow_sync_ctx.start()

        # Give time to enter sync
        await asyncio.sleep(0.01)

        # Stop should be instant despite slow sync
        start = asyncio.get_running_loop().time()
        await slow_sync_ctx.stop()
        elapsed = asyncio.get_running_loop().time() - start

        # Should complete in well under 1 second (not 10 seconds)
        assert elapsed < 0.5, f"stop() took {elapsed}s - sync should be cancelled"
