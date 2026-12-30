"""Once a run ends its tool calls are refused, while the turn still delivers."""

from __future__ import annotations

import asyncio

import pytest

from tests.adapters.letta.unconfirmed.kit import (
    MODES,
    DeliveringTools,
    StreamingMode,
    adapter_over_recording_server,
    call_send_message,
)
from tests.framework_conformance.turnprobes import ROOM_ID, turn_input
from tests.toolkit.tasks import background

RELAYED = "Hello!"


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
                    await call_send_message(adapter, "late")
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
