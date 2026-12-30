"""A room whose Letta agent was stopped mid-tool answers its next message."""

from __future__ import annotations

import pytest

from band.core.types import AdapterFeatures, Capability
from band.runtime.sessionconfig import SessionConfig
from tests.e2e.baseline.agents import Adapter, per_adapter
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.sample_agents import unique_marker
from tests.e2e.baseline.timeouts import slow_turn_budget
from tests.e2e.baseline.toolkit.activity import ActivityCapture
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.heldtask import HeldTaskCreate
from tests.e2e.baseline.toolkit.provisioning import AdapterCell
from tests.e2e.baseline.toolkit.user_ops import UserOps

BUDGET = slow_turn_budget(BaselineSettings().e2e_timeout, barriers=6)
PROMPT = (
    "For each request create a new task with band_create_task, then report the "
    "complete id that call returned using band_send_message. An earlier task's "
    "id cannot answer a new request."
)


def create_instruction(subject: str) -> str:
    return (
        f"Create a task with the exact subject {subject} on this room's board. "
        "Report only its id to this room."
    )


class TestLettaStop:
    @per_adapter(Adapter.LETTA)
    @pytest.mark.timeout(extra=BUDGET.extra_s)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_a_followup_is_answered_without_the_stopped_result(
        self,
        cell: AdapterCell,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """The follow-up arrives while Letta is still inside the stopped call.

        Resuming delivers the stopped message again, so a new task for it is
        expected; the id its stopped call returned is not.
        """
        identity = await cell.provision()
        room = await cell.resources.provision_room(
            title="e2e-letta-stop", participants=[identity.id]
        )
        observed = ActivityCapture(deadline_s=BUDGET.deadline_s)
        held = HeldTaskCreate(deadline_s=BUDGET.deadline_s)
        stopped, followup = unique_marker("stopped"), unique_marker("followup")
        async with (
            reply_capture(room, deadline_s=BUDGET.deadline_s) as capture,
            cell.run_as_with_handle(
                identity,
                prompt=PROMPT,
                features=AdapterFeatures(capabilities={Capability.TASKS}),
                link_factory=held.link(observed),
                session_config=SessionConfig(
                    max_working_state_seconds=None, max_cycle_seconds=None
                ),
            ),
            held.releasing_on_exit(),
        ):
            await user_ops.send_message(
                room,
                create_instruction(stopped),
                mention_id=identity.id,
                mention_name=identity.name,
            )
            await held.wait(held.first.entered, phase="first create answered")

            stopping = observed.cursor()
            await user_ops.stop_agent(room)
            control = await observed.control(room, since=stopping, agent_id=identity.id)
            await observed.control_finished(control)

            await user_ops.play_agent(room)
            sent = await user_ops.send_message(
                room,
                create_instruction(followup),
                mention_id=identity.id,
                mention_name=identity.name,
            )
            held.first.release.set()

            await capture.wait_for_processed(sent, identity.id)
            await capture.wait_until(
                lambda messages: any(
                    task_id in message.content
                    for message in messages
                    for task_id in held.ids.get(followup, [])
                )
            )
            capture.messages.from_sender(identity.id).assert_contains_none(
                [held.ids[stopped][0]]
            )
