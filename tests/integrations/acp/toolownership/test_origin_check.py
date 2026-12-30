"""A preset's stricter origin check can only refuse, after the base checks."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from mcp import ClientSession

from band.core.protocols import AgentToolsProtocol
from band.integrations.acp.client_adapter import ACPClientAdapter
from band.integrations.acp.client_types import ToolOrigin
from band.integrations.mcp.request import request_metadata
from band.runtime.tools import BandTool
from tests.integrations.acp.acp_toolkit import (
    DEFAULT_ROOM,
    FakeACPAgent,
    fake_agent_config,
    started_acp_adapter,
)
from tests.integrations.acp.toolownership.kit import (
    HeldPrompts,
    band_server,
    prompted,
    send_message,
    stop_confirmed,
)
from tests.mcpclient import advertised_session

pytestmark = pytest.mark.timeout(60)

PROOF = "test/session"


class CheckedAdapter(ACPClientAdapter):
    """An adapter whose origin check is scripted and records what it saw."""

    def __init__(self, check: Callable[[ToolOrigin], Any]) -> None:
        super().__init__(fake_agent_config(inject_band_tools=True))
        self.check = check
        self.seen: list[ToolOrigin] = []

    def _accept_tool_origin(self, origin: ToolOrigin) -> bool:
        self.seen.append(origin)
        return self.check(origin)


def unreadable(origin: ToolOrigin) -> bool:
    raise LookupError(f"no evidence for {origin.session_id}")


def names_its_session(origin: ToolOrigin) -> bool:
    """Whether the request itself carries the session its route belongs to."""
    return request_metadata().get(PROOF) == origin.session_id


async def send_proving(client: ClientSession, content: str, session: Any) -> bool:
    """Send ``content`` claiming to come from ``session``; whether it was served."""
    result = await client.call_tool(
        BandTool.SEND_MESSAGE,
        {"content": content, "mentions": ["@alice"]},
        meta={PROOF: session},
    )
    return not result.isError


class TestOriginCheck:
    @pytest.mark.parametrize(
        "check",
        [unreadable, lambda origin: False, lambda origin: None, lambda origin: 1],
        ids=["raises", "false", "none", "truthy"],
    )
    async def test_only_an_explicit_true_admits_a_call(
        self, check: Callable[[ToolOrigin], Any]
    ) -> None:
        agent = FakeACPAgent()
        prompts, adapter = HeldPrompts(agent), CheckedAdapter(check)
        async with (
            started_acp_adapter(adapter, agent) as acp,
            prompted(acp, prompts, "hello") as turn,
            advertised_session(band_server(agent, turn.session_id)) as client,
        ):
            refused = await send_message(client, "unproven")
            adapter.check = lambda origin: True
            served = await send_message(client, "proven")
            await turn.finish()

        assert (refused.isError, served.isError) == (True, False)
        assert turn.tools.reply.texts == ["proven"]

    async def test_a_request_is_admitted_only_with_its_own_sessions_proof(
        self,
    ) -> None:
        agent = FakeACPAgent()
        prompts, adapter = HeldPrompts(agent), CheckedAdapter(names_its_session)
        async with (
            started_acp_adapter(adapter, agent) as acp,
            prompted(acp, prompts, "hello") as turn,
            advertised_session(band_server(agent, turn.session_id)) as client,
        ):
            served = [
                await send_proving(client, content, session)
                for content, session in (
                    ("wrong", "another-session"),
                    ("malformed", {"id": turn.session_id}),
                    ("missing", None),
                    ("right", turn.session_id),
                )
            ]
            await turn.finish()

        assert served == [False, False, False, True]
        assert turn.tools.reply.texts == ["right"]

    async def test_a_retired_route_never_reaches_a_permissive_check(self) -> None:
        agent = FakeACPAgent()
        prompts, adapter = HeldPrompts(agent), CheckedAdapter(lambda origin: True)
        async with (
            started_acp_adapter(adapter, agent) as acp,
            prompted(acp, prompts, "first") as first,
            advertised_session(band_server(agent, first.session_id)) as late,
        ):
            await stop_confirmed(acp, first)
            async with prompted(acp, prompts, "second") as second:
                refused = await send_message(late, "late")
                await second.finish()

        assert refused.isError
        assert adapter.seen == []

    async def test_the_origin_names_the_prompt_and_nothing_mutable(self) -> None:
        """Two prompts share the session, so only ``prompt_id`` tells them apart."""
        agent = FakeACPAgent()
        prompts, adapter = HeldPrompts(agent), CheckedAdapter(lambda origin: True)
        async with started_acp_adapter(adapter, agent) as acp:
            for content in ("first", "second"):
                async with (
                    prompted(acp, prompts, content) as turn,
                    advertised_session(band_server(agent, turn.session_id)) as client,
                ):
                    await send_message(client, content)
                    await turn.finish()
            session_id = acp.session_id(DEFAULT_ROOM)

        first, second = adapter.seen
        assert first.session_id == second.session_id == session_id
        assert first.room_id == second.room_id == DEFAULT_ROOM
        assert first.prompt_id != second.prompt_id

    async def test_an_unknown_route_owns_no_tools(self) -> None:
        adapter = CheckedAdapter(lambda origin: True)

        tools: AgentToolsProtocol | None = adapter._admitted_tools(DEFAULT_ROOM)

        assert tools is None
        assert adapter.seen == []
