"""A Cursor question or plan is answered only while its prompt runs."""

from __future__ import annotations

import pytest

from tests.integrations.acp.acp_toolkit import DEFAULT_ROOM, FakeACPAgent
from tests.integrations.acp.acp_toolkit.agent import Gate
from tests.integrations.acp.roomownership.kit import (
    CANCELLED,
    HeldRecordTools,
    answer,
    ask_mode,
    cursor,
    decisions,
    holds_prompt,
    question_asked,
    question_token,
)
from tests.toolkit.tasks import background

pytestmark = pytest.mark.timeout(30)


class TestCursorLateRequests:
    """The prompt has ended, and the turn is still posting its resume record."""

    @pytest.mark.parametrize("plan_mode", ["auto_accept", "manual"])
    async def test_a_plan_after_the_prompt_is_cancelled(self, plan_mode: str) -> None:
        agent, tools = FakeACPAgent(), HeldRecordTools()
        async with (
            cursor(agent, plan_mode=plan_mode) as acp,
            background(acp.send("work", tools=tools)) as sending,
        ):
            await tools.recording.received.wait()
            plan = await agent.ask_cursor_plan(acp.session_id(DEFAULT_ROOM), "late")
            tools.recording.release.set()
            await sending

        assert plan == CANCELLED
        assert decisions(tools.reply) == []

    @pytest.mark.parametrize("question_mode", ["auto_first", "manual"])
    async def test_a_question_after_the_prompt_is_cancelled(
        self, question_mode: str
    ) -> None:
        agent, tools = FakeACPAgent(), HeldRecordTools()
        async with (
            cursor(agent, question_mode=question_mode) as acp,
            background(acp.send("work", tools=tools)) as sending,
        ):
            await tools.recording.received.wait()
            result = await ask_mode(agent, acp.session_id(DEFAULT_ROOM))
            tools.recording.release.set()
            await sending

        assert result == CANCELLED
        assert decisions(tools.reply) == []

    async def test_a_question_whose_prompt_ends_before_it_is_posted_stays_unposted(
        self,
    ) -> None:
        agent, addressing = FakeACPAgent(), Gate()
        tools, prompting = HeldRecordTools(addressing), holds_prompt(agent, 1)
        async with (
            cursor(agent) as acp,
            background(acp.send("work", tools=tools)) as sending,
        ):
            await prompting.received.wait()
            async with background(
                ask_mode(agent, acp.session_id(DEFAULT_ROOM))
            ) as asking:
                await addressing.received.wait()
                prompting.release.set()
                await tools.recording.received.wait()
                addressing.release.set()
                result = await asking
            tools.recording.release.set()
            await sending

        assert result == CANCELLED
        assert decisions(tools.reply) == []

    async def test_an_answer_after_the_prompt_never_reaches_cursor(self) -> None:
        """The question was posted while the prompt ran."""
        agent, tools = FakeACPAgent(), HeldRecordTools()
        prompting = holds_prompt(agent, 1)
        async with (
            cursor(agent) as acp,
            background(acp.send("work", tools=tools)) as sending,
        ):
            await prompting.received.wait()
            async with background(
                ask_mode(agent, acp.session_id(DEFAULT_ROOM))
            ) as asking:
                await question_asked(tools.reply)
                prompting.release.set()
                await tools.recording.received.wait()
                await acp.send(answer(question_token(tools.reply), "plan"))
                result = await asking
            tools.recording.release.set()
            await sending

        assert result == CANCELLED
