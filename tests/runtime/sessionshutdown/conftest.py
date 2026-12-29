"""A room execution over a mocked link, stopped by the tests."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from band.runtime.execution import ExecutionContext


@pytest.fixture
def mock_link() -> MagicMock:
    """Create mock BandLink."""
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
    link.get_next_message = AsyncMock(return_value=None)
    link.mark_processed = AsyncMock()
    link.mark_failed = AsyncMock()
    return link


@pytest.fixture
def ctx(mock_link: MagicMock) -> ExecutionContext:
    """Create ExecutionContext with mocked dependencies."""

    async def handler(ctx, event):
        pass

    return ExecutionContext(
        room_id="room-123",
        link=mock_link,
        on_execute=handler,
    )
