"""Fixtures every runtime test shares."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.activitysupport import install_activity_support
from tests.runtime.helpers import AGENT_ID
from tests.support.links import mirror_settlement_results
from tests.support.restdoubles import make_participant_mock


@pytest.fixture(autouse=True)
def pinned_periodic_wake(periodic_wake_after_the_full_interval: None) -> None:
    """Every runtime test runs rooms with the pinned first periodic resync."""


@pytest.fixture
def link(mock_rest_client: MagicMock) -> MagicMock:
    link = MagicMock()
    link.agent_id = AGENT_ID
    link.rest = mock_rest_client
    link.rest.agent_api_participants.list_agent_chat_participants = AsyncMock(
        return_value=MagicMock(
            data=[make_participant_mock("user-1", "User One", "User")]
        )
    )
    link.mark_processing = AsyncMock(return_value=True)
    link.mark_processed = AsyncMock(return_value=True)
    link.mark_failed = AsyncMock(return_value=True)
    mirror_settlement_results(link)
    link.get_next_message = AsyncMock(return_value=None)
    link.get_stale_processing_messages = AsyncMock(return_value=[])
    link.report_activity = AsyncMock(return_value=True)
    return link


@pytest.fixture(autouse=True)
def runtime_activity_support(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every runtime test on a platform that already advertised detail."""
    install_activity_support(monkeypatch, learned=True)
