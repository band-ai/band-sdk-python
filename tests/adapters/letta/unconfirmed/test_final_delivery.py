"""Once a run ends its tool calls are refused, while the turn still delivers."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from band.adapters.letta import LettaAdapter
from band.runtime.tools import CHAT_ID_FIELD_NAME, BandTool
from band.testing import FakeAgentTools
from tests.adapters.hold import Hold
from tests.adapters.letta.lettakit import band_mcp_registrations
from tests.adapters.letta.unconfirmed.kit import (
    MODES,
    StreamingMode,
    adapter_over_recording_server,
)
from tests.framework_conformance.turnprobes import ALICE, ROOM_ID, turn_input
from tests.toolkit.tasks import background

RELAYED = "Hello!"


class DeliveringTools(FakeAgentTools):
    """Room tools whose reply waits at ``addressing``, while it looks up whom
    to mention, and then at ``posting``."""

    def __init__(self) -> None:
        super().__init__(participants=[ALICE])
        self.addressing, self.posting = Hold(), Hold()

    async def get_participants_snapshot(self) -> Any:
        await self.addressing.wait()
        return await super().get_participants_snapshot()

    async def send_message(self, *args: object, **kwargs: object) -> object:
        await self.posting.wait()
        return await super().send_message(*args, **kwargs)


async def call_late(adapter: LettaAdapter) -> None:
    """The model's server calling ``band_send_message`` for the room."""
    await band_mcp_registrations(adapter)[BandTool.SEND_MESSAGE].execute(
        {"content": "late", "mentions": ["@alice"], CHAT_ID_FIELD_NAME: ROOM_ID}
    )


@pytest.mark.parametrize("mode", MODES)
class TestFinalDelivery:
    async def test_a_late_call_is_refused_and_the_reply_sent_once(
        self, mode: StreamingMode
    ) -> None:
        adapter, _ = adapter_over_recording_server(mode)
        tools = DeliveringTools()
        tools.addressing.released.set()
        async with background(adapter.on_event(turn_input(tools))) as turn:
            async with tools.posting:
                with pytest.raises(ValueError, match="No tools available"):
                    await call_late(adapter)
            await turn

        assert tools.chat == [RELAYED]

    async def test_a_turn_cancelled_while_addressing_its_reply_sends_nothing(
        self, mode: StreamingMode
    ) -> None:
        adapter, _ = adapter_over_recording_server(mode)
        tools = DeliveringTools()
        async with background(adapter.on_event(turn_input(tools))) as turn:
            async with tools.addressing:
                turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn

        assert tools.messages_sent == []

    async def test_leaving_the_room_while_addressing_the_reply_sends_nothing(
        self, mode: StreamingMode
    ) -> None:
        adapter, _ = adapter_over_recording_server(
            mode, consolidate_memory_on_cleanup=False
        )
        tools = DeliveringTools()
        async with background(adapter.on_event(turn_input(tools))) as turn:
            async with tools.addressing:
                await adapter.on_cleanup(ROOM_ID)
            with pytest.raises(asyncio.CancelledError):
                await turn

        assert tools.messages_sent == []
