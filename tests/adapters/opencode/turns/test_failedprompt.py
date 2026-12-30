"""A message behind a failed prompt is answered, and the failure is reported once."""

from __future__ import annotations

import asyncio

import pytest

from band.client.streaming import ControlMode
from band.integrations.opencode.events import CONTEXT_OVERFLOW_ERROR
from band.runtime.tools import BandTool
from band.testing import FakeAgentTools, reported_failures
from tests.adapters.audiences import ROOM_MEMBERS
from tests.adapters.hold import Hold
from tests.adapters.opencode.activity.kit import publish_events
from tests.adapters.opencode.helpers import (
    ASK_REQUESTED_NOTICE,
    FIRST_ANSWER,
    PERMISSION_ID,
    SECOND_ANSWER,
    BandMCPCalls,
    FakeOpencodeClient,
    RawOpencodeEvent,
    approve,
    deliver_followup,
    event_message_updated,
    event_named_error,
    event_permission,
    event_session_error,
    event_user_message_updated,
    model_answer,
    room_turn,
    run_single_turn,
    turn_finished,
)
from tests.adapters.opencode.turns.kit import (
    FailingRunnerClient,
    UndeliveredReplyClient,
)
from tests.toolkit.clock import binary_clock_resolution
from tests.toolkit.tasks import background

REJECTED = event_session_error("sess-1", "rejected")
OVERFLOW = event_named_error("sess-1", CONTEXT_OVERFLOW_ERROR)
ABORTED = event_message_updated("sess-1", "msg-2")
ABORTED["properties"]["info"]["error"] = {"name": "MessageAbortedError"}
PARKED_ASK = event_permission("sess-1", PERMISSION_ID)
RETRYING = {
    "type": "session.status",
    "properties": {
        "sessionID": "sess-1",
        "status": {"type": "retry", "attempt": 1, "message": "overloaded"},
    },
}


@pytest.fixture
def failed() -> FakeAgentTools:
    """The room's tools for the turn whose prompt fails."""
    return FakeAgentTools(participants=ROOM_MEMBERS)


@pytest.fixture
def followup() -> FakeAgentTools:
    """The room's tools for the message behind it."""
    return FakeAgentTools(participants=ROOM_MEMBERS)


def failure_messages(tools: FakeAgentTools) -> list[str]:
    return [failure["message"] for failure in reported_failures(tools)]


