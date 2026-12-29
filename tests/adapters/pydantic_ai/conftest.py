"""Shared Pydantic AI fixtures."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai import (
    Agent,
    InstrumentationSettings,
)

from band.core.types import (
    PlatformMessage,
)
from tests.adapters.pydantic_ai.kit import TraceCapture
from tests.e2e.baseline.toolkit.activitywork import ActivityWork
from tests.framework_conformance.activitycapture.lookup import HeldLookupPeer


@pytest.fixture
def sample_message():
    """Create a sample platform message."""
    return PlatformMessage(
        id="msg-123",
        room_id="room-123",
        content="Hello, agent!",
        sender_id="user-456",
        sender_type="User",
        sender_name="Alice",
        message_type="text",
        metadata={},
        created_at=datetime.now(UTC),
    )


@pytest.fixture
def mock_tools():
    """Create mock AgentToolsProtocol (MagicMock base, AsyncMock methods)."""
    tools = MagicMock()
    tools.send_message = AsyncMock(return_value={"status": "sent"})
    tools.send_event = AsyncMock(return_value={"status": "sent"})
    tools.send_failure = AsyncMock(return_value={"status": "sent"})
    tools.add_participant = AsyncMock(return_value={"id": "user-1"})
    tools.remove_participant = AsyncMock(return_value={"status": "removed"})
    tools.lookup_peers = AsyncMock(return_value={"peers": []})
    tools.get_participants = AsyncMock(return_value=[])
    tools.create_chatroom = AsyncMock(return_value="new-room-123")
    return tools


@pytest.fixture
def mock_pydantic_agent():
    """Create a mock Pydantic AI Agent."""
    agent = MagicMock()
    agent._function_tools = {
        "band_send_message": MagicMock(name="band_send_message"),
        "band_send_event": MagicMock(name="band_send_event"),
        "band_add_participant": MagicMock(name="band_add_participant"),
        "band_remove_participant": MagicMock(name="band_remove_participant"),
        "band_lookup_peers": MagicMock(name="band_lookup_peers"),
        "band_get_participants": MagicMock(name="band_get_participants"),
        "band_create_chatroom": MagicMock(name="band_create_chatroom"),
    }
    return agent


@pytest.fixture
def trace_capture() -> Iterator[TraceCapture]:
    """Host-owned tracer pipeline, exporting to memory instead of a collector."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    try:
        yield TraceCapture(
            provider=provider,
            settings=InstrumentationSettings(tracer_provider=provider),
            exporter=exporter,
        )
    finally:
        provider.shutdown()


@pytest.fixture
def instrument_all_restored() -> Iterator[None]:
    """Undo ``Agent.instrument_all()``; it is process-wide state on the class."""
    previous = Agent._instrument_default
    try:
        yield
    finally:
        Agent.instrument_all(previous)


@pytest.fixture
async def activity_work() -> AsyncIterator[tuple[ActivityWork, HeldLookupPeer]]:
    """The baseline's activity tool over a lookup that answers at once."""
    peer = HeldLookupPeer()
    peer.release.set()
    async with httpx.AsyncClient(transport=httpx.MockTransport(peer.respond)) as client:
        work = ActivityWork(client, "https://lookup.invalid", deadline_s=10)
        async with work.releasing_on_exit():
            yield work, peer
