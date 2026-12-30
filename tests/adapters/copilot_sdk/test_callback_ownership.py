"""A warm session's callbacks act only for the turn whose prompt is running."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from band.client.streaming import ControlMode
from band.core.types import Emit
from band.integrations.copilot_sdk import ASK_USER_ROOM
from band.runtime.tools import BandTool
from tests.adapters.copilot_sdk.fakes import (
    QUESTION,
    FakeCopilotClient,
    FakeCopilotSession,
    HeldOperator,
    HeldRestTools,
    PromptHold,
    ToolSchemaFakeTools,
    call_tool,
    interrupt_when,
    make_started_adapter,
    requires_copilot_sdk,
    run_message,
)
from tests.framework_conformance.turnprobes import ToolCall
from tests.toolkit.tasks import background

pytestmark = requires_copilot_sdk

SEND = ToolCall(BandTool.SEND_MESSAGE, {"content": "late", "mentions": ["@alice"]})
CONTEXT = {"session_id": "native"}


class TestCallbackOwnership:
    async def test_an_idle_call_runs_and_reports_nothing(self) -> None:
        client = FakeCopilotClient()
        adapter = await make_started_adapter(client, emit=Emit.TOOL_CALLS)
        tools = ToolSchemaFakeTools()
        await run_message(adapter, tools)
        before = len(tools.events_sent)

        result = await call_tool(client.sessions[0], SEND)

        assert result.result_type == "failure"
        assert (tools.tool_calls, tools.events_sent[before:]) == ([], [])

    async def test_a_replaced_sessions_handler_cannot_reach_the_next_turn(self) -> None:
        """An unseeded session is replaced, and its successor's turn is running
        in the same room when the old session's handler is called."""
        held = PromptHold()
        late: list[Any] = []

        async def old_session_calls(session: FakeCopilotSession) -> None:
            del session
            late.append(await call_tool(client.sessions[0], SEND))

        client = FakeCopilotClient(turn_events=[held])
        adapter = await make_started_adapter(client, emit=Emit.TOOL_CALLS)
        turn = asyncio.create_task(run_message(adapter, ToolSchemaFakeTools()))
        await interrupt_when(turn, held.reached)
        await adapter.backend_turns.settled("room-1")
        await adapter.backend_turns.drain()
        client.turn_events[:] = [old_session_calls]
        successor = ToolSchemaFakeTools()
        await run_message(adapter, successor, is_session_bootstrap=False)

        assert len(client.sessions) == 2
        assert [result.result_type for result in late] == ["failure"]
        assert successor.tool_calls == []

    async def test_a_stop_while_the_call_is_reported_runs_no_tool(self) -> None:
        held = PromptHold()
        client = FakeCopilotClient(turn_events=[held])
        adapter = await make_started_adapter(client, emit=Emit.TOOL_CALLS)
        tools = HeldRestTools()
        tools.hold_reports = True
        async with background(run_message(adapter, tools)):
            await held.reached.wait()
            async with background(call_tool(client.sessions[0], SEND)) as calling:
                await tools.parked.wait()
                await adapter.on_interrupt("room-1", ControlMode.STOP)
                tools.released.set()
                result = await calling

        assert result.result_type == "failure"
        assert tools.tool_calls == []

    async def test_a_stop_before_the_handler_starts_asks_no_human(self) -> None:
        operator, held = HeldOperator(), PromptHold(after=1)
        client = FakeCopilotClient(turn_events=[held])
        adapter = await make_started_adapter(client, ask_user=operator)
        await run_message(adapter, ToolSchemaFakeTools())
        async with background(
            run_message(adapter, ToolSchemaFakeTools(), is_session_bootstrap=False)
        ):
            await held.reached.wait()
            await adapter.on_interrupt("room-1", ControlMode.STOP)
            asking = client.sessions[0].kwargs["on_user_input_request"]
            answer = asking(QUESTION, CONTEXT)

        assert operator.asked == 0
        assert answer["answer"] != "granted"

    async def test_an_answer_that_outlives_its_turn_is_not_granted(self) -> None:
        operator, held = HeldOperator(), PromptHold(after=1)
        client = FakeCopilotClient(turn_events=[held])
        adapter = await make_started_adapter(client, ask_user=operator)
        await run_message(adapter, ToolSchemaFakeTools())
        async with background(
            run_message(adapter, ToolSchemaFakeTools(), is_session_bootstrap=False)
        ):
            await held.reached.wait()
            asking = client.sessions[0].kwargs["on_user_input_request"]
            async with background(asking(QUESTION, CONTEXT)) as question:
                await operator.answering.arrived()
                await adapter.on_interrupt("room-1", ControlMode.STOP)
                operator.answering.released.set()
                answer = await question

        assert operator.asked == 1
        assert answer["answer"] != "granted"

    async def test_an_idle_question_reaches_no_room(self) -> None:
        client = FakeCopilotClient()
        adapter = await make_started_adapter(client, ask_user=ASK_USER_ROOM)
        tools = ToolSchemaFakeTools()
        await run_message(adapter, tools)
        before = list(tools.chat)

        ask: Callable[..., Awaitable[Any]] = client.sessions[0].kwargs[
            "on_user_input_request"
        ]
        await ask(QUESTION, CONTEXT)

        assert tools.chat == before
