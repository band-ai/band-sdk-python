"""Shared fixtures for the ParlantAdapter tests.

Parlant itself is faked through ``sys.modules`` so these run in every venv;
the real engine is covered by ``tests/integrations/parlant`` and the E2E smoke.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from band.adapters.parlant import ParlantAdapter, ParlantAdapterConfig
from band.adapters.parlant.messages import process_session_tag
from band.core.types import PlatformMessage
from band.testing import FakeAgentTools
from tests.adapters.parlant.helpers import (
    AI_AGENT_SOURCE,
    BAND_DESCRIPTION,
    BAND_NAME,
    MESSAGE_KIND,
    SENDER_ID,
    SENDER_NAME,
    SESSION_ID,
    RecordingBackgroundTasks,
    RecordingEngineHooks,
)
from tests.integrations.parlant.sessions import no_bound_sessions

StartAdapter = Callable[..., Awaitable[ParlantAdapter]]
RunTurn = Callable[..., Awaitable[None]]


@pytest.fixture(autouse=True)
def clear_session_tools() -> Iterator[None]:
    """Each test starts and ends with no Parlant session bound to a room."""
    with no_bound_sessions():
        yield


@pytest.fixture
def sample_message() -> PlatformMessage:
    return PlatformMessage(
        id="msg-123",
        room_id="room-123",
        content="Hello, agent!",
        sender_id=SENDER_ID,
        sender_type="User",
        sender_name=SENDER_NAME,
        message_type="text",
        metadata={},
        created_at=datetime.now(UTC),
    )


@pytest.fixture
def mock_tools() -> FakeAgentTools:
    """The room's tools, recording what the adapter posted."""
    return FakeAgentTools(
        participants=[
            {
                "id": SENDER_ID,
                "name": SENDER_NAME,
                "type": "User",
                "role": "member",
                "status": "active",
            },
            {
                "id": "alice",
                "name": "Alice",
                "type": "User",
                "role": "member",
                "status": "active",
            },
            {
                "id": "helper",
                "name": "Helper",
                "type": "Agent",
                "role": "member",
                "status": "active",
            },
        ]
    )


@pytest.fixture
def mock_app() -> MagicMock:
    """The server's Parlant Application; no agent response by default."""
    app = MagicMock()
    app.sessions = AsyncMock()
    app.sessions.create = AsyncMock(return_value=MagicMock(id=SESSION_ID))
    app.sessions.create_customer_message = AsyncMock(return_value=MagicMock(offset=1))
    app.sessions.create_event = AsyncMock()
    app.sessions.wait_for_more_events = AsyncMock(return_value=False)
    app.sessions.find_events = AsyncMock(return_value=[])
    return app


@pytest.fixture
def application_class(mock_app: MagicMock) -> Iterator[MagicMock]:
    """Fake ``parlant.core.application`` so on_started's import resolves."""
    application = MagicMock(name="Application")
    with patch.dict(
        sys.modules,
        {"parlant.core.application": MagicMock(Application=application)},
    ):
        yield application


@pytest.fixture
def background_tasks() -> RecordingBackgroundTasks:
    """The engine's background-task service, recording what it cancels."""
    return RecordingBackgroundTasks()


@pytest_asyncio.fixture(loop_scope="function")
async def processing_session(
    background_tasks: RecordingBackgroundTasks,
) -> AsyncIterator[asyncio.Task[None]]:
    """A session whose processing can finish only when cancelled."""
    entered = asyncio.Event()

    async def process() -> None:
        entered.set()
        await asyncio.Future[None]()

    task = await background_tasks.start(process(), tag=process_session_tag(SESSION_ID))
    try:
        await entered.wait()
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def background_task_service_class() -> Iterator[MagicMock]:
    """Fake ``parlant.core.background_tasks`` so on_started's import resolves."""
    service_class = MagicMock(name="BackgroundTaskService")
    with patch.dict(
        sys.modules,
        {
            "parlant.core.background_tasks": MagicMock(
                BackgroundTaskService=service_class
            )
        },
    ):
        yield service_class


