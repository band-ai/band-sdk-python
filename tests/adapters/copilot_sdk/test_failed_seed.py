"""After a failed turn, only a seeded session is resumed; an unseeded one starts over."""

from __future__ import annotations

from typing import Any

import pytest

from band.adapters.copilot_sdk import HISTORY_HEADING
from band.converters.copilot_sdk import COPILOT_RESUME_RECORD, CopilotSDKSessionState
from band.runtime.contacts.handler import HUB_ROOM_SYSTEM_PROMPT
from band.runtime.formatters import build_participants_message
from band.testing import reported_failures
from tests.adapters.copilot_sdk.fakes import (
    EARLIER_LINE,
    FakeCopilotClient,
    make_platform_message,
    make_started_adapter,
    requires_copilot_sdk,
    room_after_failed_seed,
    room_message,
    room_with_earlier_message,
    run_message,
)
from tests.roomhistory import stored

pytestmark = requires_copilot_sdk


class TestFailedSeed:
    async def test_a_failed_first_prompt_leaves_a_fresh_replayed_session_next(self):
        client = FakeCopilotClient(prompt_errors=[RuntimeError("model unavailable")])
        adapter = await make_started_adapter(client)
        tools = room_with_earlier_message()
        turn = make_platform_message(content="what is my name?")
        tools.append_room_context(room_message(turn.id, turn.content))

        with pytest.raises(RuntimeError, match="model unavailable"):
            await run_message(adapter, tools)
        await run_message(adapter, tools, is_session_bootstrap=False, msg=turn)

        failed, fresh = client.sessions
        assert client.resume_calls == []
        assert fresh.session_id != failed.session_id
        assert f"{HISTORY_HEADING}\n{EARLIER_LINE}" in fresh.prompts[0]
        assert "[Alice]: what is my name?" not in fresh.prompts[0]
        assert COPILOT_RESUME_RECORD.candidates(tools.events_sent) == {
            "room-1": fresh.session_id
        }

    async def test_a_failed_first_prompt_deletes_the_unseeded_session(self):
        client = FakeCopilotClient(prompt_errors=[RuntimeError("model unavailable")])
        adapter = await make_started_adapter(client)

        with pytest.raises(RuntimeError, match="model unavailable"):
            await run_message(adapter, room_with_earlier_message())

        assert client.deleted == [client.sessions[0].session_id]

    async def test_a_failed_delete_leaves_the_turns_own_failure_and_the_next_turn(
        self,
    ):
        client = FakeCopilotClient(prompt_errors=[RuntimeError("model unavailable")])
        client.delete_error = RuntimeError("runtime gone")
        adapter = await make_started_adapter(client)
        tools = room_with_earlier_message()

        with pytest.raises(RuntimeError, match="model unavailable"):
            await run_message(adapter, tools)
        await run_message(adapter, tools, is_session_bootstrap=False)

        assert COPILOT_RESUME_RECORD.candidates(tools.events_sent) == {
            "room-1": client.sessions[-1].session_id
        }

    @pytest.mark.looptime
    async def test_an_unanswered_delete_still_reports_the_turns_failure(self):
        client = FakeCopilotClient(prompt_errors=[RuntimeError("model unavailable")])
        client.hold_delete = True
        adapter = await make_started_adapter(client)
        tools = room_with_earlier_message()

        with pytest.raises(RuntimeError, match="model unavailable"):
            await run_message(adapter, tools)

        assert len(reported_failures(tools)) == 1
        assert client.deleted == []

    async def test_the_replacement_session_learns_every_page_of_the_history(self):
        client, adapter, tools = await room_after_failed_seed()
        for number in range(80):
            tools.append_room_context(room_message(f"m-{number}", f"line {number}."))

        await run_message(adapter, tools, is_session_bootstrap=False)

        (seeding,) = client.sessions[-1].prompts
        assert [call["page"] for call in tools.context_calls] == [1, 2]
        assert EARLIER_LINE in seeding
        assert "[Alice]: line 79." in seeding

    @pytest.mark.parametrize("sent_by_runtime", [False, True])
    async def test_the_replacement_session_learns_the_roster_once(
        self, sent_by_runtime: bool
    ):
        client, adapter, tools = await room_after_failed_seed()
        roster = build_participants_message(tools.participants)

        await run_message(
            adapter,
            tools,
            is_session_bootstrap=False,
            participants_msg=roster if sent_by_runtime else None,
        )
        await run_message(adapter, tools, is_session_bootstrap=False)

        seeding, later = client.sessions[-1].prompts
        assert seeding.count(roster) == 1
        assert roster not in later

    async def test_the_replacement_session_learns_the_contact_text_once(self):
        client = FakeCopilotClient(prompt_errors=[RuntimeError("model unavailable")])
        adapter = await make_started_adapter(client)
        tools = room_with_earlier_message()

        with pytest.raises(RuntimeError, match="model unavailable"):
            await run_message(adapter, tools, contacts_msg=HUB_ROOM_SYSTEM_PROMPT)
        await run_message(adapter, tools, is_session_bootstrap=False)
        await run_message(adapter, tools, is_session_bootstrap=False)

        seeding, later = client.sessions[-1].prompts
        assert seeding.count(HUB_ROOM_SYSTEM_PROMPT) == 1
        assert HUB_ROOM_SYSTEM_PROMPT not in later

    async def test_contact_text_survives_a_session_that_could_not_be_created(self):
        client = FakeCopilotClient()
        client.create_error = RuntimeError("runtime gone")
        adapter = await make_started_adapter(client)
        tools = room_with_earlier_message()

        with pytest.raises(RuntimeError, match="runtime gone"):
            await run_message(adapter, tools, contacts_msg=HUB_ROOM_SYSTEM_PROMPT)
        client.create_error = None
        await run_message(adapter, tools, is_session_bootstrap=False)

        (seeding,) = client.sessions[-1].prompts
        assert seeding.count(HUB_ROOM_SYSTEM_PROMPT) == 1

    async def test_a_room_without_earlier_messages_seeds_a_recorded_session(self):
        """Its only message is retried: there is no history, but it was read."""
        client, adapter, tools = await room_after_failed_seed()
        retried = make_platform_message()
        tools.set_room_context([room_message(retried.id, retried.content)])

        await run_message(adapter, tools, is_session_bootstrap=False, msg=retried)
        await run_message(adapter, tools, is_session_bootstrap=False)

        _, fresh = client.sessions
        assert len(fresh.prompts) == 2
        assert COPILOT_RESUME_RECORD.candidates(tools.events_sent) == {
            "room-1": fresh.session_id
        }

    @pytest.mark.parametrize(
        ("fetch_error", "context"),
        [
            (ConnectionError("Band REST unavailable"), []),
            (None, [stored("unknown ordering", inserted_at=None)]),
        ],
        ids=["fetch-failed", "cutoff-unavailable"],
    )
    async def test_an_unfetchable_transcript_prompts_the_fresh_session_unreplayed(
        self,
        fetch_error: Exception | None,
        context: list[dict[str, Any]],
    ):
        client, adapter, tools = await room_after_failed_seed()
        tools.fetch_room_context_error = fetch_error
        tools.set_room_context(context)

        await run_message(adapter, tools, is_session_bootstrap=False)

        fresh = client.sessions[-1]
        assert HISTORY_HEADING not in fresh.prompts[0]

    async def test_a_failed_later_prompt_resumes_the_seeded_session_unreplayed(self):
        client = FakeCopilotClient()
        adapter = await make_started_adapter(client)
        tools = room_with_earlier_message()
        await run_message(adapter, tools)
        seeded = client.sessions[0]
        seeded.send_error = RuntimeError("broken pipe")

        with pytest.raises(RuntimeError, match="broken pipe"):
            await run_message(adapter, tools, is_session_bootstrap=False)
        await run_message(adapter, tools, is_session_bootstrap=False)

        resumed = client.sessions[-1]
        assert client.resume_calls == [seeded.session_id]
        assert client.deleted == []
        assert HISTORY_HEADING not in resumed.prompts[0]

    async def test_a_failed_prompt_on_a_restored_session_keeps_it_on_disk(self):
        client = FakeCopilotClient(prompt_errors=[RuntimeError("broken pipe")])
        adapter = await make_started_adapter(client)
        tools = room_with_earlier_message()
        history = CopilotSDKSessionState(room_to_session={"room-1": "recorded"})

        with pytest.raises(RuntimeError, match="broken pipe"):
            await run_message(adapter, tools, history=history)
        await run_message(adapter, tools, is_session_bootstrap=False)

        assert client.deleted == []
        assert client.resume_calls == ["recorded", "recorded"]
