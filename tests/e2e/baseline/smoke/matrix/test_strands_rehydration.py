"""Strands receives a settled peer message in its bootstrap history."""

from __future__ import annotations

import pytest

from tests.e2e.baseline.agents import Adapter, per_adapter
from tests.e2e.baseline.smoke.samples.rehydration import rehydrate_peer_note
from tests.e2e.baseline.smoke.samples.sample_agents import REPLY_PROMPT
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import AdapterCell
from tests.e2e.baseline.toolkit.user_ops import UserOps


class TestStrandsPeerRehydration:
    @per_adapter(Adapter.STRANDS, prompt=REPLY_PROMPT)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_receives_peer_note_in_bootstrap_history(
        self,
        cell: AdapterCell,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        await rehydrate_peer_note(cell, user_ops, reply_capture)
