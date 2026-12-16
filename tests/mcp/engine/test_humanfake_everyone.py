"""The human-tools fake refuses sends that it cannot model."""

from __future__ import annotations

from tests.mcp.conftest import FakeHumanTools


class TestHumanFakeEveryone:
    async def test_fake_refuses_everyone(self) -> None:
        result = await FakeHumanTools().send_my_chat_message(
            "room", "hi", everyone=True
        )
        assert result == "Error: FakeHumanTools does not support everyone"
