"""Adding a named-audience recovery hint preserves punctuation."""

from __future__ import annotations

import pytest

from band.runtime.participants import BOTH_AUDIENCES_ERROR
from band.runtime.tools.agent import (
    FILE_UNAVAILABLE_MESSAGE,
    append_mention_handles_hint,
)


class TestHandlesHint:
    @pytest.mark.parametrize("error", [BOTH_AUDIENCES_ERROR, FILE_UNAVAILABLE_MESSAGE])
    def test_once_or_twice_keeps_one_period_and_one_hint(self, error: str) -> None:
        hinted = append_mention_handles_hint(error, ["@alice"])
        assert (
            hinted
            == f"{error} Available handles: ['@alice']. Use participant handles from the list."
        )
        assert append_mention_handles_hint(hinted, ["@alice"]) == hinted