@pytest.fixture
def parlant_sessions() -> Iterator[None]:
    """Fake the Parlant session modules a turn imports."""
    with patch.dict(
        sys.modules,
        {
            "parlant.core.app_modules.sessions": MagicMock(
                Moderation=MagicMock(NONE="none")
            ),
            "parlant.core.sessions": MagicMock(
                EventKind=MagicMock(MESSAGE=MESSAGE_KIND),
                EventSource=MagicMock(CUSTOMER="customer", AI_AGENT=AI_AGENT_SOURCE),
            ),
            "parlant.core.async_utils": MagicMock(Timeout=lambda x: x),
        },
    ):
        yield


@pytest.fixture
def engine_hooks_class() -> Iterator[type[RecordingEngineHooks]]:
    with patch.dict(
        sys.modules,
        {
            "parlant.core.engines.alpha.hooks": MagicMock(
                EngineHooks=RecordingEngineHooks
            ),
        },
    ):
        yield RecordingEngineHooks


@pytest.fixture
def mock_parlant_server(
    mock_app: MagicMock,
    application_class: MagicMock,
    background_tasks: RecordingBackgroundTasks,
    background_task_service_class: MagicMock,
    engine_hooks_class: type[RecordingEngineHooks],
) -> MagicMock:
    """A Parlant server whose container holds ``mock_app`` and the recording
    background-task service."""
    server = MagicMock()
    server.container = {
        application_class: mock_app,
        background_task_service_class: background_tasks,
        engine_hooks_class: RecordingEngineHooks(),
    }
    server.create_customer = AsyncMock(return_value=MagicMock(id="customer-123"))
    created_agent = MagicMock()
    created_agent.id = "parlant-agent-created"
    created_agent.create_guideline = AsyncMock()
    server.create_agent = AsyncMock(return_value=created_agent)
    return server


@pytest.fixture
def mock_parlant_agent() -> MagicMock:
    agent = MagicMock()
    agent.id = "parlant-agent-123"
    agent.create_guideline = AsyncMock()
    return agent


@pytest.fixture
def start_adapter(
    mock_parlant_server: MagicMock, mock_parlant_agent: MagicMock
) -> StartAdapter:
    """Start an adapter on the borrowed mock server and agent."""

    async def start(config: ParlantAdapterConfig | None = None) -> ParlantAdapter:
        adapter = ParlantAdapter(
            config or ParlantAdapterConfig(response_timeout=0.05, response_poll=0.01),
            server=mock_parlant_server,
            parlant_agent=mock_parlant_agent,
        )
        await adapter.on_started(BAND_NAME, BAND_DESCRIPTION)
        return adapter

    return start


@pytest.fixture
def run_turn(sample_message: PlatformMessage, mock_tools: FakeAgentTools) -> RunTurn:
    """Run one turn of ``sample_message`` on *adapter*, in its room by default."""

    async def run(
        adapter: ParlantAdapter, *, room_id: str = sample_message.room_id
    ) -> None:
        await adapter.on_message(
            msg=sample_message,
            tools=mock_tools,
            history=[],
            participants_msg=None,
            contacts_msg=None,
            is_session_bootstrap=True,
            room_id=room_id,
        )

    return run


@pytest.fixture(autouse=True)
def stub_band_tools() -> Iterator[MagicMock]:
    """Stub the Band->Parlant tool build in on_started.

    The real ``create_parlant_tools`` imports ``parlant.sdk``; doing that mid-suite,
    after other tests have patched ``parlant.core.*`` into ``sys.modules``, corrupts
    beartype's import hook and breaks later genuine parlant imports.
    """
    with patch(
        "band.adapters.parlant.adapter.create_parlant_tools", return_value=[]
    ) as stub:
        yield stub
