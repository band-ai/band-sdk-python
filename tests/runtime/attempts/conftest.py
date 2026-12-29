from __future__ import annotations

from collections.abc import AsyncIterator

import pytest_asyncio

from band.runtime.sessionconfig import SessionConfig
from tests.runtime.attempts.kit import EXECUTION_BUDGET
from tests.runtime.recovery.kit import (
    Ending,
    Harness,
    RoomPeer,
    ScriptedAdapter,
    Shape,
    wired_harness,
)


@pytest_asyncio.fixture(loop_scope="function")
async def retrying_room() -> AsyncIterator[Harness]:
    peer = RoomPeer()
    adapter = ScriptedAdapter()
    adapter.ending = Ending.RAISES
    config = SessionConfig(
        max_message_retries=EXECUTION_BUDGET,
        enable_context_hydration=False,
        enable_working_state=False,
    )
    async with peer.client() as rest:
        room = wired_harness(
            peer=peer, adapter=adapter, rest=rest, shape=Shape.OFF, config=config
        )
        try:
            yield room
        finally:
            await room.runtime.stop()
