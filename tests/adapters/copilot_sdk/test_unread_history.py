"""A session that answered while the room's history could not be read."""

from __future__ import annotations

import asyncio

import pytest

from band.adapters.copilot_sdk import HISTORY_HEADING, CopilotSDKAdapter
from band.converters.copilot_sdk import COPILOT_RESUME_RECORD
from tests.adapters.copilot_sdk.fakes import (
    EARLIER_LINE,
    FakeCopilotClient,
    FakeCopilotSession,
    HeldRestTools,
    PromptHold,
    interrupt_when,
    requires_copilot_sdk,
    room_after_failed_seed,
    run_message,
)

pytestmark = requires_copilot_sdk

REPLAYED = f"{HISTORY_HEADING}\n{EARLIER_LINE}"
UNREADABLE = ConnectionError("Band REST unavailable")


async def room_answered_without_history() -> tuple[
    FakeCopilotClient, CopilotSDKAdapter, HeldRestTools, FakeCopilotSession
]:
    client, adapter, tools = await room_after_failed_seed()
    tools.fetch_room_context_error = UNREADABLE
    await run_message(adapter, tools, is_session_bootstrap=False)
    return client, adapter, tools, client.sessions[-1]


async def stop_prompt(
    adapter: CopilotSDKAdapter, tools: HeldRestTools, session: FakeCopilotSession
) -> None:
    hold = PromptHold()
    session.turn_events = [hold]
    await interrupt_when(
        asyncio.create_task(run_message(adapter, tools, is_session_bootstrap=False)),
        hold.reached,
    )
    session.turn_events = []


async def fail_prompt(
    adapter: CopilotSDKAdapter, tools: HeldRestTools, session: FakeCopilotSession
) -> None:
    session.send_error = RuntimeError("broken pipe")
    with pytest.raises(RuntimeError, match="broken pipe"):
        await run_message(adapter, tools, is_session_bootstrap=False)
    session.send_error = None


class TestUnreadHistory:
    async def test_the_session_is_kept_and_learns_the_history_once_readable(self):
        """It alone knows its answers, so it is told the history, not replaced."""
        client, adapter, tools, session = await room_answered_without_history()
        await run_message(adapter, tools, is_session_bootstrap=False)
        unrecorded = COPILOT_RESUME_RECORD.candidates(tools.events_sent)

        tools.fetch_room_context_error = None
        await run_message(adapter, tools, is_session_bootstrap=False)
        await run_message(adapter, tools, is_session_bootstrap=False)

        assert unrecorded == {}
        assert client.sessions[-1] is session
        assert [REPLAYED in prompt for prompt in session.prompts] == [
            False,
            False,
            True,
            False,
        ]
        assert COPILOT_RESUME_RECORD.candidates(tools.events_sent) == {
            "room-1": session.session_id
        }

    @pytest.mark.parametrize("end_prompt", [stop_prompt, fail_prompt])
    async def test_a_prompt_cut_short_keeps_the_session_and_its_owed_history(
        self, end_prompt
    ):
        client, adapter, tools, session = await room_answered_without_history()

        await end_prompt(adapter, tools, session)
        await adapter.backend_turns.settled("room-1")
        tools.fetch_room_context_error = None
        await run_message(adapter, tools, is_session_bootstrap=False)

        assert session.session_id not in client.deleted
        assert client.sessions[-1].session_id == session.session_id
        assert REPLAYED in client.sessions[-1].prompts[-1]

    async def test_a_stop_while_reading_the_history_keeps_both(self):
        client, adapter, tools, session = await room_answered_without_history()
        tools.fetch_room_context_error = None
        tools.hold_context = True

        await interrupt_when(
            asyncio.create_task(
                run_message(adapter, tools, is_session_bootstrap=False)
            ),
            tools.parked,
        )
        tools.hold_context = False
        tools.released.set()
        await adapter.backend_turns.settled("room-1")
        await run_message(adapter, tools, is_session_bootstrap=False)

        assert session.session_id not in client.deleted
        assert client.sessions[-1].session_id == session.session_id
        assert REPLAYED in client.sessions[-1].prompts[-1]

    @pytest.mark.looptime
    async def test_a_read_that_never_ends_costs_the_history_not_the_answer(self):
        client, adapter, tools, session = await room_answered_without_history()
        tools.fetch_room_context_error = None
        tools.hold_context = True

        await run_message(adapter, tools, is_session_bootstrap=False)

        assert len(session.prompts) == 2
        assert session.session_id not in client.deleted

    @pytest.mark.parametrize("leave", ["room", "agent"])
    async def test_cleanup_deletes_a_session_no_restart_could_resume(self, leave: str):
        client, adapter, _, session = await room_answered_without_history()

        cleanups = {
            "room": lambda: adapter.on_cleanup("room-1"),
            "agent": adapter.cleanup_all,
        }
        await cleanups[leave]()

        assert session.disconnected
        assert session.session_id in client.deleted
