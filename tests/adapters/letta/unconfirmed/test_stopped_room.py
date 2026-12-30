"""A stopped room answers again once, and only once, its run has ended."""

from __future__ import annotations

import pytest

from band.core.exceptions import InputNotAccepted
from tests.adapters.letta.lettakit import (
    LettaStream,
    make_assistant_message,
    make_letta_response,
)
from tests.adapters.letta.unconfirmed.kit import (
    MODES,
    StreamingMode,
    adapter_over_recording_server,
    call_send_message,
    cancelled,
    new_tools,
    running_turn,
    stop,
)
from tests.framework_conformance.stopprobes import wait_until
from tests.framework_conformance.turnprobes import turn_input

ANSWER = "Hello!"


@pytest.mark.looptime
@pytest.mark.parametrize("mode", MODES)
class TestStoppedRoom:
    async def test_a_followup_waits_for_the_run_to_end_and_is_answered_once(
        self, mode: StreamingMode
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        stopped, followup = new_tools(), new_tools()
        async with running_turn(adapter, client, stopped) as turn:
            await stop(adapter, turn)
            await wait_until(lambda: bool(client.cancels))

            # Letta has acknowledged the cancel; the run is still at work.
            with pytest.raises(InputNotAccepted) as refusal:
                await adapter.on_event(turn_input(followup))
            with pytest.raises(ValueError, match="No tools available"):
                await call_send_message(adapter, "late")
            assert client.journal == [mode.sent, cancelled(1)]

            client.release.set()
            await refusal.value.ready
        await adapter.on_event(turn_input(followup))

        assert client.journal == [mode.sent, cancelled(1), mode.sent]
        assert stopped.messages_sent == []
        assert followup.chat == [ANSWER]

    async def test_a_followup_still_waits_after_the_stop_ran_out_of_time(
        self, mode: StreamingMode
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        followup = new_tools()
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            await adapter.backend_turns.drain()

            with pytest.raises(InputNotAccepted) as refusal:
                await adapter.on_event(turn_input(followup))
            assert client.sent == [mode.sent]

            client.release.set()
            await refusal.value.ready
        await adapter.on_event(turn_input(followup))

        assert followup.chat == [ANSWER]

    @pytest.mark.parametrize(
        "fails_with",
        [
            pytest.param(None, id="clean-end"),
            pytest.param(ConnectionResetError("dropped"), id="dropped-afterwards"),
        ],
    )
    async def test_a_run_that_completes_despite_a_failed_cancel_reopens_the_room(
        self, mode: StreamingMode, fails_with: Exception | None
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        client.reject_cancels = True
        completed = make_letta_response(make_assistant_message("stopped text"))
        client.script_turns(LettaStream(completed.messages, fails_with=fails_with))
        stopped, followup = new_tools(), new_tools()
        async with running_turn(adapter, client, stopped) as turn:
            await stop(adapter, turn)
            await wait_until(lambda: bool(client.cancels))
            client.release.set()
            await adapter.backend_turns.drain()
        await adapter.on_event(turn_input(followup))

        # The completed run's own text is never relayed.
        assert stopped.messages_sent == []
        assert followup.chat == [ANSWER]

    async def test_a_cancel_left_unanswered_does_not_close_the_room(
        self, mode: StreamingMode
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        client.hold_cancel()
        followup = new_tools()
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            await adapter.backend_turns.drain()
            client.release.set()
            with pytest.raises(InputNotAccepted) as refusal:
                await adapter.on_event(turn_input(followup))
            await refusal.value.ready
        await adapter.on_event(turn_input(followup))

        assert followup.chat == [ANSWER]

    async def test_each_stopped_run_is_cancelled_once_by_its_own_id(
        self, mode: StreamingMode
    ) -> None:
        adapter, client = adapter_over_recording_server(mode)
        for run in (1, 2):
            async with running_turn(adapter, client, new_tools()) as turn:
                await stop(adapter, turn)
                await stop(adapter, turn)
                await wait_until(lambda run=run: cancelled(run) in client.cancels)
                client.release.set()
                await adapter.backend_turns.drain()
        followup = new_tools()
        await adapter.on_event(turn_input(followup))

        assert client.cancels == [cancelled(1), cancelled(2)]
        assert followup.chat == [ANSWER]
