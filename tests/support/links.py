"""Observing and scripting a ``BandLink``."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from band.core.settlement import SettlementResult
from band.platform.link import BandLink


def spy_on_reconciliation_drain(link: BandLink) -> asyncio.Event:
    """Arm a spy on ``_drain_reconciliation`` -- the last step
    ``_on_reconnected`` runs -- and return an event set the instant the real
    call completes. Lets a caller deterministically await one full
    post-reconnect cycle (rejoin-failure detection, then drain) instead of
    polling observable state on a fixed interval and hoping it has caught
    up. Call before whatever triggers the reconnect (e.g.
    ``server.abort_connection()``), so the spy is in place before
    ``_on_reconnected`` fires."""
    handled = asyncio.Event()
    original_drain = link._drain_reconciliation

    async def spy() -> None:
        await original_drain()
        handled.set()

    link._drain_reconciliation = spy
    return handled


def mirror_settlement_results(link: MagicMock) -> MagicMock:
    """Give a mock link the detailed status writes the runtime reads.

    Every processing claim is accepted. Runtime tests script
    ``mark_processed``/``mark_failed``; the detailed terminal results are
    ACCEPTED exactly when the boolean mock is truthy. Wire-level classification
    is covered through the real client in ``tests/platform/settlement``.
    """

    def settled(accepted: object) -> SettlementResult:
        return SettlementResult.ACCEPTED if accepted else SettlementResult.UNCONFIRMED

    async def processed(*args: Any, **kwargs: Any) -> SettlementResult:
        return settled(await link.mark_processed(*args, **kwargs))

    async def failed(*args: Any, **kwargs: Any) -> SettlementResult:
        return settled(await link.mark_failed(*args, **kwargs))

    link.mark_processing_result = AsyncMock(return_value=SettlementResult.ACCEPTED)
    link.mark_processed_result = AsyncMock(side_effect=processed)
    link.mark_failed_result = AsyncMock(side_effect=failed)
    return link
