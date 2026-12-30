"""Backend-stop probes for the copilot_sdk adapter; see ``stopprobes``.

The adapter stops a seeded session's backend turn with ``session.abort()``,
which keeps the session usable; an unseeded session is discarded instead. Each
probe reports what the room's sessions saw.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from band.adapters.copilot_sdk import CopilotSDKAdapter
from band.client.streaming import ControlMode
from band.core.exceptions import InputNotAccepted
from band.runtime.tools import BandTool
from band.testing.fake_tools import FakeAgentTools
from tests.adapters.copilot_sdk.fakes import (
    FakeCopilotClient,
    FakeCopilotSession,
    PromptHold,
    ToolSchemaFakeTools,
    make_started_adapter,
)
from tests.framework_conformance.stopprobes import (
    ENDING_CONTROLS,
    StopCase,
    cancel_turn,
    end_turn,
    stop_room,
    wait_until,
    waiting_on_stop,
)
from tests.framework_conformance.turnprobes import ALICE, ROOM_ID, turn_input


def journal(client: FakeCopilotClient) -> list[str]:
    """Every session's prompts, aborts and disconnects, by session number."""
    return [
        f"session {number} {entry}"
        for number, session in enumerate(client.sessions, start=1)
        for entry in session.journal
    ]


async def started(
    *, seeded: bool = True
) -> tuple[CopilotSDKAdapter, FakeCopilotClient, PromptHold]:
    """A started adapter whose next turn hangs, on a session seeded unless not."""
    hang = PromptHold(after=1 if seeded else 0)
    client = FakeCopilotClient(turn_events=[hang])
    adapter = await make_started_adapter(client)
    if seeded:
        # The seeding turn opens the session, so it fixes the bridged tools.
        await adapter.on_event(turn_input(ToolSchemaFakeTools()))
    return adapter, client, hang


async def stop_running_turn(
    adapter: CopilotSDKAdapter, hang: PromptHold, mode: ControlMode
) -> None:
    turn = asyncio.create_task(
        adapter.on_event(turn_input(FakeAgentTools(participants=[ALICE])))
    )
    await wait_until(hang.reached.is_set)
    await end_turn(adapter, turn, ROOM_ID, mode)


def hold_abort(session: FakeCopilotSession) -> None:
    session.abort_released.clear()


def hold_aborted_idle(session: FakeCopilotSession) -> None:
    session.holds_aborted_idle = True


async def stop_holding(
    adapter: CopilotSDKAdapter,
    client: FakeCopilotClient,
    hang: PromptHold,
    tools: FakeAgentTools,
    hold: Callable[[FakeCopilotSession], None],
) -> FakeCopilotSession:
    """Stop the running turn and leave part of its abort in flight, as ``hold`` says."""
    turn = asyncio.create_task(adapter.on_event(turn_input(tools)))
    await wait_until(hang.reached.is_set)
    session = client.sessions[0]
    hold(session)
    await cancel_turn(turn)
    await adapter.on_interrupt(ROOM_ID, ControlMode.STOP)
    return session


async def end_running_turn(mode: ControlMode) -> list[str]:
    adapter, client, hang = await started()
    await stop_running_turn(adapter, hang, mode)
    return journal(client)


async def end_seeding_turn() -> list[str]:
    """Stopping the turn that seeds a session discards that session."""
    adapter, client, hang = await started(seeded=False)
    await stop_running_turn(adapter, hang, ControlMode.STOP)
    await adapter.backend_turns.settled(ROOM_ID)
    deleted = [
        f"session {number} deleted"
        for number, session in enumerate(client.sessions, start=1)
        if session.session_id in client.deleted
    ]
    return [*journal(client), *deleted]


async def next_message_waits_for_the_abort() -> list[str]:
    """The next message is refused until the abort settles, then runs."""
    adapter, client, hang = await started()
    session = await stop_holding(
        adapter, client, hang, FakeAgentTools(participants=[ALICE]), hold_abort
    )
    with pytest.raises(InputNotAccepted) as pending:
        await adapter.on_event(turn_input(FakeAgentTools(participants=[ALICE])))
    assert pending.value.ready is not None
    assert len(session.prompts) == 2
    session.abort_released.set()
    await pending.value.ready
    await adapter.on_event(turn_input(FakeAgentTools(participants=[ALICE])))
    return journal(client)


async def next_message_waits_for_the_aborted_idle() -> list[str]:
    """The next message is refused until the idle that ends the aborted turn."""
    adapter, client, hang = await started()
    session = await stop_holding(
        adapter, client, hang, FakeAgentTools(participants=[ALICE]), hold_aborted_idle
    )
    with pytest.raises(InputNotAccepted) as pending:
        await adapter.on_event(turn_input(FakeAgentTools(participants=[ALICE])))
    assert pending.value.ready is not None
    assert len(session.prompts) == 2
    await session.aborting.wait()
    session.deliver_aborted_idle()
    await pending.value.ready
    await adapter.on_event(turn_input(FakeAgentTools(participants=[ALICE])))
    return journal(client)


