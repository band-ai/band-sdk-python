"""A stop that lands before OpenCode runs the prompt still stops it."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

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

        await publish_events(client, event_session_busy(SESSION), IDLE)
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
        assert client.aborted_sessions == [SESSION]

    @pytest.mark.parametrize("waited_s", [0, PAST_THE_STOP_BUDGET_S])
    @pytest.mark.parametrize(
        ("stopped_at", "event"),
        [
            pytest.param(
                Start.ACCEPTED,
                event_named_error(SESSION, "UnknownError"),
                id="it-failed-to-start",
            ),
            pytest.param(Start.ACCEPTED, RECONNECTED, id="its-start-was-missed"),
            pytest.param(Start.STORED, IDLE, id="it-joined-an-earlier-run"),
        ],
    )
    async def test_a_prompt_that_never_runs_does_not_keep_the_room_closed(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
        stopped_at: Start,
        event: RawOpencodeEvent,
        waited_s: float,
    ) -> None:
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=stopped_at)

        await time_passes(waited_s)
        await publish_events(client, event)
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

    async def test_a_refused_prompt_does_not_keep_the_room_closed(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
        followup: FakeAgentTools,
    ) -> None:
        adapter = make_adapter(client)
        client.refusal = RuntimeError("the server refused the prompt")
        await stop_second_prompt(adapter, client, stopped, at=Start.SENT)

        client.submission.released.set()
        await deliver_once_admitted(adapter, followup)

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
        assert (client.aborted_sessions, client.closed) == ([], False)
        await client.advance(Start.RUNNING)
        await until(lambda: client.closed, failure="the client was never closed")

        assert client.aborted_sessions == [SESSION]

    async def test_an_idle_during_a_leave_does_not_delay_the_abort(
        self,
        make_adapter: MakeAdapter,
        client: StartingClient,
        stopped: tuple[FakeAgentTools, FakeAgentTools],
    ) -> None:
        """The event task must not wait for a stop that needs its next event."""
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)
        now = asyncio.get_running_loop().time

        async with background(adapter.on_cleanup("room-1")) as leaving:
            stopped_at = now()
            await publish_events(client, IDLE)
            await client.advance(Start.RUNNING)
            await leaving

        assert client.aborted_sessions == [SESSION]
        assert now() - stopped_at < BACKEND_CANCEL_TIMEOUT_SECONDS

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
        followup: FakeAgentTools,
    ) -> None:
        """A client need not relay the session's status."""
        adapter = make_adapter(client)
        await stop_second_prompt(adapter, client, stopped, at=Start.ACCEPTED)

        client.running = True
        await publish_events(
            client,
            event_message_updated(SESSION, "msg-1", parent_id=client.held_prompt_id),
        )
        await deliver_once_admitted(adapter, followup)

        assert followup.chat == [FOLLOWUP_ANSWER]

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

        await publish_events(client, event_session_busy(SESSION))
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
