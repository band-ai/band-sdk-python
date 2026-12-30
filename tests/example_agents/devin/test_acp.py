"""Only a tested fix can reach the reviewer for approval in the original session."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from band.integrations.acp.client_runtime import ACPRuntime
from tests.example_agents.devin.kit import runner
from tests.integrations.acp.acp_toolkit.agent import EXIT_RECORD, FakeACPAgent
from tests.integrations.acp.acp_toolkit.harness import spawn_in_process

FEEDBACK = "CHANGES ABC accept the limit and use HTTP 413 above it."
FIX = "def upload_status(size: int, limit: int) -> int:\n    return 201 if size <= limit else 413"


class TestAcp:
    @pytest.mark.asyncio
    async def test_reviews_the_executed_fix_in_one_session(
        self, tmp_path: Path
    ) -> None:
        reviewer = FakeACPAgent()
        replies = iter([f"@bridge {FEEDBACK}", "APPROVED ABC HTTP 413"])

        @reviewer.on_prompt
        async def review(agent: FakeACPAgent, session: str) -> None:
            await agent.say(session, next(replies))

        turn = AsyncMock(return_value=FIX)
        runtime = ACPRuntime(
            command=["example"], spawn_process=spawn_in_process(reviewer)
        )
        await runner.acp(tmp_path, "ABC", runtime, turn, AsyncMock())

        [prompt] = turn.await_args_list
        assert FEEDBACK in prompt.args[0]
        assert "@bridge" not in prompt.args[0]
        draft, revision = reviewer.prompt_texts()
        assert "[review ABC]" in draft
        assert "[201, 500, 500]" in draft
        assert runner.BROKEN in draft
        assert (
            revision
            == f"[revision ABC] Upload handler now returns [201, 201, 413] below, at and above the limit.\n{FIX}\n"
        )
        [session] = reviewer.session_ids()
        assert reviewer.closed_sessions == [session]
        assert reviewer.lifecycle == [EXIT_RECORD]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "code",
        [runner.BROKEN, FIX.replace("<=", "<")],
        ids=["server-error", "off-by-one"],
    )
    async def test_bad_fix_never_reaches_approval(
        self, tmp_path: Path, code: str
    ) -> None:
        reviewer = FakeACPAgent().will_say(FEEDBACK)
        runtime = ACPRuntime(
            command=["example"], spawn_process=spawn_in_process(reviewer)
        )
        with pytest.raises(ValueError, match="Upload checks failed"):
            await runner.acp(
                tmp_path, "ABC", runtime, AsyncMock(return_value=code), AsyncMock()
            )
        [draft] = reviewer.prompt_texts()
        assert "[review ABC]" in draft
        assert reviewer.closed_sessions == reviewer.session_ids()

    @pytest.mark.asyncio
    async def test_interrupted_feedback_cannot_trigger_devin(
        self, tmp_path: Path
    ) -> None:
        reviewer = FakeACPAgent().will_say(FEEDBACK).stops_with("cancelled")
        runtime = ACPRuntime(
            command=["example"], spawn_process=spawn_in_process(reviewer)
        )
        turn = AsyncMock()
        with pytest.raises(RuntimeError, match="cancelled"):
            await runner.acp(tmp_path, "ABC", runtime, turn)
        turn.assert_not_awaited()
        assert reviewer.closed_sessions == reviewer.session_ids()
        assert reviewer.lifecycle == [EXIT_RECORD]

    @pytest.mark.asyncio
    async def test_declining_execution_leaves_code_unrun(self, tmp_path: Path) -> None:
        reviewer = FakeACPAgent().will_say(FEEDBACK)
        runtime = ACPRuntime(
            command=["example"], spawn_process=spawn_in_process(reviewer)
        )
        turn = AsyncMock(return_value="open('ran','w').close()")
        with pytest.raises(SystemExit):
            await runner.acp(
                tmp_path, "ABC", runtime, turn, AsyncMock(side_effect=SystemExit)
            )
        assert not (tmp_path / "ran").exists()
        assert reviewer.closed_sessions == reviewer.session_ids()

    @pytest.mark.asyncio
    async def test_rejected_revision_closes_the_session(self, tmp_path: Path) -> None:
        reviewer = FakeACPAgent().will_say(FEEDBACK + " before I can say APPROVED ABC")
        runtime = ACPRuntime(
            command=["example"], spawn_process=spawn_in_process(reviewer)
        )
        with pytest.raises(ValueError, match="Expected APPROVED ABC"):
            await runner.acp(
                tmp_path, "ABC", runtime, AsyncMock(return_value=FIX), AsyncMock()
            )
        assert reviewer.closed_sessions == reviewer.session_ids()
        assert reviewer.lifecycle == [EXIT_RECORD]
