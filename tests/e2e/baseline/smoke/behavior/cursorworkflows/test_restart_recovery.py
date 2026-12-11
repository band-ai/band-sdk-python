"""Cursor rooms keep their own work and history across an agent restart."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from band.client.streaming import DeliveryStatus
from band.core.types import Capability
from tests.e2e.baseline.agents import Adapter, per_adapter
from tests.e2e.baseline.smoke.behavior.cursorworkflows.kit import (
    NOTE_FILE,
    RECOVERY_BUDGET,
    agent_setup,
    store_completion_memory,
    stored_memories,
)
from tests.e2e.baseline.smoke.samples.acpsessions import room_session_id
from tests.e2e.baseline.smoke.samples.approvals import cursor_test_adapter
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import AdapterCell, running_agent
from tests.e2e.baseline.toolkit.user_ops import UserOps

if TYPE_CHECKING:
    from band.adapters.cursor_acp import CursorACPAdapter


class TestCursorRestartRecovery:
    @per_adapter(Adapter.CURSOR_ACP)
    @pytest.mark.timeout(extra=RECOVERY_BUDGET.extra_s)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_sequential_rooms_keep_their_work_after_restart(
        self,
        cell: AdapterCell,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
        tmp_path: Path,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> None:
        identity = await cell.provision(label="cursor-recovery")
        rooms = [
            await cell.resources.provision_room(
                title=f"e2e-cursor-recovery-{index}", participants=[identity.id]
            )
            for index in range(2)
        ]
        workspaces = {
            room: (tmp_path / str(index)).resolve() for index, room in enumerate(rooms)
        }
        for path in workspaces.values():
            path.mkdir()
        notes = dict(
            zip(rooms, ("Update the handbook", "Schedule the training"), strict=True)
        )
        setup = replace(
            agent_setup(tmp_path.resolve(), RECOVERY_BUDGET, tmp_path_factory),
            approval="auto_accept",
        )

        def adapter() -> CursorACPAdapter:
            return cursor_test_adapter(
                cell.settings,
                setup,
                workspace_for_room=lambda room_id: str(workspaces[room_id]),
                custom_section="Work only in the current room workspace. Keep replies short.",
                capabilities={Capability.MEMORY},
            )

        handled: dict[str, str] = {}
        native_ids: dict[str, str] = {}
        task_ids: dict[str, list[str]] = {}
        async with running_agent(identity, adapter(), cell.settings):
            for expected_count, room_id in enumerate(rooms, start=1):
                note = notes[room_id]
                async with reply_capture(room_id) as capture:
                    mid = await user_ops.send_message(
                        room_id,
                        f"Create {NOTE_FILE} in this room's workspace containing the "
                        f"line {note!r}. {store_completion_memory(note)}",
                        mention_id=identity.id,
                        mention_name=identity.name,
                    )
                    await capture.wait_for_processed(
                        mid, identity.id, deadline_s=RECOVERY_BUDGET.deadline_s
                    )
                    assert (workspaces[room_id] / NOTE_FILE).read_text().strip() == note
                    stored = await stored_memories(capture, identity)
                    assert len(stored) == expected_count
                    assert len(stored.where(content=note)) == 1
                    tasks = await capture.tasks(sender_id=identity.id)
                    native_ids[room_id] = room_session_id(tasks, room_id)
                    task_ids[room_id] = [task.id for task in tasks]
                    handled[room_id] = mid

        assert len(set(native_ids.values())) == len(rooms)
        offline = {
            room_id: await user_ops.send_message(
                room_id,
                "Reply with a brief acknowledgement without changing files or memories.",
                mention_id=identity.id,
                mention_name=identity.name,
            )
            for room_id in rooms
        }
        async with (
            reply_capture(rooms[0]) as first,
            reply_capture(rooms[1]) as second,
        ):
            captures = dict(zip(rooms, (first, second), strict=True))
            async with running_agent(identity, adapter(), cell.settings):
                for room_id in rooms:
                    capture = captures[room_id]
                    await capture.wait_for_reply(
                        offline[room_id],
                        identity.id,
                        deadline_s=RECOVERY_BUDGET.deadline_s,
                    )
                    tasks = await capture.tasks(sender_id=identity.id)
                    assert (
                        room_session_id(tasks.excluding(*task_ids[room_id]), room_id)
                        == native_ids[room_id]
                    )
            stored = await stored_memories(first, identity)
            assert len(stored) == len(rooms)
            for room_id in rooms:
                assert DeliveryStatus.PROCESSING not in captures[
                    room_id
                ].delivery_history(handled[room_id], identity.id)
                note = notes[room_id]
                assert len(stored.where(content=note)) == 1
                assert (workspaces[room_id] / NOTE_FILE).read_text().strip() == note
