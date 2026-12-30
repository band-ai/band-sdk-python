"""A stop that lands before OpenCode runs the prompt still stops it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest

from band.client.streaming import ControlMode
from band.core.turn_lifecycle import BACKEND_CANCEL_TIMEOUT_SECONDS
from band.testing import FakeAgentTools
from tests.adapters.audiences import ROOM_MEMBERS
from tests.adapters.opencode.activity.kit import SESSION, publish_events
from tests.adapters.opencode.helpers import (
    BandMCPCalls,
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
    Start,
    StartingClient,
    deliver_once_admitted,
    stop_second_prompt,
)
from tests.adapters.waiting import until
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
            event_session_busy(SESSION),
            IDLE,
        )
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

    @pytest.mark.parametrize(
        ("stopped_at", "event"),
        [
            pytest.param(
                Start.ACCEPTED,
                event_named_error(SESSION, "UnknownError"),
                id="it-failed-to-start",
            ),
            pytest.param(Start.STORED, IDLE, id="it-joined-an-earlier-run"),
        ],
    )
    async def test_a_prompt_that_never_runs_frees_the_room_at_once(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        stopped_at: Start,
        event: RawOpencodeEvent,
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=stopped_at)

        await publish_events(client, event)
        await publish_events(client)

        assert adapter.backend_turns.blocker("room-1") is None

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

    @pytest.mark.parametrize("waited_s", [0, PAST_THE_STOP_BUDGET_S])
    async def test_a_prompt_whose_start_was_missed_is_aborted_on_reconnect(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
        waited_s: float,
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await time_passes(waited_s)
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

    async def test_a_refused_prompt_does_not_keep_the_room_closed(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        adapter = make_adapter(client)
        client.submission_error = httpx.ConnectError("connection refused")
        await stop_second_prompt(adapter, client, stopped, at=Start.SENT)

        client.submission.released.set()
        await publish_events(client)
        await publish_events(client)

        assert adapter.backend_turns.blocker("room-1") is None

    async def test_a_prompt_whose_response_was_lost_is_stopped_once_it_starts(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        client.submission_error = httpx.ReadError("connection reset")
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        await publish_events(client)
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
        await publish_events(client)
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
        await publish_events(client)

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
        await publish_events(client)

        assert (len(client.prompt_calls), client.aborted_sessions) == (1, [SESSION])
        assert adapter.backend_turns.blocker("room-1") is None
