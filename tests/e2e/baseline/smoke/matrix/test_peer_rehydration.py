"""Core adapters receive settled peer messages in their bootstrap history."""

from __future__ import annotations

import pytest

from tests.e2e.baseline.agents import Lane, per_adapter
from tests.e2e.baseline.smoke.samples.rehydration import rehydrate_peer_note
from tests.e2e.baseline.smoke.samples.sample_agents import REPLY_PROMPT
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.provisioning import AdapterCell
from tests.e2e.baseline.toolkit.user_ops import UserOps


class TestPeerRehydration:
    @per_adapter(lane=Lane.CORE, prompt=REPLY_PROMPT)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_receives_peer_note_in_bootstrap_history(
        self,
        cell: AdapterCell,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        await rehydrate_peer_note(cell, user_ops, reply_capture)
