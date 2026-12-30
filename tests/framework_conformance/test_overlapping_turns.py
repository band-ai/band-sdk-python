"""An adapter serving overlapping turns keeps each call on its own turn's tools."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from band.runtime.tools import BandTool
from tests.framework_conformance.turnprobes import (
    ToolCall,
    turn_input,
    user_message,
)
from tests.framework_conformance.turnprobes.toolloop import (
    TOOL_LOOP_ADAPTERS,
    OpenAdapter,
    RoomTools,
)
from tests.toolkit.tasks import background

LOOKUP = ToolCall(BandTool.GET_PARTICIPANTS)


def reply(content: str) -> ToolCall:
    return ToolCall(BandTool.SEND_MESSAGE, {"content": content, "mentions": ["@alice"]})


def message_to(tools: RoomTools) -> Any:
    assert tools.room_id is not None
    return turn_input(tools, msg=replace(user_message(), room_id=tools.room_id))


class TestOverlappingTurns:
    @pytest.mark.parametrize("newer_room", ["room-older", "room-newer"])
    @pytest.mark.parametrize(
        "opened", TOOL_LOOP_ADAPTERS.values(), ids=list(TOOL_LOOP_ADAPTERS)
    )
    async def test_a_turn_resumed_after_another_ran_still_uses_its_own_tools(
        self, opened: OpenAdapter, newer_room: str
    ) -> None:
        older, newer = RoomTools("room-older"), RoomTools(newer_room)
        steps = [LOOKUP, reply("newer"), "Done.", reply("older"), "Done."]
        async with (
            opened(steps) as adapter,
            background(adapter.on_event(message_to(older))) as resumed,
        ):
            async with older.lookup:
                await adapter.on_event(message_to(newer))
            await resumed

        assert (older.chat, newer.chat) == (["older"], ["newer"])
        assert (older.turn.replied, newer.turn.replied) == (True, True)
