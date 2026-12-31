from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from band.runtime.execution import ExecutionContext
from band.runtime.sessionconfig import SessionConfig
from tests.support.links import mirror_settlement_results


@pytest.fixture
def mock_link():
    """Create mock BandLink with all required async endpoints."""
    link = MagicMock()
    link.rest = MagicMock()
    link.rest.agent_api_participants = MagicMock()
    link.rest.agent_api_context = MagicMock()
    link.rest.agent_api_participants.list_agent_chat_participants = AsyncMock(
        return_value=MagicMock(data=[])
    )
    link.rest.agent_api_context.get_agent_chat_context = AsyncMock(
        return_value=MagicMock(data=[])
    )
    link.get_next_message = AsyncMock(return_value=None)
    link.mark_processed = AsyncMock()
    link.mark_failed = AsyncMock()
    link.get_stale_processing_messages = AsyncMock(return_value=[])
    return mirror_settlement_results(link)


@pytest.fixture
def ctx(mock_link: MagicMock) -> ExecutionContext:
    """An idle room; ``_handler_mock`` records what it delivers."""
    handler = AsyncMock()
    ctx = ExecutionContext(
        room_id="room-123",
        link=mock_link,
        on_execute=handler,
        config=SessionConfig(enable_context_hydration=False),
    )
    ctx._handler_mock = handler
    return ctx


@pytest.fixture
def running_ctx(ctx: ExecutionContext) -> ExecutionContext:
    """The room as its processing loop sees it, without the loop."""
    ctx._is_running = True
    return ctx
