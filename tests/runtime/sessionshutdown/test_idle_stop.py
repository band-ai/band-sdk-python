"""``stop()`` cancels an idle room at once and is safe to repeat."""

from __future__ import annotations

import asyncio

import pytest


class TestInstantShutdown:
    """Tests for instant cancellation without timeout waiting."""

    @pytest.mark.asyncio
    async def test_stop_returns_quickly_when_idle(self, ctx):
        """stop() should return quickly even when waiting on empty queue."""
        await ctx.start()

        # Give loop time to reach queue.get()
        await asyncio.sleep(0.01)

        # Stop should be instant (no 60-second timeout)
        start = asyncio.get_running_loop().time()
        await ctx.stop()
        elapsed = asyncio.get_running_loop().time() - start

        # Should complete in well under 1 second
        assert elapsed < 0.5, f"stop() took {elapsed}s - should be instant"

    @pytest.mark.asyncio
    async def test_stop_is_idempotent(self, ctx):
        """Multiple stop() calls should be safe."""
        await ctx.start()
        await ctx.stop()
        await ctx.stop()  # Should not raise
        await ctx.stop()  # Should not raise

        assert ctx.is_running is False

    @pytest.mark.asyncio
    async def test_stop_before_start_is_safe(self, ctx):
        """stop() without start() should be safe."""
        await ctx.stop()  # Should not raise
        assert ctx.is_running is False
