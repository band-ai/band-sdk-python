"""The scripted room the Desktop view tests open."""

from __future__ import annotations

from typing import Any

import pytest

from band.integrations.desktop_app.event_relay import RelayStatus, RoomEventBroker
from band.integrations.desktop_app.service import RoomTranscriptService
from band.integrations.desktop_app.settings import RoomViewTuning
from tests.integrations.desktop_app.kit import Clock, Room, real_clock, transcript


@pytest.fixture
def room() -> Any:
    """Build a room whose REST reads answer the scripted pages, in order."""

    def build(
        *reads: Any,
        transport: RelayStatus | None = None,
        tuning: RoomViewTuning | None = None,
        clock: Clock | None = None,
        events: RoomEventBroker | None = None,
    ) -> Room:
        tools = transcript(*reads)
        events = events or RoomEventBroker()
        service = RoomTranscriptService(
            tools,
            events=events,
            transport=transport,
            tuning=tuning,
            now=clock or real_clock,
        )
        return Room(service, tools, events)

    return build
