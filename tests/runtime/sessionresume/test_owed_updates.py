"""A room's one-time updates are owed until a prompt carrying them completes."""

from __future__ import annotations

import asyncio

import pytest

from band.core.exceptions import InputNotAccepted
from band.runtime.sessionresume import OwedUpdates


class TestOwedUpdates:
    @pytest.mark.parametrize(
        ("failure", "carried_next"),
        [
            (RuntimeError("provider failed"), "first\nsecond"),
            (asyncio.CancelledError(), "first\nsecond"),
            (InputNotAccepted("busy"), "second"),
        ],
        ids=["failed", "cancelled", "refused"],
    )
    async def test_the_next_prompt_carries_what_an_unfinished_turn_left_owed(
        self, failure: BaseException, carried_next: str
    ) -> None:
        """A refused turn's update is the runtime's to deliver again."""
        updates = OwedUpdates()

        with pytest.raises(type(failure)):
            async with updates.owing("first"):
                updates.carry()
                raise failure

        async with updates.owing("second"):
            assert updates.carry() == carried_next

    async def test_a_refused_turn_hands_back_only_its_own_update(self) -> None:
        updates = OwedUpdates()
        with pytest.raises(RuntimeError):
            async with updates.owing("failed"):
                raise RuntimeError("provider failed")

        with pytest.raises(InputNotAccepted):
            async with updates.owing("refused"):
                updates.carry()
                raise InputNotAccepted("busy")

        async with updates.owing("refused"):
            assert updates.carry() == "failed\nrefused"

    async def test_a_completed_prompt_settles_only_what_it_carried(self) -> None:
        updates = OwedUpdates()

        async with updates.owing("carried"):
            updates.carry()
            async with updates.owing("arrived later"):
                updates.settle()

        assert updates.carry() == "arrived later"

    async def test_nothing_is_carried_once_settled(self) -> None:
        updates = OwedUpdates()

        async with updates.owing("only once"):
            updates.carry()
            updates.settle()

        assert updates.carry() is None
