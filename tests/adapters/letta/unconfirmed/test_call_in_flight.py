"""A Band tool call still working when its turn is stopped keeps the room closed."""

from __future__ import annotations

import pytest

from band.adapters.letta import STOPPED_DURING_CALL
from band.core.exceptions import BandToolError, InputNotAccepted
from tests.adapters.letta.unconfirmed.kit import (
    MODES,
    DeliveringTools,
    HeldPostTools,
    StreamingMode,
    adapter_over_recording_server,
    call_send_message,
    new_tools,
    running_turn,
    stop,
)
from tests.adapters.waiting import spin
from tests.framework_conformance.turnprobes import turn_input
from tests.toolkit.tasks import background


@pytest.mark.parametrize("mode", MODES)
class TestCallInFlight:
    async def test_the_room_waits_for_the_call_and_withholds_its_result(
        self, mode: StreamingMode
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        tools, followup = DeliveringTools(), new_tools()
        async with (
            running_turn(adapter, client, tools) as turn,
            background(call_send_message(adapter, "working")) as call,
        ):
            await tools.posting.arrived()
            await stop(adapter, turn)
            # Letta lost its connection to the call: the run ends first.
            client.release.set()
            await spin()
            with pytest.raises(InputNotAccepted) as refusal:
                await adapter.on_event(turn_input(followup))

            tools.posting.released.set()
            with pytest.raises(BandToolError, match=STOPPED_DURING_CALL):
                await call
            await refusal.value.ready
        await adapter.on_event(turn_input(followup))

        assert followup.chat == ["Hello!"]

    async def test_the_room_waits_for_the_last_of_several_calls(
        self, mode: StreamingMode
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        tools, followup = HeldPostTools("first", "last"), new_tools()
        async with (
            running_turn(adapter, client, tools) as turn,
            background(call_send_message(adapter, "first")) as first,
            background(call_send_message(adapter, "last")) as last,
        ):
            await tools.posts["first"].arrived()
            await tools.posts["last"].arrived()
            await stop(adapter, turn)
            client.release.set()
            tools.posts["first"].released.set()
            with pytest.raises(BandToolError, match=STOPPED_DURING_CALL):
                await first
            await spin()
            with pytest.raises(InputNotAccepted) as refusal:
                await adapter.on_event(turn_input(followup))

            tools.posts["last"].released.set()
            with pytest.raises(BandToolError, match=STOPPED_DURING_CALL):
                await last
            await refusal.value.ready
        await adapter.on_event(turn_input(followup))

        assert followup.chat == ["Hello!"]

    async def test_a_call_finishing_in_time_returns_its_result(
        self, mode: StreamingMode
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        tools = new_tools()
        async with running_turn(adapter, client, tools) as turn:
            await call_send_message(adapter, "in time")
            client.release.set()
            await turn

        assert tools.chat == ["in time"]
