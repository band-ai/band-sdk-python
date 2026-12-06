"""Shared setup and observations for live Cursor restart recovery."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from band.core.memory_types import (
    MemorySegment,
    MemoryStoreScope,
    MemorySystem,
    MemoryType,
)
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.approvals import AgentSetup
from tests.e2e.baseline.timeouts import SlowTurnBudget, slow_turn_budget
from tests.e2e.baseline.toolkit.capture import ReplyCapture
from tests.e2e.baseline.toolkit.observations.memories import Memories
from tests.e2e.baseline.toolkit.observations.tool_calls import MemoryTool
from tests.e2e.baseline.toolkit.provisioning import ProvisionedAgent
from tests.e2e.baseline.toolkit.user_ops import UserOps

RECOVERY_BUDGET = slow_turn_budget(BaselineSettings().e2e_timeout, barriers=4)
NOTE_FILE = "note.txt"


async def room_now(user_ops: UserOps, room_id: str) -> datetime | None:
    latest = await user_ops.list_messages(room_id, limit=1)
    return latest[-1].inserted_at if latest else None


def agent_setup(
    workdir: Path, budget: SlowTurnBudget, tmp_path_factory: pytest.TempPathFactory
) -> AgentSetup:
    # A pending decision outlives the test's wait, so the test's own failure fires first.
    return AgentSetup(
        workdir,
        budget.deadline_s * 2,
        native_home=tmp_path_factory.mktemp("cursor-home"),
    )


def store_completion_memory(marker: str) -> str:
    return (
        f"After the work succeeds, call {MemoryTool.STORE.value} exactly once with "
        f"content including {marker}, system={MemorySystem.LONG_TERM.value}, "
        f"type={MemoryType.SEMANTIC.value}, segment={MemorySegment.USER.value}, "
        f"scope={MemoryStoreScope.AGENT.value}."
    )


async def stored_memories(capture: ReplyCapture, agent: ProvisionedAgent) -> Memories:
    return (await capture.memory(agent)).stored
