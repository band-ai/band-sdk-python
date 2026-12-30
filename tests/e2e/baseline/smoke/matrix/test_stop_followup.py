"""Work that a STOP abandoned never reaches the same room's next turn."""

from __future__ import annotations

import pytest

from band.core.types import AdapterFeatures, Emit
from band.runtime.sessionconfig import SessionConfig
from tests.e2e.baseline.agents import (
    Adapter,
    ExcludedAdapter,
    not_applicable,
    per_adapter,
)
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.timeouts import slow_turn_budget
from tests.e2e.baseline.toolkit.activity import ActivityCapture
from tests.e2e.baseline.toolkit.activitywork import (
    ACTIVITY_PROMPT,
    ActivityWork,
    Operation,
)
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import AdapterCell
from tests.e2e.baseline.toolkit.user_ops import UserOps
from tests.example_agents.anthropic.peer import shared_api

BUDGET = slow_turn_budget(BaselineSettings().e2e_timeout, barriers=7)
OWNS_CALLS_BY_TURN = (
    Adapter.OPENCODE,
    Adapter.CURSOR_ACP,
    Adapter.COPILOT_ACP,
    Adapter.OMP_ACP,
    Adapter.COPILOT_SDK,
    Adapter.NOOA,
)
EXCLUDED = (
    ExcludedAdapter(Adapter.LETTA, "a stop closes the room for good (INT-2110)"),
    *not_applicable(
        (*OWNS_CALLS_BY_TURN, Adapter.LETTA),
        "not among the adapters that check which turn owns a late tool call",
    ),
)


class TestStopFollowup:
    @per_adapter(exclude=EXCLUDED)
    @pytest.mark.timeout(extra=BUDGET.extra_s)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_a_stopped_tool_result_never_reaches_the_next_turn(
        self,
        cell: AdapterCell,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """The stopped turn's tool returns while the next turn is at work."""
        identity = await cell.provision()
        room = await cell.resources.provision_room(
            title="e2e-stop-followup", participants=[identity.id]
        )
        observed = ActivityCapture(deadline_s=BUDGET.deadline_s)
        async with shared_api() as (client, base_url, _):
            work = ActivityWork(client, base_url, deadline_s=BUDGET.deadline_s)
            async with (
                reply_capture(room, deadline_s=BUDGET.deadline_s) as capture,
                cell.run_as_with_handle(
                    identity,
                    prompt=ACTIVITY_PROMPT,
                    features=AdapterFeatures(emit=frozenset({Emit.TOOL_CALLS})),
                    tools=[work.tool],
                    link_factory=observed.link,
                    session_config=SessionConfig(
                        max_working_state_seconds=None, max_cycle_seconds=None
                    ),
                ),
                work.releasing_on_exit(),
            ):
                await user_ops.send_message(
                    room,
                    work.instruction(Operation.A),
                    mention_id=identity.id,
                    mention_name=identity.name,
                )
                await work.entered(Operation.A)

                stopping = observed.cursor()
                await user_ops.stop_agent(room)
                control = await observed.control(
                    room, since=stopping, agent_id=identity.id
                )
                await observed.control_finished(control)

                await user_ops.play_agent(room)
                resumed = capture.messages.snapshot()
                followup = await user_ops.send_message(
                    room,
                    work.instruction(Operation.B),
                    mention_id=identity.id,
                    mention_name=identity.name,
                )
                await work.entered(Operation.B)
                work[Operation.A].release.set()
                await work.settled(Operation.A)
                work[Operation.B].release.set()
                await work.completed(Operation.B)

                replies = await capture.wait_for_reply(
                    followup, identity.id, since=resumed
                )
                replies.assert_contains_exact(work[Operation.B].result)
                capture.messages.from_sender(identity.id).assert_contains_none(
                    [work[Operation.A].result]
                )
