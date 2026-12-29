from __future__ import annotations

import pytest

from band.runtime.execution.scheduler import ResyncOutcome
from tests.runtime.sessionsync.kit import (
    make_message,
)


class TestCrashRecovery:
    """Unfinished messages recover through authoritative /next selection."""

    @pytest.mark.asyncio
    async def test_recovers_single_stale_message(self, running_ctx, mock_link):
        """Should process a single stale message from crash recovery."""
        stale_msg = make_message("stale-001")
        mock_link.get_next_message.side_effect = [stale_msg, None]

        assert await running_ctx.scheduler.run_pass(recovery=True) is ResyncOutcome.WORK

        # Handler should be called once for the stale message
        assert running_ctx._handler_mock.call_count == 1

    @pytest.mark.asyncio
    async def test_recovers_multiple_stale_messages(self, running_ctx, mock_link):
        """Should process all stale messages in order."""
        stale_msgs = [
            make_message("stale-001"),
            make_message("stale-002"),
            make_message("stale-003"),
        ]
        mock_link.get_next_message.side_effect = [*stale_msgs, None]

        assert await running_ctx.scheduler.run_pass(recovery=True) is ResyncOutcome.WORK

        assert running_ctx._handler_mock.call_count == 3

    @pytest.mark.asyncio
    async def test_no_stale_messages_is_noop(self, running_ctx, mock_link):
        """Should do nothing when no stale messages exist."""
        mock_link.get_next_message.return_value = None

        assert (
            await running_ctx.scheduler.run_pass(recovery=True) is ResyncOutcome.EMPTY
        )

        running_ctx._handler_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_next_gate_does_not_fall_back_to_processing_list(
        self, running_ctx, mock_link
    ):
        """An empty /next never dispatches unfinished work from a listing."""
        mock_link.get_next_message.return_value = None
        mock_link.get_stale_processing_messages.return_value = [
            make_message("unfinished")
        ]

        await running_ctx.scheduler.run_pass(recovery=True)

        running_ctx._handler_mock.assert_not_awaited()
        mock_link.get_stale_processing_messages.assert_not_awaited()
        mock_link.get_next_message.assert_awaited_once()