class TestFailedPrompt:
    @pytest.mark.parametrize(
        "cleans_up_first", [False, True], ids=["before-idle", "after-idle"]
    )
    @pytest.mark.parametrize(
        ("error", "reported"),
        [
            (REJECTED, "APIError: rejected"),
            (OVERFLOW, f"{CONTEXT_OVERFLOW_ERROR}: {CONTEXT_OVERFLOW_ERROR}"),
        ],
        ids=["provider-error", "overflow-without-compaction"],
    )
    async def test_the_next_message_is_answered(
        self,
        make_adapter,
        tools,
        failed: FakeAgentTools,
        followup: FakeAgentTools,
        error: RawOpencodeEvent,
        reported: str,
        cleans_up_first: bool,
    ) -> None:
        client = FailingRunnerClient(error, cleans_up_first=cleans_up_first)
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)

        await deliver_followup(adapter, failed, content="two")
        await deliver_followup(adapter, followup, content="three")

        assert (failed.chat, failure_messages(failed)) == ([], [reported])
        assert (followup.chat, failure_messages(followup)) == ([SECOND_ANSWER], [])
        assert [call["session_id"] for call in client.prompt_calls] == ["sess-1"] * 3

    async def test_the_room_waits_for_the_runner_and_serves_no_more_tool_calls(
        self, make_adapter, tools, failed: FakeAgentTools, mcp_backend: BandMCPCalls
    ) -> None:
        aborting = Hold()
        client = FailingRunnerClient(REJECTED, abort_gate=aborting)
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)

        async with background(deliver_followup(adapter, failed, content="two")) as turn:
            async with aborting:
                late = await mcp_backend.call(
                    BandTool.SEND_MESSAGE, {"content": "late", "mentions": ["@alice"]}
                )
                assert not turn.done()
            await turn

        assert late.isError
        assert (failed.chat, failure_messages(failed)) == ([], ["APIError: rejected"])

    async def test_a_failure_behind_a_parked_ask_serves_no_more_tool_calls(
        self, make_adapter, tools, failed: FakeAgentTools, mcp_backend: BandMCPCalls
    ) -> None:
        aborting = Hold()
        client = FailingRunnerClient(PARKED_ASK, REJECTED, abort_gate=aborting)
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)

        async with background(deliver_followup(adapter, failed, content="two")) as turn:
            async with aborting:
                late = await mcp_backend.call(
                    BandTool.SEND_MESSAGE, {"content": "late", "mentions": ["@alice"]}
                )
            await turn
        await adapter.backend_turns.drain()

        assert late.isError
        assert failed.chat == [ASK_REQUESTED_NOTICE]
        assert failure_messages(failed) == ["APIError: rejected"]
        assert client.aborted_sessions == ["sess-1"]

    async def test_a_user_stop_of_a_failure_behind_a_parked_ask_leaves_the_room_open(
        self, make_adapter, tools, failed: FakeAgentTools, followup: FakeAgentTools
    ) -> None:
        aborting = Hold()
        client = FailingRunnerClient(
            PARKED_ASK, REJECTED, abort_gate=aborting, unreachable=True
        )
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)
        async with (
            background(deliver_followup(adapter, failed, content="two")),
            aborting,
        ):
            await adapter.on_interrupt("room-1", ControlMode.STOP)
        await adapter.backend_turns.drain()
        await publish_events(client)
        await deliver_followup(adapter, followup, content="three")

        assert followup.chat == [SECOND_ANSWER]

    async def test_a_failed_approval_reply_aborts_the_session_once(
        self, make_adapter, tools, failed: FakeAgentTools, followup: FakeAgentTools
    ) -> None:
        aborting, replying = Hold(), Hold()
        client = FailingRunnerClient(
            PARKED_ASK, replying.arrived, aborting.arrived, abort_gate=aborting
        )
        client.failing_reply = replying
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)
        await deliver_followup(adapter, failed, content="two")
        turn = await room_turn(adapter)

        async with background(approve(adapter)) as approval:
            async with replying:
                pass
            async with aborting:
                await approval
        await turn_finished(turn)
        await deliver_followup(adapter, followup, content="three")

        assert failure_messages(failed) == [
            f"OpenCode failed to reply to permission `{PERMISSION_ID}`."
        ]
        assert client.aborted_sessions == ["sess-1"]
        assert followup.chat == [SECOND_ANSWER]

    async def test_a_reply_that_fails_after_its_turn_leaves_the_next_turn_running(
        self, make_adapter, tools, followup: FakeAgentTools
    ) -> None:
        replying, answering = Hold(), Hold()
        client = UndeliveredReplyClient(
            prompt_event_sequences=[
                [PARKED_ASK, replying.arrived, *model_answer("msg-1", FIRST_ANSWER)],
                [answering.wait, *model_answer("msg-2", SECOND_ANSWER)],
            ]
        )
        client.failing_reply = replying
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)
        turn = await room_turn(adapter)

        async with background(approve(adapter)) as approval:
            await turn_finished(turn)
            async with background(
                deliver_followup(adapter, followup, content="two")
            ) as following:
                async with answering:
                    async with replying:
                        pass
                    await approval
                await following

        assert followup.chat == [SECOND_ANSWER]
        assert client.aborted_sessions == []

    async def test_an_unreachable_abort_leaves_the_room_open(
        self, make_adapter, tools, failed: FakeAgentTools, followup: FakeAgentTools
    ) -> None:
        adapter = make_adapter(FailingRunnerClient(REJECTED, unreachable=True))
        await run_single_turn(adapter, tools)

        await deliver_followup(adapter, failed, content="two")
        await deliver_followup(adapter, followup, content="three")

        assert failure_messages(failed) == ["APIError: rejected"]
        assert followup.chat == [SECOND_ANSWER]

    @pytest.mark.looptime(resolution=binary_clock_resolution())
    async def test_an_abort_that_never_returns_still_reports_the_error(
        self, make_adapter, tools, failed: FakeAgentTools
    ) -> None:
        aborting = Hold()
        client = FailingRunnerClient(REJECTED, abort_gate=aborting)
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)

        await deliver_followup(adapter, failed, content="two")

        assert failure_messages(failed) == ["APIError: rejected"]
        assert adapter.backend_turns.blocker("room-1") is None

    @pytest.mark.parametrize(
        "unreachable", [False, True], ids=["aborted", "abort-fails"]
    )
    async def test_a_user_stop_during_the_cleanup_leaves_the_next_message_answered(
        self,
        make_adapter,
        tools,
        failed: FakeAgentTools,
        followup: FakeAgentTools,
        unreachable: bool,
    ) -> None:
        aborting = Hold()
        client = FailingRunnerClient(
            REJECTED, abort_gate=aborting, unreachable=unreachable
        )
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)
        async with (
            background(deliver_followup(adapter, failed, content="two")) as turn,
            aborting,
        ):
            # The runtime cancels the message's handler, then tells the adapter.
            turn.cancel()
            await asyncio.wait({turn})
            await adapter.on_interrupt("room-1", ControlMode.STOP)
        await adapter.backend_turns.drain()
        await publish_events(client)

        await deliver_followup(adapter, followup, content="three")

        assert client.aborted_sessions == ["sess-1"]
        assert (failed.chat, failure_messages(failed)) == ([], [])
        assert followup.chat == [SECOND_ANSWER]

    @pytest.mark.parametrize(
        "later",
        [event_session_error("sess-1", "stack trace"), ABORTED],
        ids=["session-error", "aborted-message"],
    )
    async def test_a_second_error_for_the_prompt_does_not_replace_the_first(
        self, make_adapter, tools, failed: FakeAgentTools, later: RawOpencodeEvent
    ) -> None:
        """OpenCode reports an unknown model, goes idle, then reports the crash."""
        aborting = Hold()
        client = FailingRunnerClient(REJECTED, abort_gate=aborting)
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)

        async with background(deliver_followup(adapter, failed, content="two")) as turn:
            async with aborting:
                await publish_events(client, later)
            await turn

        assert failure_messages(failed) == ["APIError: rejected"]

    async def test_the_error_that_ends_the_turn_replaces_one_that_did_not(
        self, make_adapter, tools, failed: FakeAgentTools
    ) -> None:
        adapter = make_adapter(FailingRunnerClient(OVERFLOW, REJECTED))
        await run_single_turn(adapter, tools)

        await deliver_followup(adapter, failed, content="two")

        assert failure_messages(failed) == ["APIError: rejected"]

    async def test_an_approval_reply_that_fails_later_does_not_replace_the_error(
        self, make_adapter, tools, failed: FakeAgentTools
    ) -> None:
        aborting, replying = Hold(), Hold()
        client = FailingRunnerClient(
            PARKED_ASK,
            replying.arrived,
            REJECTED,
            abort_gate=aborting,
        )
        client.failing_reply = replying
        adapter = make_adapter(client)
        await run_single_turn(adapter, tools)
        await deliver_followup(adapter, failed, content="two")
        turn = await room_turn(adapter)

        async with background(approve(adapter)) as approval:
            async with aborting, replying:
                pass
            await approval
        await turn_finished(turn)

        assert failure_messages(failed) == ["APIError: rejected"]

    @pytest.mark.parametrize(
        "recovery",
        [
            [RETRYING],
            [
                OVERFLOW,
                event_user_message_updated("sess-1", "compact"),
                event_message_updated(
                    "sess-1", "summary", parent_id="compact", summary=True
                ),
                event_user_message_updated("sess-1", "continue"),
            ],
        ],
        ids=["retried", "compacted"],
    )
    async def test_an_error_opencode_recovers_from_ends_nothing(
        self,
        make_adapter,
        tools,
        followup: FakeAgentTools,
        recovery: list[RawOpencodeEvent],
    ) -> None:
        client = FakeOpencodeClient(
            prompt_event_sequences=[
                [*recovery, *model_answer("msg-1", FIRST_ANSWER)],
                model_answer("msg-2", SECOND_ANSWER),
            ]
        )
        adapter = make_adapter(client)

        await run_single_turn(adapter, tools)
        await deliver_followup(adapter, followup, content="two")

        assert (tools.chat, followup.chat) == ([FIRST_ANSWER], [SECOND_ANSWER])
        assert failure_messages(tools) == []
        assert client.aborted_sessions == []
