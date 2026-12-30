"""Antigravity's native tools are refused when the adapter declines them."""

from __future__ import annotations

from pathlib import Path

import pytest

from band.core.types import PermissionEventKey, metadata_to_dict
from band.workspaces import create_room_workspace_resolver
from tests.e2e.baseline.agents import Adapter, per_adapter
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.approvals import command_request
from tests.e2e.baseline.smoke.samples.sample_agents import (
    REPLY_PROMPT,
    unique_marker,
)
from tests.e2e.baseline.smoke.samples.sample_tools import EXECUTION_REPORTING
from tests.e2e.baseline.timeouts import slow_turn_budget
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import AdapterCell, running_agent
from tests.e2e.baseline.toolkit.user_ops import UserOps

BUDGET = slow_turn_budget(BaselineSettings().e2e_timeout, barriers=2)
# The argument Antigravity's own shell tool carries its command in.
NATIVE_COMMAND_ARG = "CommandLine"


class TestAntigravityNativePermissions:
    @per_adapter(Adapter.ANTIGRAVITY_ACP, prompt=REPLY_PROMPT, **EXECUTION_REPORTING)
    @pytest.mark.timeout(extra=BUDGET.extra_s)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_a_declined_shell_command_never_runs_and_the_turn_still_replies(
        self,
        cell: AdapterCell,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
        workspace_root: Path,
    ) -> None:
        """The matrix builder runs Antigravity with ``auto_decline``."""
        identity = await cell.provision()
        room = await cell.resources.provision_room(participants=[identity.id])
        workspace = create_room_workspace_resolver(workspace_root)
        target = Path(workspace(room)) / "declined.txt"
        marker, done = unique_marker("shell"), unique_marker("done")

        with cell.resources.track_running(identity.id):
            async with (
                running_agent(
                    identity, cell.build(workspace_for_room=workspace), cell.settings
                ),
                reply_capture(room, deadline_s=BUDGET.deadline_s) as capture,
            ):
                mid = await user_ops.send_message(
                    room,
                    command_request(marker, target, done=done),
                    mention_id=identity.id,
                    mention_name=identity.name,
                )
                await capture.wait_for_reply(mid, identity.id)
                await capture.wait_until(
                    lambda messages: any(done in m.content for m in messages)
                )
                calls = await capture.tool_calls(sender_id=identity.id)
                results = await capture.tool_results(sender_id=identity.id)

        attempts = {
            call.tool_call_id
            for call in calls
            if marker in call.args.get(NATIVE_COMMAND_ARG, "")
        }
        outcomes = [r for r in results if r.tool_call_id in attempts]
        assert attempts, "the model never tried the native shell command"
        assert {outcome.tool_call_id for outcome in outcomes} == attempts
        assert all(outcome.is_error for outcome in outcomes)
        # The adapter adds this outcome only when it found no reject option to choose.
        assert not any(
            PermissionEventKey.OUTCOME in metadata_to_dict(outcome.raw.metadata)
            for outcome in outcomes
        )
        assert not target.exists()
