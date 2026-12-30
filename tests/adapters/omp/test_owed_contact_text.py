"""Contact text outlives the room process a failed turn retires."""

from __future__ import annotations

import json

import pytest

from band.adapters.omp import OmpAdapter
from band.runtime.contacts.handler import HUB_ROOM_SYSTEM_PROMPT
from band.testing import FakeAgentTools
from tests.adapters.omp.failures import (
    LoggedRuntime,
    PromptAndCloseCrash,
    PromptCrashes,
    PromptLog,
    StateReadCrashes,
)
from tests.adapters.omp.turns import run_turn

ENCODED_PROMPT = json.dumps(HUB_ROOM_SYSTEM_PROMPT, ensure_ascii=False)


class TestOwedContactText:
    @pytest.mark.parametrize("first", [PromptCrashes, StateReadCrashes])
    async def test_the_replacement_process_learns_the_contact_text_once(
        self,
        prompt_log: PromptLog,
        logged_adapter: OmpAdapter,
        first: type[LoggedRuntime],
    ) -> None:
        prompt_log.first = first

        with pytest.raises(RuntimeError):
            await run_turn(
                logged_adapter, FakeAgentTools(), contacts_msg=HUB_ROOM_SYSTEM_PROMPT
            )
        await run_turn(logged_adapter, FakeAgentTools(), bootstrap=False)
        await run_turn(logged_adapter, FakeAgentTools(), bootstrap=False)

        _, seeding, later = prompt_log.prompts
        assert seeding.count(ENCODED_PROMPT) == 1
        assert ENCODED_PROMPT not in later

    @pytest.mark.parametrize("first", [PromptCrashes, PromptAndCloseCrash])
    async def test_leaving_the_room_drops_the_contact_text(
        self,
        prompt_log: PromptLog,
        logged_adapter: OmpAdapter,
        first: type[LoggedRuntime],
    ) -> None:
        prompt_log.first = first

        with pytest.raises(RuntimeError):
            await run_turn(
                logged_adapter, FakeAgentTools(), contacts_msg=HUB_ROOM_SYSTEM_PROMPT
            )
        await logged_adapter.on_cleanup("room-123")
        await run_turn(logged_adapter, FakeAgentTools())

        _, rejoined = prompt_log.prompts
        assert ENCODED_PROMPT not in rejoined
