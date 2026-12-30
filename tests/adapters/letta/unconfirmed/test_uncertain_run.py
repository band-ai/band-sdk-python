"""A run whose response ended without a stop reason is never proven ended."""

from __future__ import annotations

import pytest

from band.core.protocols import TurnResultAlreadyReported
from band.core.turn_lifecycle import PROVIDER_UNAVAILABLE_MESSAGE
from band.testing import failure_reports
from tests.adapters.letta.lettakit import (
    LettaStream,
    make_assistant_message,
)
from tests.adapters.letta.unconfirmed.kit import (
    MODES,
    StreamingMode,
    adapter_over_recording_server,
    cancelled,
    new_tools,
    refused_as_unavailable,
)
from tests.framework_conformance.stopprobes import wait_until
from tests.framework_conformance.turnprobes import ROOM_ID, turn_input

# How a run's stream ends without any stop reason.
UNCERTAIN_ENDINGS = [
    pytest.param(
        lambda: LettaStream([make_assistant_message("partial")]),
        id="eof-without-a-stop-reason",
    ),
    pytest.param(
        lambda: LettaStream(
            [make_assistant_message("partial")],
            fails_with=ConnectionResetError("peer closed the stream"),
        ),
        id="transport-failure",
    ),
]


class TestUncertainRun:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("ending", UNCERTAIN_ENDINGS)
    async def test_the_room_stays_unavailable_and_nothing_is_replayed(
        self, mode: StreamingMode, ending
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        client.script_turns(ending())
        uncertain = new_tools()

        with pytest.raises(TurnResultAlreadyReported):
            await adapter.on_event(turn_input(uncertain))
        await adapter.backend_turns.drain()

        # Only the failure is reported: no partial or late text is relayed.
        assert uncertain.messages_sent == []
        assert failure_reports(uncertain) == [("letta", PROVIDER_UNAVAILABLE_MESSAGE)]
        # The cancel was asked for once, and its answer reopened nothing.
        assert client.journal == [mode.sent, cancelled(1)]
        assert adapter.backend_turns.unavailable(ROOM_ID)

        later = await refused_as_unavailable(adapter)
        again = await refused_as_unavailable(adapter)

        assert later.messages_sent == again.messages_sent == []
        assert client.sent == [mode.sent]

    @pytest.mark.looptime
    async def test_a_hung_server_is_not_reported_as_a_cancelled_run(self) -> None:
        adapter, client = adapter_over_recording_server(StreamingMode.PER_ROOM)
        client.script_turns(LettaStream([], fails_with=ConnectionResetError("lost")))
        client.health_release.clear()
        tools = new_tools()

        with pytest.raises(TurnResultAlreadyReported):
            await adapter.on_event(turn_input(tools))
        client.health_release.set()
        await wait_until(lambda: adapter.backend_turns.unavailable(ROOM_ID))

        assert failure_reports(tools) == [("letta", PROVIDER_UNAVAILABLE_MESSAGE)]
