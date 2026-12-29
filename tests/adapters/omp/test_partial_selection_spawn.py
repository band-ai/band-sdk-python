"""A partial selection keeps the previously accepted live model on spawn."""

from __future__ import annotations

from pathlib import Path

import pytest

from band.adapters.omp import OmpAdapter, OmpAdapterConfig
from band.core.model_catalog import ModelSelection
from band.integrations.omp.wire import OmpCommandName
from band.testing import FakeAgentTools
from tests.adapters.omp.lifecyclekit import Launches
from tests.adapters.omp.models import requests_named
from tests.adapters.omp.turns import run_turn


class TestPartialSelectionSpawn:
    @pytest.mark.asyncio
    async def test_effort_only_request_keeps_the_live_model_on_replacement(
        self, launches: Launches, tmp_path: Path
    ):
        launches.fail_first_close = True
        adapter = OmpAdapter(
            OmpAdapterConfig(
                cwd=str(tmp_path),
                model="openai/original",
                api_key="openai-secret",
            ),
            emit=(),
        )
        try:
            await run_turn(adapter, FakeAgentTools())
            await adapter.apply_model_selection(
                ModelSelection(model="anthropic/claude", reasoning_effort="low"),
                room_id="room-123",
            )
            await adapter.apply_model_selection(
                ModelSelection(reasoning_effort="high"),
                room_id="room-123",
            )
            with pytest.raises(OSError, match="still alive"):
                await adapter.on_cleanup("room-123")
            await run_turn(adapter, FakeAgentTools())
            command = launches.commands[-1]
            fresh = launches.runtimes[-1]
            assert any(part.endswith("anthropic/claude") for part in command)
            assert not any(part.endswith("openai/original") for part in command)
            assert requests_named(fresh, OmpCommandName.SET_MODEL)[-1] == {
                "provider": "anthropic",
                "modelId": "claude",
            }
            assert requests_named(fresh, OmpCommandName.SET_THINKING_LEVEL)[-1] == {
                "level": "high"
            }
        finally:
            await adapter.cleanup_all()
