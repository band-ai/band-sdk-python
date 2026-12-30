"""Expose only the backend handle whose turn can still accept work."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from band.core.turn_lifecycle import BackendTurns
from tests.toolkit.tasks import background


class TestActiveBackendTurn:
    async def test_the_handle_is_visible_only_during_its_turn(self) -> None:
        handle = object()
        turns = BackendTurns[object](AsyncMock(), provider="test")

        async with turns.running("room", handle):
            assert turns.active_handle("room") is handle

        assert turns.active_handle("room") is None

    async def test_a_turn_without_a_handle_becomes_visible_when_bound(self) -> None:
        handle = object()
        turns = BackendTurns[object](AsyncMock(), provider="test")

        async with turns.running("room"):
            assert turns.active_handle("room") is None
            turns.bind("room", handle)
            assert turns.active_handle("room") is handle

    async def test_requested_stop_hides_the_handle_before_native_stop_finishes(
        self,
    ) -> None:
        stopping = asyncio.Event()
        stopped = asyncio.Event()

        async def cancel(handle: object) -> None:
            del handle
            stopping.set()
            await stopped.wait()

        turns = BackendTurns[object](cancel, provider="test")
        try:
            async with turns.running("room", object()):
                turns.cancel("room")
                await stopping.wait()
                assert turns.active_handle("room") is None
        finally:
            stopped.set()
            await turns.drain()

    async def test_only_the_running_turns_own_handle_is_active(self) -> None:
        handle, other = object(), object()
        turns = BackendTurns[object](AsyncMock(), provider="test")

        async with turns.running("room", handle):
            during = [turns.is_active("room", turn) for turn in (handle, other, None)]
            turns.cancel("room")
            stopping = turns.is_active("room", handle)
        await turns.drain()

        assert during == [True, False, False]
        assert (stopping, turns.is_active("room", handle)) == (False, False)

    async def test_two_absent_handles_never_match(self) -> None:
        turns = BackendTurns[object](AsyncMock(), provider="test")

        idle = turns.is_active("room", None)
        async with turns.running("room"):
            unbound = turns.is_active("room", None)

        assert (idle, unbound) == (False, False)

    @pytest.mark.parametrize("cancelled", [False, True], ids=["returns", "cancelled"])
    async def test_a_retired_turns_late_exit_leaves_its_successor_running(
        self, cancelled: bool
    ) -> None:
        cancel = AsyncMock()
        turns = BackendTurns[object](cancel, provider="test")
        old, new = object(), object()
        entered, leaving = asyncio.Event(), asyncio.Event()

        async def retired() -> None:
            async with turns.running("room", old):
                entered.set()
                await leaving.wait()
                if cancelled:
                    raise asyncio.CancelledError

        async with background(retired()) as late:
            await entered.wait()
            await turns.stop("room")
            async with turns.running("room", new):
                leaving.set()
                await asyncio.wait({late})
                successor_active = turns.is_active("room", new)

        assert successor_active
        assert [call.args for call in cancel.await_args_list] == [(old,)]
