"""Slack progress is written only while the wrapped turn may still act."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from band.core.turn_lifecycle import TaskRole, TurnTask, bind_turn_task, resource_tools
from band.integrations.slack.adapter import (
    SLACK_SEND_MESSAGE_TOOL_NAME,
    SlackTeeingTools,
)
from band.integrations.slack.types import SlackRoomBinding
from band.runtime.execution.cycle import TurnScope
from band.runtime.tools import AgentTools, BandTool, ToolCallOutcome
from tests.integrations.slack.wrappingkit import _make_band_tools
from tests.toolkit.tasks import background

CREATED = SimpleNamespace(data={"id": "event-1"})
THOUGHT = {"content": "working", "message_type": "thought"}


@dataclass
class ProgressTurn:
    """A Slack-wrapped turn whose worker can be revoked."""

    tools: SlackTeeingTools
    slack: AsyncMock
    worker: TurnTask

    @property
    def writes(self) -> tuple[int, int]:
        """How many progress posts and updates reached Slack."""
        return (
            self.slack.chat_postMessage.await_count,
            self.slack.chat_update.await_count,
        )


def slack_client() -> AsyncMock:
    slack = AsyncMock()
    slack.chat_postMessage = AsyncMock(return_value={"ok": True, "ts": "1.1"})
    return slack


def tee(
    wrap: AgentTools, slack: AsyncMock, *, progress: bool = True
) -> SlackTeeingTools:
    return SlackTeeingTools(
        wrap=wrap,
        slack=slack,
        binding=SlackRoomBinding(app_slug="dev", channel="C", thread_ts="1.0"),
        show_tool_progress=progress,
    )


@pytest.fixture
async def turn() -> AsyncIterator[ProgressTurn]:
    base = _make_band_tools()
    accepts_events(base)
    base._scope = TurnScope(control_revision=0)
    base._scope.admit()
    slack = slack_client()
    async with background(asyncio.Event().wait()) as task:
        worker = bind_turn_task(base, task, role=TaskRole.RESOURCE)
        yield ProgressTurn(tee(resource_tools(base, worker), slack), slack, worker)


def accepts_events(tools: AgentTools) -> None:
    """Answer the platform's event endpoint with a created event."""
    tools.rest.agent_api_events.create_agent_chat_event.return_value = CREATED


def revoke_during(turn: ProgressTurn, error: Exception | None) -> None:
    """Revoke the worker while its tool runs, which then finishes or fails."""

    async def create_event(**_: object) -> object:
        turn.worker.terminate()
        if error is not None:
            raise error
        return CREATED

    turn.tools.rest.agent_api_events.create_agent_chat_event.side_effect = create_event


class TestProgressAuthority:
    async def test_a_live_turn_posts_then_updates(self, turn: ProgressTurn) -> None:
        outcome = await turn.tools.execute_tool_call_structured(
            BandTool.SEND_EVENT, THOUGHT
        )

        assert outcome.ok
        assert turn.writes == (1, 1)

    async def test_a_retired_worker_writes_nothing(self, turn: ProgressTurn) -> None:
        turn.worker.terminate()

        with pytest.raises(asyncio.CancelledError):
            await turn.tools.execute_tool_call_structured(BandTool.SEND_EVENT, THOUGHT)

        assert turn.writes == (0, 0)
        assert turn.tools._plan.tasks == []

    async def test_a_worker_retired_while_its_post_is_sent_starts_no_tool(
        self, turn: ProgressTurn
    ) -> None:
        async def post(**_: object) -> dict[str, str]:
            turn.worker.terminate()
            return {"ts": "1.1"}

        turn.slack.chat_postMessage.side_effect = post

        with pytest.raises(asyncio.CancelledError):
            await turn.tools.execute_tool_call_structured(BandTool.SEND_EVENT, THOUGHT)

        assert turn.writes == (1, 0)
        turn.tools.rest.agent_api_events.create_agent_chat_event.assert_not_awaited()

    @pytest.mark.parametrize(
        "error", [None, RuntimeError("rejected")], ids=["finishes", "fails"]
    )
    async def test_a_worker_retired_mid_tool_keeps_its_outcome_without_an_update(
        self, turn: ProgressTurn, error: Exception | None
    ) -> None:
        revoke_during(turn, error)

        outcome = await turn.tools.execute_tool_call_structured(
            BandTool.SEND_EVENT, THOUGHT
        )

        assert isinstance(outcome, ToolCallOutcome)
        assert outcome.ok is (error is None)
        assert turn.writes == (1, 0)

    async def test_a_live_failure_is_shown(self, turn: ProgressTurn) -> None:
        outcome = await turn.tools.execute_tool_call_structured(
            BandTool.SEND_EVENT, {"content": "no type"}
        )

        assert not outcome.ok
        assert turn.writes == (1, 1)

    async def test_a_retired_worker_cannot_reply_in_the_thread(
        self, turn: ProgressTurn
    ) -> None:
        turn.worker.terminate()

        with pytest.raises(asyncio.CancelledError):
            await turn.tools.execute_tool_call_structured(
                SLACK_SEND_MESSAGE_TOOL_NAME, {"content": "late"}
            )

        assert turn.writes == (0, 0)

    async def test_disabled_progress_still_refuses_a_retired_worker(
        self, turn: ProgressTurn
    ) -> None:
        base = _make_band_tools()
        base._scope = turn.tools._scope
        silent = tee(resource_tools(base, turn.worker), turn.slack, progress=False)
        turn.worker.terminate()

        with pytest.raises(asyncio.CancelledError):
            await silent.execute_tool_call_structured(BandTool.SEND_EVENT, THOUGHT)

        assert turn.writes == (0, 0)

    async def test_an_unscoped_slack_turn_shows_progress(self) -> None:
        slack, base = slack_client(), _make_band_tools()
        accepts_events(base)
        tools = tee(base, slack)

        outcome = await tools.execute_tool_call_structured(BandTool.SEND_EVENT, THOUGHT)

        assert outcome.ok
        assert (slack.chat_postMessage.await_count, slack.chat_update.await_count) == (
            1,
            1,
        )