async def late_tool_call_during_held_abort() -> list[str]:
    """A tool call that lands while the stopped turn's abort is pending is
    refused: it runs for neither that turn nor its replacement."""
    from copilot import (  # noqa: PLC0415 -- copilot extra, absent from some lane venvs
        ToolInvocation,
    )

    adapter, client, hang = await started()
    stopped, replacement = ToolSchemaFakeTools(), ToolSchemaFakeTools()
    session = await stop_holding(adapter, client, hang, stopped, hold_abort)
    with pytest.raises(InputNotAccepted) as pending:
        await adapter.on_event(turn_input(replacement))
    assert pending.value.ready is not None
    late = await session.find_tool(BandTool.SEND_MESSAGE).handler(
        ToolInvocation(
            tool_call_id="late-call",
            tool_name=BandTool.SEND_MESSAGE,
            arguments={"content": "from the stopped turn", "mentions": []},
        )
    )
    session.abort_released.set()
    await pending.value.ready
    await adapter.on_event(turn_input(replacement))
    return [
        f"late call: {late.result_type}",
        *(
            f"stopped turn's tools got {call['tool_name']}"
            for call in stopped.tool_calls
        ),
        *(
            f"replacement turn's tools got {call['tool_name']}"
            for call in replacement.tool_calls
        ),
    ]


async def cleanup_waits_for_the_abort() -> list[str]:
    """Leaving the room waits for the abort before it disconnects the session."""
    adapter, client, hang = await started()
    session = await stop_holding(
        adapter, client, hang, FakeAgentTools(participants=[ALICE]), hold_abort
    )
    cleanup = asyncio.create_task(adapter.on_cleanup(ROOM_ID))
    await wait_until(lambda: waiting_on_stop(cleanup) or cleanup.done())
    session.abort_released.set()
    await cleanup
    return journal(client)


async def shutdown_right_after_stop() -> list[str]:
    """Shutdown waits for the room's abort before it disconnects the session."""
    adapter, client, hang = await started()
    session = await stop_holding(
        adapter, client, hang, FakeAgentTools(participants=[ALICE]), hold_abort
    )
    shutdown = asyncio.create_task(adapter.cleanup_all())
    await wait_until(lambda: waiting_on_stop(shutdown) or shutdown.done())
    session.abort_released.set()
    await shutdown
    return journal(client)


async def idle() -> list[str]:
    adapter, client, _ = await started(seeded=False)
    await stop_room(adapter, ROOM_ID)
    return journal(client)


CASES: dict[str, StopCase] = {
    **{
        f"{mode}-mid-turn": StopCase(
            run=lambda mode=mode: end_running_turn(mode),
            expected=[
                "session 1 prompt",
                "session 1 prompt",
                "session 1 abort",
                "session 1 idle",
            ],
        )
        for mode in ENDING_CONTROLS
    },
    "next-message-waits-for-the-abort": StopCase(
        run=next_message_waits_for_the_abort,
        expected=[
            "session 1 prompt",
            "session 1 prompt",
            "session 1 abort",
            "session 1 idle",
            "session 1 prompt",
        ],
    ),
    "next-message-waits-for-the-aborted-idle": StopCase(
        run=next_message_waits_for_the_aborted_idle,
        expected=[
            "session 1 prompt",
            "session 1 prompt",
            "session 1 abort",
            "session 1 idle",
            "session 1 prompt",
        ],
    ),
    "late-tool-call-during-held-abort": StopCase(
        run=late_tool_call_during_held_abort,
        expected=["late call: failure"],
    ),
    "cleanup-waits-for-the-abort": StopCase(
        run=cleanup_waits_for_the_abort,
        expected=[
            "session 1 prompt",
            "session 1 prompt",
            "session 1 abort",
            "session 1 idle",
            "session 1 disconnect",
        ],
    ),
    "shutdown-right-after-stop": StopCase(
        run=shutdown_right_after_stop,
        expected=[
            "session 1 prompt",
            "session 1 prompt",
            "session 1 abort",
            "session 1 idle",
            "session 1 disconnect",
        ],
    ),
    "stop-while-seeding": StopCase(
        run=end_seeding_turn,
        expected=[
            "session 1 prompt",
            "session 1 abort",
            "session 1 idle",
            "session 1 abort",
            "session 1 idle",
            "session 1 disconnect",
            "session 1 deleted",
        ],
    ),
    "idle-room": StopCase(run=idle, expected=[]),
}
