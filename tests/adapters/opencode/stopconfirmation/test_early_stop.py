"""A stop that lands before OpenCode runs the prompt still stops it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack
from http import HTTPStatus

import httpx
import pytest

from band.client.streaming import ControlMode
from band.core.turn_lifecycle import BACKEND_CANCEL_TIMEOUT_SECONDS
from band.testing import FakeAgentTools, reported_failures
from tests.adapters.audiences import ROOM_MEMBERS
from tests.adapters.hold import Hold
from tests.adapters.opencode.activity.kit import SESSION, publish_events
from tests.adapters.opencode.helpers import (
    PROMPT_REJECTED_STATUS,
    AnyHTTPStatusError,
    BandMCPCalls,
    FakeOpencodeClient,
    ObservedOpencodeAdapter,
    RawOpencodeEvent,
    deliver_followup,
    event_message_updated,
    event_named_error,
    event_session_busy,
    event_user_message_updated,
    run_single_turn,
    time_passes,
)
from tests.adapters.opencode.stopconfirmation.startingserver import (
    FOLLOWUP_ANSWER,
    IDLE,
    IDLE_STATUS,
    Start,
    StartingClient,
    deliver_once_admitted,
    stop_second_prompt,
)
from tests.adapters.waiting import spin, until
from tests.mcpbackends import FakeBandMCPBackend, backends_created_by
from tests.toolkit.tasks import background

MakeAdapter = Callable[..., ObservedOpencodeAdapter]
HEARTBEAT: RawOpencodeEvent = {"type": "server.heartbeat", "properties": {}}
RECONNECTED: RawOpencodeEvent = {"type": "server.connected", "properties": {}}
PAST_THE_STOP_BUDGET_S = BACKEND_CANCEL_TIMEOUT_SECONDS + 1


@pytest.fixture
def client(mcp_backend: BandMCPCalls) -> StartingClient:
    return StartingClient(mcp_backend)


@pytest.fixture
def stopped() -> tuple[FakeAgentTools, FakeAgentTools]:
    """The tools of the completed first turn and of the stopped second one."""
    return room_tools(), room_tools()


@pytest.fixture
def followup() -> FakeAgentTools:
    return room_tools()


def room_tools() -> FakeAgentTools:
    return FakeAgentTools(participants=ROOM_MEMBERS)


async def deliver_twice(
    adapter: ObservedOpencodeAdapter, tools: tuple[FakeAgentTools, FakeAgentTools]
) -> None:
    await run_single_turn(adapter, tools[0])
    await deliver_followup(adapter, tools[1], content="two")


@pytest.mark.looptime
class TestEarlyStop:
    @pytest.mark.parametrize("stopped_at", Start, ids=lambda start: start.name)
    async def test_the_stopped_prompt_never_posts_and_the_followup_is_answered(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
        stopped_at: Start,
    ) -> None:
        adapter = make_adapter(client)

        await stop_second_prompt(adapter, client, stopped, at=stopped_at)
        await client.advance(Start.RUNNING)
        await deliver_once_admitted(adapter, followup)

        assert (stopped[1].chat, followup.chat) == ([], [FOLLOWUP_ANSWER])
        assert client.aborted_sessions == [SESSION]

    async def test_an_earlier_runs_last_events_keep_the_room_held(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await publish_events(
            client,
            HEARTBEAT,
            event_user_message_updated(SESSION, "msg-earlier"),
            event_message_updated(SESSION, "msg-answer", parent_id="msg-earlier"),
            event_session_busy(SESSION),
            IDLE_STATUS,
            IDLE,
        )
        await spin()
        assert client.aborted_sessions == []
        async with background(deliver_once_admitted(adapter, followup)) as offered:
            await client.advance(Start.RUNNING)
            held = await offered

        assert held > 0
        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_a_start_after_the_stop_gave_up_is_still_aborted(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await time_passes(PAST_THE_STOP_BUDGET_S)
        await client.advance(Start.RUNNING)
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_a_failure_to_start_frees_the_room_at_once(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await publish_events(client, event_named_error(SESSION, "UnknownError"))
        await spin()

        assert adapter.backend_turns.blocker("room-1") is None

    @pytest.mark.parametrize("waited_s", [0, PAST_THE_STOP_BUDGET_S])
    async def test_a_prompt_that_joined_an_earlier_run_frees_the_room(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
        waited_s: float,
    ) -> None:
        """Only that run's idle follows, however late."""
        adapter = make_adapter(client)
        client.reports_aborts = False
        await stop_second_prompt(adapter, client, stopped, at=Start.STORED)

        await time_passes(waited_s)
        client.reports_aborts = True
        await publish_events(client, IDLE_STATUS, IDLE)
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_an_earlier_runs_idle_does_not_abort_a_stored_prompt_early(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.STORED)

        await publish_events(client, IDLE_STATUS, IDLE)
        await spin()
        assert client.aborted_sessions == []
        await client.advance(Start.RUNNING)
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_a_failure_to_start_after_the_stop_gave_up_frees_the_room(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await time_passes(PAST_THE_STOP_BUDGET_S)
        await publish_events(client, event_named_error(SESSION, "UnknownError"))

        assert adapter.backend_turns.blocker("room-1") is None

    async def test_a_prompt_whose_start_was_missed_is_aborted_on_reconnect(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await time_passes(PAST_THE_STOP_BUDGET_S)
        client.running = True
        await publish_events(client, RECONNECTED)
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_a_prompt_running_unseen_is_aborted_without_waiting_for_events(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        """The event stream is down, so neither its start nor its end arrives."""
        adapter = make_adapter(client)
        client.reports_aborts = False
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)
        client.running = True

        await adapter.cleanup_all()

        assert (client.running, client.aborted_sessions) == (False, [SESSION])

    async def test_the_idle_of_an_unseen_abort_does_not_confirm_the_stop(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.STORED)

        await time_passes(PAST_THE_STOP_BUDGET_S)
        await publish_events(client)
        assert adapter.backend_turns.blocker("room-1") is not None
        await client.advance(Start.RUNNING)
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_an_abort_cut_off_by_the_stop_budget_is_sent_again(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        client.abort_delivery.released.clear()
        await stop_second_prompt(adapter, client, stopped, at=Start.RUNNING)

        await time_passes(PAST_THE_STOP_BUDGET_S)
        client.abort_delivery.released.set()
        await publish_events(client, event_session_busy(SESSION))
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    @pytest.mark.parametrize(
        "refusal",
        [
            AnyHTTPStatusError(PROMPT_REJECTED_STATUS, SESSION),
            httpx.ConnectError("connection refused"),
            httpx.ConnectTimeout("no connection"),
            httpx.PoolTimeout("no free connection"),
        ],
        ids=lambda error: type(error).__name__,
    )
    async def test_a_refused_prompt_does_not_keep_the_room_closed(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        refusal: Exception,
    ) -> None:
        adapter = make_adapter(client)
        client.submission_error = refusal
        await stop_second_prompt(adapter, client, stopped, at=Start.SENT)

        client.submission.released.set()
        await spin()

        assert adapter.backend_turns.blocker("room-1") is None

    async def test_a_refusal_while_an_abort_hangs_frees_the_room(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        client.submission_error = AnyHTTPStatusError(PROMPT_REJECTED_STATUS, SESSION)
        client.abort_delivery.released.clear()
        await stop_second_prompt(adapter, client, stopped, at=Start.SENT)

        await client.abort_delivery.arrived()
        client.submission.released.set()
        async with background(deliver_once_admitted(adapter, followup)) as offered:
            await time_passes(PAST_THE_STOP_BUDGET_S)
            client.abort_delivery.released.set()
            await offered

        assert followup.chat == [FOLLOWUP_ANSWER]

    @pytest.mark.parametrize(
        "failure",
        [
            httpx.ReadError("connection reset"),
            AnyHTTPStatusError(HTTPStatus.GATEWAY_TIMEOUT, SESSION),
        ],
        ids=lambda error: type(error).__name__,
    )
    async def test_a_prompt_whose_response_was_lost_is_stopped_once_it_starts(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
        failure: Exception,
    ) -> None:
        adapter = make_adapter(client)
        client.submission_error = failure
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await spin()
        assert client.aborted_sessions == []
        await client.advance(Start.RUNNING)
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_a_prompt_that_was_lost_does_not_keep_the_room_closed(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        client.submission_error = httpx.ReadError("connection reset")
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    @pytest.mark.parametrize("connected_at", [Start.SENT, Start.ACCEPTED, Start.STORED])
    async def test_a_stream_that_connects_before_the_start_does_not_abort_early(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
        connected_at: Start,
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=connected_at)

        await publish_events(client, RECONNECTED)
        await spin()
        assert client.aborted_sessions == []
        await client.advance(Start.RUNNING)
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_a_reconnect_during_an_abort_that_fails_sends_another(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        """The run ended unseen, so no later event would ask for the abort."""
        adapter = make_adapter(client)
        client.abort_delivery.released.clear()
        await stop_second_prompt(adapter, client, stopped, at=Start.RUNNING)
        client.running = False

        await publish_events(client, RECONNECTED)
        await time_passes(BACKEND_CANCEL_TIMEOUT_SECONDS - 1)
        assert client.aborted_sessions == []
        async with background(deliver_once_admitted(adapter, followup)) as offered:
            await time_passes(2)
            client.abort_delivery.released.set()
            await offered

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_an_abort_that_fails_is_sent_again(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        client.abort_errors = [httpx.ReadError("connection reset")]
        await stop_second_prompt(adapter, client, stopped, at=Start.RUNNING)
        await adapter.backend_turns.drain()

        await publish_events(client, event_session_busy(SESSION))
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_a_late_answer_to_an_earlier_prompt_does_not_abort_early(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        """After a reconnect the turn accepts answers it cannot attribute."""
        adapter = make_adapter(client)
        async with background(deliver_twice(adapter, stopped)) as turn:
            await client.submission.arrived()
            await client.advance(Start.ACCEPTED)
            await publish_events(
                client,
                RECONNECTED,
                event_message_updated(
                    SESSION, "msg-late", parent_id=client.prompt_calls[0]["message_id"]
                ),
            )
            await adapter.on_interrupt("room-1", ControlMode.STOP)
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        await spin()

        assert client.aborted_sessions == []

    async def test_a_room_left_during_the_start_still_stops_its_prompt(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await adapter.on_cleanup("room-1")
        await publish_events(client, IDLE)
        assert not client.closed
        await client.advance(Start.RUNNING)
        await until(lambda: client.closed, failure="the client was never closed")

        assert not client.running

    async def test_an_idle_during_a_leave_does_not_delay_the_abort(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        """The event task must not wait for a stop that needs its next event."""
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        async with background(adapter.on_cleanup("room-1")) as leaving:
            await publish_events(client, IDLE)
            assert adapter.backend_turns.stopping("room-1")
            await client.advance(Start.RUNNING)
            await leaving

        assert client.aborted_sessions == [SESSION]

    async def test_a_shutdown_during_a_leave_still_stops_the_prompt(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        async with (
            background(adapter.on_cleanup("room-1")) as leaving,
            background(adapter.cleanup_all()) as shutting_down,
        ):
            await client.advance(Start.RUNNING)
            await asyncio.gather(leaving, shutting_down)

        assert client.aborted_sessions == [SESSION]

    async def test_an_answer_shows_the_prompt_runs(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        """A client need not relay the session's status."""
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        client.running = True
        await publish_events(
            client,
            event_message_updated(SESSION, "msg-1", parent_id=client.held_prompt_id),
        )
        await spin()

        assert not client.running
        assert adapter.backend_turns.blocker("room-1") is None

    async def test_an_abort_is_repeated_only_when_its_result_may_be_lost(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        client.reports_aborts = False
        await stop_second_prompt(adapter, client, stopped, at=Start.RUNNING)
        await adapter.backend_turns.drain()

        await publish_events(client, event_session_busy(SESSION), HEARTBEAT)
        await publish_events(client)
        await adapter.backend_turns.drain()
        assert client.aborted_sessions == [SESSION]

        client.reports_aborts = True
        await publish_events(client, RECONNECTED)
        await deliver_once_admitted(adapter, followup)

        assert client.aborted_sessions == [SESSION, SESSION]
        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_a_turn_stopped_before_it_was_sent_frees_the_room(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        adapter = make_adapter(client)
        await run_single_turn(adapter, stopped[0])
        adapter.watcher_started.clear()

        async with background(deliver_followup(adapter, stopped[1], content="two")):
            await adapter.watcher_started.wait()
            await adapter.on_interrupt("room-1", ControlMode.STOP)
            await adapter.backend_turns.drain()
        await spin()

        assert (len(client.prompt_calls), client.aborted_sessions) == (1, [SESSION])
        assert adapter.backend_turns.blocker("room-1") is None

    async def test_an_old_clients_shutdown_leaves_a_new_clients_stop_alone(
        self,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        closing = Hold()
        old_backend = FakeBandMCPBackend(
            stop_started=closing.reached, stop_release=closing.released
        )
        with backends_created_by(old_backend) as backends:
            client = StartingClient(BandMCPCalls(backends))
            client.submission_error = httpx.ReadError("connection reset")
            clients = [FakeOpencodeClient(prompt_event_sequences=[[IDLE]]), client]
            adapter = ObservedOpencodeAdapter(client_factory=lambda _: clients.pop(0))
            async with AsyncExitStack() as cleanup:
                cleanup.push_async_callback(adapter.cleanup_all)
                await run_single_turn(adapter, room_tools())

                async with background(adapter.on_cleanup("room-1")) as leaving:
                    await closing.arrived()
                    await stop_second_prompt(
                        adapter, client, stopped, at=Start.ACCEPTED
                    )
                    closing.released.set()
                    await leaving
                await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_an_error_before_any_run_ends_the_turn_at_once(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        """Nobody stopped it, so its report must not wait for a start."""
        adapter = make_adapter(client)
        async with background(deliver_twice(adapter, stopped)) as turn:
            await client.submission.arrived()
            await client.advance(Start.ACCEPTED)
            await publish_events(client, event_named_error(SESSION, "UnknownError"))
            await spin()

            assert turn.done()
        assert len(reported_failures(stopped[1])) == 1
