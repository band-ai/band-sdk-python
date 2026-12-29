"""Fixtures for the Cursor room-turn tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Any

import pytest_asyncio

from tests.adapters.cursor_acp.turns.kit import OpenCursor, cursor_session
from tests.integrations.acp.acp_toolkit.agent import FakeACPAgent
from tests.integrations.acp.acp_toolkit.harness import AcpSession


# The adapter's ACP runtimes live on the loop that started them, so setup, the
# test and teardown share the test's own loop.
@pytest_asyncio.fixture(loop_scope="function")
async def open_cursor() -> AsyncIterator[OpenCursor]:
    """Start a Cursor adapter wired in process to a peer; all stop at teardown."""
    async with AsyncExitStack() as stack:

        async def open_session(agent: FakeACPAgent, **config: Any) -> AcpSession:
            return await stack.enter_async_context(cursor_session(agent, **config))

        yield open_session
