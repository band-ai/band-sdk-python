"""Carry review feedback into the second Devin turn in the same ACP session."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from band.integrations.acp.client_runtime import ACPRuntime
from tests.example_agents.devin.kit import runner
from tests.integrations.acp.acp_toolkit.agent import EXIT_RECORD, FakeACPAgent
from tests.integrations.acp.acp_toolkit.harness import spawn_in_process

DRAFT = "[review ABC] Rate limit with HTTP 503."
FEEDBACK = "CHANGES ABC use HTTP 429 and Retry-After with a delay in seconds."


class TestAcp:
    @pytest.mark.asyncio
    async def test_revises_with_feedback_in_one_session(self, tmp_path: Path) -> None:
        reviewer = FakeACPAgent()
        replies = iter([FEEDBACK, "APPROVED ABC HTTP 429 with Retry-After"])

        @reviewer.on_prompt
        async def review(agent: FakeACPAgent, session: str) -> None:
            await agent.say(session, next(replies))

        revision = "[revision ABC] HTTP 429 with Retry-After in seconds."
        turn = AsyncMock(side_effect=[DRAFT, revision])
        runtime = ACPRuntime(
            command=["example"], spawn_process=spawn_in_process(reviewer)
        )

        await runner.acp(tmp_path, "ABC", runtime, turn)

        draft, followup = turn.await_args_list
        assert "[review ABC]" in draft.args[0]
        assert FEEDBACK in followup.args[0]
        assert "[revision ABC]" in followup.args[0]
        assert followup.kwargs == {"followup": True}
        assert reviewer.prompt_texts() == [DRAFT, revision]
        [session] = reviewer.session_ids()
        assert reviewer.closed_sessions == [session]
        assert reviewer.lifecycle == [EXIT_RECORD]

    @pytest.mark.asyncio
    async def test_interrupted_feedback_cannot_trigger_revision(
        self, tmp_path: Path
    ) -> None:
        reviewer = FakeACPAgent().will_say(FEEDBACK).stops_with("cancelled")
        runtime = ACPRuntime(
            command=["example"], spawn_process=spawn_in_process(reviewer)
        )
        turn = AsyncMock(side_effect=[DRAFT])

        with pytest.raises(RuntimeError, match="cancelled"):
            await runner.acp(tmp_path, "ABC", runtime, turn)

        assert turn.await_count == 1
        assert reviewer.prompt_texts() == [DRAFT]
        assert reviewer.closed_sessions == reviewer.session_ids()
        assert reviewer.lifecycle == [EXIT_RECORD]

    @pytest.mark.asyncio
    async def test_rejected_revision_closes_the_session(self, tmp_path: Path) -> None:
        reviewer = FakeACPAgent().will_say(FEEDBACK)
        runtime = ACPRuntime(
            command=["example"], spawn_process=spawn_in_process(reviewer)
        )
        revision = "[revision ABC] HTTP 429 without Retry-After."
        turn = AsyncMock(side_effect=[DRAFT, revision])

        with pytest.raises(ValueError, match="returned CHANGES ABC"):
            await runner.acp(tmp_path, "ABC", runtime, turn)

        assert reviewer.prompt_texts() == [DRAFT, revision]
        assert reviewer.closed_sessions == reviewer.session_ids()
        assert reviewer.lifecycle == [EXIT_RECORD]
