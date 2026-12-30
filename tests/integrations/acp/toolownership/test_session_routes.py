"""Each session setup gets its own Band endpoint, and a cancelled one is retired."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlsplit

import pytest
from acp.schema import LoadSessionResponse

from band.integrations.acp.client_types import ACPClientSessionState
from band.integrations.acp.types import CANCELLED_STOP
from tests.integrations.acp.acp_toolkit import (
    DEFAULT_ROOM,
    FakeACPAgent,
    acp_adapter,
    fake_agent_config,
)
from tests.integrations.acp.acp_toolkit.agent import END_TURN_STOP
from tests.integrations.acp.acp_toolkit.mcpresolver import (
    HeldResolver,
    Resolver,
    http_server,
)
from tests.integrations.acp.toolownership.kit import (
    HeldPrompts,
    band_server,
    prompted,
    send_message,
    stop_confirmed,
    texts,
)
from tests.mcpclient import advertised_session
from tests.toolkit.tasks import background

pytestmark = pytest.mark.timeout(60)


def injected(**settings: Any) -> Any:
    return fake_agent_config(inject_band_tools=True, **settings)


class RememberingAgent(FakeACPAgent):
    """An agent that keeps the Band URL of every session it was asked to load,
    including those it reports missing."""

    def __init__(self) -> None:
        super().__init__(supports_session_load=True)
        self.load_urls: list[str] = []

    async def load_session(
        self, cwd: str, session_id: str, mcp_servers: Any = None, **kwargs: Any
    ) -> LoadSessionResponse:
        self.load_urls.append(mcp_servers[-1].url)
        return await super().load_session(cwd, session_id, mcp_servers, **kwargs)


class TestSessionRoutes:
    async def test_two_rooms_and_two_adapters_never_share_a_route(self) -> None:
        """A client holding one adapter's token still cannot reach another
        room's turn: each posts only through its own session's endpoint."""
        shared, other = FakeACPAgent(), FakeACPAgent()
        prompts, others = HeldPrompts(shared), HeldPrompts(other)
        async with (
            acp_adapter(shared, injected()) as one,
            acp_adapter(other, injected()) as two,
            prompted(one, prompts, "a", room="room-1") as first,
            prompted(one, prompts, "b", room="room-2") as second,
            prompted(two, others, "c", room="room-1") as third,
        ):
            turns = [first, second, third]
            servers = [
                band_server(shared, first.session_id),
                band_server(shared, second.session_id),
                band_server(other, third.session_id),
            ]
            for number, server in enumerate(servers):
                async with advertised_session(server) as client:
                    await send_message(client, f"from {number}")
            for turn in turns:
                await turn.finish()

        urls = [urlsplit(server.url) for server in servers]
        assert len({url.path for url in urls}) == 3
        assert urls[0].netloc == urls[1].netloc != urls[2].netloc
        assert texts(turns) == [["from 0"], ["from 1"], ["from 2"]]

    async def test_a_follow_up_keeps_its_session_and_endpoint(self) -> None:
        agent, resolver = FakeACPAgent(http=True), Resolver(http_server())
        async with acp_adapter(agent, injected(), resolve_mcp_servers=resolver) as acp:
            await acp.send("one")
            await acp.send("two")

        assert len(agent.sessions) == 1
        assert len(resolver.workspaces) == 1

    async def test_a_provider_reported_cancellation_retires_the_session(self) -> None:
        agent = FakeACPAgent(supports_session_load=True)
        async with acp_adapter(agent, injected()) as acp:
            await acp.send("seed")
            cancelled = acp.session_id(DEFAULT_ROOM)
            cancelled_url = band_server(agent, cancelled).url
            agent.stops_with(CANCELLED_STOP)
            await acp.send("cancelled by the agent")
            records = acp.last_reply.events
            agent.stops_with(END_TURN_STOP)
            await acp.send("next")
            replacement = acp.session_id(DEFAULT_ROOM)
            await acp.retired_sessions_closed()

        assert replacement != cancelled
        assert band_server(agent, replacement).url != cancelled_url
        assert agent.closed_sessions == [cancelled]
        assert cancelled not in str(records)

    @pytest.mark.parametrize("inject", [True, False], ids=["injected", "not-injected"])
    async def test_a_retired_session_is_not_restored_from_stale_history(
        self, inject: bool
    ) -> None:
        """The history still names the retired session while its close is held."""
        agent = FakeACPAgent(supports_session_load=True).knows_session("kept")
        prompts = HeldPrompts(agent)
        history = ACPClientSessionState(room_to_session={DEFAULT_ROOM: "kept"})
        async with acp_adapter(
            agent, fake_agent_config(inject_band_tools=inject)
        ) as acp:
            async with background(
                acp.send("first", history=history, bootstrap=True)
            ) as first:
                gate = await prompts.reached(1)
                acp.adapter.backend_turns.cancel(DEFAULT_ROOM)
                await acp.adapter.backend_turns.drain()
                gate.release.set()
                await first
            async with background(
                acp.send("second", history=history, bootstrap=True)
            ) as second:
                (await prompts.reached(2)).release.set()
                await second
            assert acp.session_id(DEFAULT_ROOM) != "kept"

        assert agent.session_load_requests == ["kept"]
        assert len(agent.session_ids()) == 1

    async def test_a_load_miss_moves_the_replacement_to_a_new_route(self) -> None:
        """The endpoint offered to the lost session is refused, the external
        servers are resolved once, and the transcript is replayed once."""
        agent, resolver = RememberingAgent(), Resolver(http_server())
        history = ACPClientSessionState(
            room_to_session={DEFAULT_ROOM: "gone"},
            replay_messages=["[Alice]: the heron landed"],
        )
        async with acp_adapter(agent, injected(), resolve_mcp_servers=resolver) as acp:
            await acp.send("hello", history=history, bootstrap=True)
            await acp.send("again")
            created = band_server(agent, acp.session_id(DEFAULT_ROOM))
            routes = list(acp.adapter._routes)

        [lost_url] = agent.load_urls
        assert created.url != lost_url
        assert len(resolver.workspaces) == 1
        assert ["the heron landed" in prompt for prompt in agent.prompt_texts()] == [
            True,
            False,
        ]
        assert [key for key in routes if key in created.url] == routes

    async def test_an_abandoned_setup_leaves_no_route_behind(self) -> None:
        agent, resolver = FakeACPAgent(http=True), HeldResolver()
        async with acp_adapter(agent, injected(), resolve_mcp_servers=resolver) as acp:
            async with background(acp.send("abandoned")) as abandoned:
                await resolver.entered.wait()
                abandoned.cancel()
                resolver.settle.set()
                await asyncio.gather(abandoned, return_exceptions=True)
            await acp.send("next")
            routes = list(acp.adapter._routes)
            url = band_server(agent, acp.session_id(DEFAULT_ROOM)).url

        assert len(agent.sessions) == len(routes) == 1
        assert routes[0] in url

    async def test_a_late_close_of_the_old_session_leaves_the_new_route_working(
        self,
    ) -> None:
        agent = FakeACPAgent()
        prompts = HeldPrompts(agent)
        async with (
            acp_adapter(agent, injected()) as acp,
            prompted(acp, prompts, "first") as first,
        ):
            await stop_confirmed(acp, first)
            async with (
                prompted(acp, prompts, "second") as second,
                advertised_session(band_server(agent, second.session_id)) as client,
            ):
                await acp.retired_sessions_closed()
                served = await send_message(client, "still served")
                await second.finish()

        assert not served.isError
        assert texts([first, second]) == [[], ["still served"]]

    async def test_leaving_the_room_discards_its_route(self) -> None:
        agent = FakeACPAgent()
        async with acp_adapter(agent, injected()) as acp:
            await acp.send("hello")
            await acp.adapter.on_cleanup(DEFAULT_ROOM)

            assert acp.adapter._routes == {}
