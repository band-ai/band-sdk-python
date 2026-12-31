"""The session that replaces a stopped one learns what the room already knew."""

from __future__ import annotations

import pytest

from tests.integrations.acp.acp_toolkit import (
    FakeACPAgent,
    TranscriptTools,
    acp_adapter,
    fake_agent_config,
)
from tests.integrations.acp.toolownership.kit import (
    HeldPrompts,
    finish_turn,
    prompted,
    room_history,
    stop_confirmed,
)

pytestmark = pytest.mark.timeout(60)


class TestReplacementSeeding:
    """A room's first prompt completes, and its second is stopped."""

    async def test_it_receives_the_newest_history_and_the_roster(self) -> None:
        """The room's history is longer than one page, and its roster was last
        sent to the stopped session."""
        agent, tools = FakeACPAgent(), TranscriptTools()
        tools.set_room_context(room_history(80))
        prompts = HeldPrompts(agent)
        async with acp_adapter(agent, fake_agent_config()) as acp:
            await finish_turn(acp, prompts, "first")
            async with prompted(acp, prompts, "stopped") as stopped:
                await stop_confirmed(acp, stopped)
            await finish_turn(acp, prompts, "next", tools=tools)

        prompt = agent.prompt_texts()[-1]
        assert ("line-001" in prompt, "line-080" in prompt) == (True, True)
        assert "@alice" in prompt

    async def test_it_is_replaced_again_when_the_history_was_unreadable(self) -> None:
        """The agent still answers, and the next prompt carries the history."""
        agent = FakeACPAgent()
        unreadable, readable = TranscriptTools(), TranscriptTools()
        unreadable.fetch_room_context_error = ConnectionError("platform unreachable")
        readable.set_room_context(room_history(1))
        prompts = HeldPrompts(agent)
        async with acp_adapter(agent, fake_agent_config()) as acp:
            await finish_turn(acp, prompts, "first")
            async with prompted(acp, prompts, "stopped") as stopped:
                await stop_confirmed(acp, stopped)
            await finish_turn(acp, prompts, "next", tools=unreadable)
            await finish_turn(acp, prompts, "after", tools=readable)

        without, with_history = agent.prompt_texts()[-2:]
        assert ("line-001" in without, "line-001" in with_history) == (False, True)
