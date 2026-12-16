"""The installed Parlant tool transport keeps the named-only message contract."""

from __future__ import annotations

import pytest

from band.integrations.parlant.tools import create_parlant_tools
from band.testing.fake_tools import FakeAgentTools
from tests.integrations.parlant.enginecontext import bind_engine_tools
from tests.integrations.parlant.helpers import SESSION_ID, ToolServer
from tests.testing.support import seeded_participant

pytest.importorskip("parlant.sdk")


class TestEveryoneSchema:
    @pytest.mark.parametrize("flag", [True, "false"])
    async def test_unadvertised_flag_is_refused_before_sending(
        self, plugin_server: ToolServer, flag: bool | str
    ) -> None:
        from parlant.core.tools import ToolExecutionError  # noqa: PLC0415 -- optional locked extra

        tools = FakeAgentTools(
            participants=[seeded_participant("peer", handle="everyone")]
        )
        await bind_engine_tools(SESSION_ID, tools)
        await plugin_server.enable(create_parlant_tools())
        schema = await plugin_server.advertised("band_send_message")
        assert set(schema["parameters"]) == {"content", "mentions"}
        assert "everyone" not in schema["description"]
        descriptor, _ = schema["parameters"]["mentions"]
        assert "everyone" not in descriptor["description"]

        with pytest.raises(ToolExecutionError, match="Argument mismatch"):
            await plugin_server.call(
                "band_send_message",
                session_id=SESSION_ID,
                arguments={"content": "hi", "mentions": "everyone", "everyone": flag},
            )

        assert tools.messages_sent == []
        result = await plugin_server.call(
            "band_send_message",
            session_id=SESSION_ID,
            arguments={"content": "hi", "mentions": "everyone"},
        )
        assert result == "Message sent to everyone"
        assert tools.messages_sent == [
            {"id": "msg-0", "content": "hi", "mentions": ["everyone"]}
        ]
