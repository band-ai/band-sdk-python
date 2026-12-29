from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from band.platform.event import PlatformEvent
from band.runtime.activity import permission_wait
from band.runtime.activity.toolactivity import start_tool_activity
from band.runtime.execution import ExecutionContext
from band.runtime.tools.agent import AgentTools
from tests.activitysupport import IDLE_BODY, REASONING_BODY, tool_body
from tests.runtime.activityownership.kit import ActivityPlatform, deliver_event
from tests.support.events import make_message_event

CAP_SECONDS = 10.0
# Keep-alives at 3, 6 and 9 s; the one due at 12 s finds the cap passed.
LONG_TOOL_SECONDS = 15.0


@pytest.mark.looptime
class TestDetailCap:
    async def test_no_detail_is_reported_past_the_cap_until_the_turn_ends(
        self,
        execution: Callable[..., ExecutionContext],
        activity_platform: ActivityPlatform,
    ) -> None:
        async def handler(ctx: ExecutionContext, event: PlatformEvent) -> None:
            tools = AgentTools.from_context(ctx)
            await activity_platform.shown(start_tool_activity(tools, "bash", "Bash"))
            await asyncio.sleep(LONG_TOOL_SECONDS)
            with permission_wait(tools):
                await start_tool_activity(tools, "edit", "Edit")

        ctx = execution(handler, max_working_state_seconds=CAP_SECONDS)
        await deliver_event(ctx, make_message_event())
        assert activity_platform.activity_bodies == [
            REASONING_BODY,
            *[tool_body("Bash")] * 4,
            IDLE_BODY,
        ]
