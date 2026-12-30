"""A stopped room can be resumed, and answers its next message."""

from __future__ import annotations

import pytest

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

BUDGET = slow_turn_budget(BaselineSettings().e2e_timeout, barriers=8)
SAMPLED = (
    Adapter.OPENCODE,
    Adapter.CURSOR_ACP,
    Adapter.COPILOT_ACP,
    Adapter.OMP_ACP,
    Adapter.COPILOT_SDK,
    Adapter.NOOA,
    Adapter.ANTIGRAVITY_ACP,
)
EXCLUDED = (
    ExcludedAdapter(
        Adapter.LETTA, "takes no custom tool to hold; its own smoke covers the stop"
    ),
    *not_applicable(
        (*SAMPLED, Adapter.LETTA),
        "stop and resume runs live on a sample of the session-keeping adapters",
    ),
)


class TestStopFollowup:
    @per_adapter(exclude=EXCLUDED)
    @pytest.mark.timeout(extra=BUDGET.extra_s)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_a_resumed_room_answers_without_the_stopped_result(
        self,
        cell: AdapterCell,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """The stop lands while the first message's tool call is held.

        Resuming delivers that message again before the follow-up, so replies
        about it are expected; its stopped call's result is not.
        """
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
                work[Operation.A].release.set()
                await work.settled(Operation.A)

                await user_ops.play_agent(room)
                followup = await user_ops.send_message(
                    room,
                    work.instruction(Operation.B),
                    mention_id=identity.id,
                    mention_name=identity.name,
                )
                await work.entered(Operation.B)
                work[Operation.B].release.set()
                await work.completed(Operation.B)

                await capture.wait_for_processed(followup, identity.id)
                answer = work[Operation.B].result
                await capture.wait_until(
                    lambda messages: any(answer in m.content for m in messages)
                )
                capture.messages.from_sender(identity.id).assert_contains_none(
                    [work[Operation.A].result]
                )
