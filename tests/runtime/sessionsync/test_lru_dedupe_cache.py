from __future__ import annotations

import pytest

from tests.runtime.scheduler.driver import attempt_delivery
from tests.support.events import make_message_event


class TestLruDedupeCache:
    """Tests for LRU dedupe cache in _process_event()."""

    @pytest.mark.asyncio
    async def test_processed_event_added_to_cache(self, ctx):
        """Processed message events should be added to LRU cache."""
        event = make_message_event(msg_id="msg-001")

        await attempt_delivery(ctx, event)

        assert "msg-001" in ctx.claims.completed_ids(ctx.room_id)

    @pytest.mark.asyncio
    async def test_duplicate_event_skipped(self, ctx):
        """Duplicate message events should be skipped."""
        event = make_message_event(msg_id="msg-001")

        # Process first time
        await attempt_delivery(ctx, event)
        assert ctx._handler_mock.call_count == 1

        # Process same event again - should be skipped
        await attempt_delivery(ctx, event)
        assert ctx._handler_mock.call_count == 1  # Still 1

    @pytest.mark.asyncio
    async def test_lru_cache_evicts_oldest(self, ctx):
        """LRU cache should evict oldest entries when full."""
        limit = ctx.claims.max_completed

        for i in range(limit):
            event = make_message_event(msg_id=f"msg-{i:03d}")
            await attempt_delivery(ctx, event)

        assert len(ctx.claims.completed_ids(ctx.room_id)) == limit
        assert "msg-000" in ctx.claims.completed_ids(ctx.room_id)

        event_overflow = make_message_event(msg_id=f"msg-{limit:03d}")
        await attempt_delivery(ctx, event_overflow)

        assert len(ctx.claims.completed_ids(ctx.room_id)) == limit
        assert "msg-000" not in ctx.claims.completed_ids(ctx.room_id)
        assert f"msg-{limit:03d}" in ctx.claims.completed_ids(ctx.room_id)

    @pytest.mark.asyncio
    async def test_duplicate_refreshes_lru_position(self, ctx):
        """Accessing duplicate should refresh its LRU position."""
        limit = ctx.claims.max_completed

        for i in range(limit):
            event = make_message_event(msg_id=f"msg-{i:03d}")
            await attempt_delivery(ctx, event)

        event0_dup = make_message_event(msg_id="msg-000")
        await attempt_delivery(ctx, event0_dup)

        event_overflow = make_message_event(msg_id=f"msg-{limit:03d}")
        await attempt_delivery(ctx, event_overflow)

        assert "msg-000" in ctx.claims.completed_ids(ctx.room_id)
        assert "msg-001" not in ctx.claims.completed_ids(ctx.room_id)
