"""Fixtures every platform test shares."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import MagicMock, create_autospec

import pytest

from band.client.streaming import WebSocketClient
from band.platform.link import BandLink
from tests.platform.kit import AllTopicsJoined


@pytest.fixture
def link() -> BandLink:
    """An unconnected BandLink, for driving its handlers directly."""
    return BandLink(
        agent_id="agent-123", api_key="k", ws_url="wss://x/ws", rest_url="https://x"
    )


@pytest.fixture
def mock_ws_client():
    """Autospecced WebSocketClient for testing BandLink.

    ``spec=WebSocketClient`` (via ``create_autospec``) so a rename/removal of
    a real method surfaces as a test failure here, instead of the mock
    silently auto-fabricating whatever attribute BandLink happens to call.
    """
    ws = create_autospec(WebSocketClient, instance=True)

    # Async context manager support
    ws.__aenter__.return_value = ws
    ws.__aexit__.return_value = None

    # Documented "nothing failed to rejoin" default -- an unconfigured
    # autospec call would otherwise return a bare (truthy) MagicMock, and
    # `topic in <MagicMock>` raises TypeError rather than reading as
    # "topic present" -- _detect_room_rejoin_failures/
    # _detect_agent_topic_rejoin_failures need a real container.
    ws.joined_topics.return_value = AllTopicsJoined()

    ws.last_disconnect_reason = None

    return ws


@pytest.fixture
def accepted_lifecycle_response() -> MagicMock:
    return MagicMock(status_code=200, data=MagicMock(data=object()))


@pytest.fixture
def room_event_handlers() -> dict[str, Callable[[Any], Awaitable[None]]]:
    received: asyncio.Queue[Any] = asyncio.Queue()
    return {
        "on_message_created": received.put,
        "on_participant_added": received.put,
        "on_participant_removed": received.put,
        "on_room_deleted": received.put,
    }


@pytest.fixture
def contact_event_handlers() -> dict[str, Callable[[Any], Awaitable[None]]]:
    received: asyncio.Queue[Any] = asyncio.Queue()
    return {
        "on_contact_request_received": received.put,
        "on_contact_request_updated": received.put,
        "on_contact_added": received.put,
        "on_contact_removed": received.put,
    }
