"""``is_running`` reflects the room task's state."""

from __future__ import annotations

import pytest


class TestIsRunningProperty:
    """Tests for is_running property reflecting task state."""

    def test_is_running_false_before_start(self, ctx):
        """is_running should be False before start()."""
        assert ctx.is_running is False

    @pytest.mark.asyncio
    async def test_is_running_true_after_start(self, ctx):
        """is_running should be True after start()."""
        await ctx.start()
        try:
            assert ctx.is_running is True
        finally:
            await ctx.stop()

    @pytest.mark.asyncio
    async def test_is_running_false_after_stop(self, ctx):
        """is_running should be False after stop()."""
        await ctx.start()
        await ctx.stop()
        assert ctx.is_running is False
