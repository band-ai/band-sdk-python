"""A run Letta itself reports cancelled is reported, and its room reopens."""

from __future__ import annotations

import pytest

from band.adapters.letta import RUN_CANCELLED_MESSAGE
from band.core.protocols import TurnResultAlreadyReported
from band.integrations.letta.runresponse import CANCELLED_STOP_REASON
from band.testing import failure_reports
from tests.adapters.letta.lettakit import (
    LettaStream,
    make_assistant_message,
    make_stop_reason_message,
)
from tests.adapters.letta.unconfirmed.kit import (
    MODES,
    StreamingMode,
    adapter_over_recording_server,
    new_tools,
)
from tests.framework_conformance.turnprobes import turn_input


class TestProviderCancel:
    @pytest.mark.parametrize("mode", MODES)
    async def test_nothing_partial_is_relayed_and_the_next_turn_is_answered(
        self, mode: StreamingMode
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        client.script_turns(
            LettaStream(
                [
                    make_assistant_message("partial"),
                    make_stop_reason_message(CANCELLED_STOP_REASON),
                    make_assistant_message("late"),
                ]
            )
        )
        interrupted, later = new_tools(), new_tools()

        with pytest.raises(TurnResultAlreadyReported):
            await adapter.on_event(turn_input(interrupted))
        await adapter.on_event(turn_input(later))

        assert interrupted.messages_sent == []
        assert failure_reports(interrupted) == [("letta", RUN_CANCELLED_MESSAGE)]
        assert later.chat == ["Hello!"]
