"""Claude's send deduplication retains the explicit audience mode."""

from __future__ import annotations

from unittest.mock import call

import pytest

from band.core.exceptions import BandToolError
from band.integrations.claude_sdk.dedup_tools import DedupingAgentTools
from band.runtime.participants import BOTH_AUDIENCES_ERROR
from tests.integrations.claude_sdk.dedup.kit import _make_inner


class TestEveryoneDedup:
    async def test_everyone_has_its_own_key_and_replays_its_receipt(self) -> None:
        inner = _make_inner()
        tools = DedupingAgentTools(inner)
        inner.send_message.side_effect = [{"id": "named"}, {"id": "everyone"}]

        named = await tools.send_message("hi")
        everyone = await tools.send_message("hi", everyone=True)
        retried = await tools.send_message("hi", everyone=True)

        assert named == {"id": "named"}
        assert everyone == retried == {"id": "everyone"}
        assert inner.send_message.await_args_list == [
            call("hi", None),
            call("hi", None, everyone=True),
        ]

    async def test_mixed_audience_cannot_hit_the_everyone_cache(self) -> None:
        inner = _make_inner()
        tools = DedupingAgentTools(inner)
        await tools.send_message("hi", everyone=True)

        with pytest.raises(BandToolError, match=BOTH_AUDIENCES_ERROR):
            await tools.send_message("hi", [""], everyone=True)

        inner.send_message.assert_awaited_once()
