"""Fixtures for the Slack integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest_asyncio

from tests.adapters.codex.kit import OpenCodexRoom, codex_rooms


# Adapters run their turns on the loop that started them, so setup, the test
# and teardown share the test's own loop.
@pytest_asyncio.fixture(loop_scope="function")
async def codex_room() -> AsyncIterator[OpenCodexRoom]:
    """Open rooms on started Codex adapters; see ``codex_rooms``."""
    async with codex_rooms() as open_room:
        yield open_room
