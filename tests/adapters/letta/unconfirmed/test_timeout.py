"""A turn that times out is reported once, and its room reopens with the run's end."""

from __future__ import annotations

import pytest

from band.core.protocols import FAILURE_CODE_TIMEOUT, TurnResultAlreadyReported
from band.testing import reported_failures
from tests.adapters.letta.unconfirmed.kit import (
    MODES,
    StreamingMode,
    adapter_over_recording_server,
    cancelled,
    new_tools,
)
from tests.framework_conformance.stopprobes import TURN_TIMEOUT_SECONDS
from tests.framework_conformance.turnprobes import ROOM_ID, turn_input


class TestTimeout:
    @pytest.mark.looptime
    @pytest.mark.parametrize("mode", MODES)
    async def test_a_timeout_is_reported_and_the_room_answers_after_the_run(
        self, mode: StreamingMode
    ) -> None:
        adapter, client = adapter_over_recording_server(
            mode, turn_timeout_s=TURN_TIMEOUT_SECONDS
        )
        client.hold()
        timed_out, later = new_tools(), new_tools()

        with pytest.raises(TurnResultAlreadyReported):
            await adapter.on_event(turn_input(timed_out))
        assert client.journal == [mode.sent, cancelled(1)]
        ready = adapter.backend_turns.blocker(ROOM_ID)
        assert ready is not None
        client.release.set()
        await ready
        await adapter.on_event(turn_input(later))

        assert [f["code"] for f in reported_failures(timed_out)] == [
            FAILURE_CODE_TIMEOUT
        ]
        assert timed_out.messages_sent == []
        assert later.chat == ["Hello!"]
