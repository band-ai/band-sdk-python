"""Contact text outlives the room process a failed prompt retires."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from band.adapters.omp import OmpAdapter, OmpAdapterConfig
from band.runtime.contacts.handler import HUB_ROOM_SYSTEM_PROMPT
from band.testing import FakeAgentTools
from tests.adapters.omp.failures import FirstPromptCrashes
from tests.adapters.omp.turns import run_turn

ENCODED_PROMPT = json.dumps(HUB_ROOM_SYSTEM_PROMPT, ensure_ascii=False)


@pytest.fixture
def clients(
    monkeypatch: pytest.MonkeyPatch, native_startup_ready
) -> FirstPromptCrashes:
    clients = FirstPromptCrashes()
    monkeypatch.setattr("band.adapters.omp.lifecycle.OmpRpcClient", clients)
    return clients


class TestOwedContactText:
    async def test_the_replacement_process_learns_the_contact_text_once(
        self, clients: FirstPromptCrashes, tmp_path: Path
    ) -> None:
        adapter = OmpAdapter(OmpAdapterConfig(cwd=str(tmp_path)), emit=())

        with pytest.raises(RuntimeError, match="provider crashed"):
            await run_turn(
                adapter, FakeAgentTools(), contacts_msg=HUB_ROOM_SYSTEM_PROMPT
            )
        await run_turn(adapter, FakeAgentTools(), bootstrap=False)
        await run_turn(adapter, FakeAgentTools(), bootstrap=False)
        await adapter.cleanup_all()

        _, seeding, later = clients.prompts
        assert seeding.count(ENCODED_PROMPT) == 1
        assert ENCODED_PROMPT not in later

    async def test_leaving_the_room_drops_the_contact_text(
        self, clients: FirstPromptCrashes, tmp_path: Path
    ) -> None:
        adapter = OmpAdapter(OmpAdapterConfig(cwd=str(tmp_path)), emit=())

        with pytest.raises(RuntimeError, match="provider crashed"):
            await run_turn(
                adapter, FakeAgentTools(), contacts_msg=HUB_ROOM_SYSTEM_PROMPT
            )
        await adapter.on_cleanup("room-123")
        await run_turn(adapter, FakeAgentTools())
        await adapter.cleanup_all()

        _, rejoined = clients.prompts
        assert ENCODED_PROMPT not in rejoined
