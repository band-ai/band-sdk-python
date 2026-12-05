"""Real task-board dispatch and persisted read-back across two room turns."""

from __future__ import annotations

from typing import TypeVar

import pytest
from band_rest.agent_api_chat_tasks.types import (
    GetChatTaskHistoryResponse,
    ListChatTasksResponse,
)
from band_rest.types import Board, Task
from pydantic import BaseModel

from band.core.protocols import AgentToolsProtocol
from band.core.task_types import TaskAssignmentStatus
from tests.e2e.baseline.agents import Lane, lane
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.delivery import ScriptedTurnAdapter
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.observations import TaskTool
from tests.e2e.baseline.toolkit.provisioning import ResourceManager, running_agent
from tests.e2e.baseline.toolkit.user_ops import UserOps

Result = TypeVar("Result", bound=BaseModel)


async def call_task_tool(
    tools: AgentToolsProtocol,
    name: TaskTool,
    response_type: type[Result],
    **arguments: str,
) -> Result:
    result = await tools.execute_tool_call_structured(name, arguments)
    assert result.ok, result.error_message
    return response_type.model_validate(result.value)


class TestTaskLifecycle:
    @lane(Lane.CORE)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_task_updates_persist_to_the_next_turn(
        self,
        resource_manager: ResourceManager,
        baseline_settings: BaselineSettings,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        agent = await resource_manager.provision_agent("task-board")
        room_id = await resource_manager.provision_room(participants=[agent.id])
        subject = "Verify the task lifecycle"

        async def write_task(tools: AgentToolsProtocol) -> None:
            task = await call_task_tool(tools, TaskTool.CREATE, Task, subject=subject)
            await call_task_tool(
                tools,
                TaskTool.UPDATE,
                Task,
                id=task.id,
                status=TaskAssignmentStatus.IN_PROGRESS,
            )
            await call_task_tool(
                tools,
                TaskTool.UPDATE,
                Task,
                id=task.id,
                status=TaskAssignmentStatus.COMPLETED,
            )
            await tools.no_reply("The task updates are complete.")

        async def read_task(tools: AgentToolsProtocol) -> None:
            listed = await call_task_tool(tools, TaskTool.LIST, ListChatTasksResponse)
            assert [task.subject for task in listed.data] == [subject]
            task_id = listed.data[0].id
            task = await call_task_tool(tools, TaskTool.GET, Task, id=task_id)
            assert (task.id, task.subject, task.overall_status) == (
                task_id,
                subject,
                TaskAssignmentStatus.COMPLETED,
            )
            history = await call_task_tool(
                tools, TaskTool.GET_HISTORY, GetChatTaskHistoryResponse, id=task_id
            )
            assert [
                event.payload["status"]["to"]
                for event in history.data
                if event.event == "status_changed"
            ] == [TaskAssignmentStatus.IN_PROGRESS, TaskAssignmentStatus.COMPLETED]
            board = await call_task_tool(tools, TaskTool.GET_BOARD, Board)
            assert board.chat_room_id == room_id
            await tools.no_reply("The persisted task and board were verified.")

        async with (
            reply_capture(room_id) as capture,
            running_agent(
                agent, ScriptedTurnAdapter(write_task, read_task), baseline_settings
            ),
        ):
            for request in (
                "Create and complete the task.",
                "Read the completed task.",
            ):
                mid = await user_ops.send_message(
                    room_id, request, mention_id=agent.id, mention_name=agent.name
                )
                await capture.wait_for_processed(mid, agent.id)
