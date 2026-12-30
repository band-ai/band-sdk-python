"""Stop-after-tool completion includes the required abort acknowledgement."""

from __future__ import annotations

import asyncio

import pytest

from band.integrations.omp.rpc import OmpCompletionTimeout, OmpProcessError
from band.integrations.omp.rpc.client import CALLBACK_EXIT_TIMEOUT_S
from band.integrations.omp.rpc.custody import process_is_alive
from band.integrations.omp.wire import OmpEventType
from tests.integrations.omp.peers.acknowledgements import STOP_CALL_ID, STOP_SIBLING_ID
from tests.integrations.omp.peers.base import COMPLETE
from tests.integrations.omp.rpc.acknowledgements import StoppingObserver
from tests.integrations.omp.rpc.completion import (
    COMPLETION_BUDGET_S,
    CompletionContext,
    snapshots_observed,
)
from tests.integrations.omp.rpc.events import follow_up_texts
from tests.integrations.omp.rpc.sessions import RpcTurn
from tests.integrations.omp.scenarios import PeerCommand
from tests.toolkit.clock import binary_clock_resolution


class TestAbortAcknowledgement:
    @pytest.mark.looptime(resolution=binary_clock_resolution())
    async def test_lost_abort_response_retires_completed_native_turn(
        self, stopping_completion_turn: CompletionContext[StoppingObserver]
    ) -> None:
        async with stopping_completion_turn as turn:
            await turn.observer.wait_for(OmpEventType.AGENT_END)
            await snapshots_observed(turn.client)
            await turn.clock.elapse(COMPLETION_BUDGET_S)

            with pytest.raises(OmpCompletionTimeout):
                await turn.clock.run_io(turn.running)
            assert not await asyncio.to_thread(process_is_alive, turn.peer)
            with pytest.raises(OmpProcessError):
                await turn.client.request(PeerCommand.CHECKPOINT)
            await turn.clock.run_io(turn.client.start())
            assert await turn.clock.run_io(follow_up_texts(turn.client)) == [COMPLETE]

    @pytest.mark.looptime(resolution=binary_clock_resolution())
    async def test_parked_callback_does_not_shorten_abort_acknowledgement_budget(
        self,
        stopping_completion_turn: CompletionContext[StoppingObserver],
        stopping_observer: StoppingObserver,
    ) -> None:
        stopping_observer.admit_sibling = True
        async with stopping_completion_turn as turn:
            await turn.observer.wait_for(OmpEventType.AGENT_END)
            await snapshots_observed(turn.client)
            assert stopping_observer.sibling_admitted is True
            assert stopping_observer.tool_call_ids == [STOP_CALL_ID]
            assert STOP_SIBLING_ID not in stopping_observer.tool_call_ids
            await turn.clock.elapse(2 * CALLBACK_EXIT_TIMEOUT_S)

            await turn.clock.run_io(turn.client.request(PeerCommand.RELEASE_ACK))
            await turn.clock.run_io(turn.running)
            assert stopping_observer.tool_call_ids == [STOP_CALL_ID]
            assert turn.observer.assistant_texts == [COMPLETE]
            assert await turn.clock.run_io(follow_up_texts(turn.client)) == [COMPLETE]

    async def test_delayed_abort_response_completes_the_stopped_turn(
        self, stopping_turn: RpcTurn[StoppingObserver]
    ) -> None:
        """Explicit stop_after_tool still ABORTs while the peer is unsettled.

        Unlike a builtin decline, this explicit stop does not require an idle
        backlog snapshot, so pending async work must not block its ABORT.
        """
        await stopping_turn.observer.wait_for(OmpEventType.AGENT_END)
        await snapshots_observed(stopping_turn.client)
        assert not stopping_turn.running.done()

        await stopping_turn.client.request(PeerCommand.RELEASE_ACK)
        await stopping_turn.running
        assert stopping_turn.observer.assistant_texts == [COMPLETE]
