"""The released Letta client's own stream and retries settle a stopped run."""

from __future__ import annotations

import httpx
import pytest
from letta_client import AsyncLetta

from band.core.exceptions import ProviderUnavailableError
from tests.adapters.letta.compaction.peer import RUN
from tests.adapters.letta.lettakit import SELF_HOSTED
from tests.adapters.letta.unconfirmed.httppeer import LettaServer
from tests.adapters.letta.unconfirmed.kit import (
    StreamingMode,
    adapter_over_recording_server,
    new_tools,
    stop,
)
from tests.framework_conformance.stopprobes import wait_until
from tests.framework_conformance.turnprobes import turn_input
from tests.toolkit.tasks import background


class TestReleasedClient:
    async def test_the_run_is_cancelled_by_id_and_the_next_turn_answered(self) -> None:
        followup = new_tools()
        server = LettaServer(refusals=[])
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(server.respond)) as http,
            AsyncLetta(api_key="test", base_url=SELF_HOSTED, http_client=http) as letta,
        ):
            adapter, _ = adapter_over_recording_server(StreamingMode.PER_ROOM)
            adapter._client = letta
            async with background(adapter.on_event(turn_input(new_tools()))) as turn:
                await wait_until(lambda: server.creates == 1)
                await stop(adapter, turn)
                await adapter.backend_turns.drain()
            await adapter.on_event(turn_input(followup))

        assert server.cancel_bodies == [{"run_ids": [RUN]}]
        assert followup.chat == ["answered"]

    async def test_a_request_the_client_re_sent_keeps_the_room_closed(self) -> None:
        server = LettaServer(refusals=[503])
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(server.respond)) as http,
            AsyncLetta(api_key="test", base_url=SELF_HOSTED, http_client=http) as letta,
        ):
            adapter, _ = adapter_over_recording_server(StreamingMode.PER_ROOM)
            adapter._client = letta
            async with background(adapter.on_event(turn_input(new_tools()))) as turn:
                await wait_until(lambda: server.creates == 2)
                await stop(adapter, turn)
                await adapter.backend_turns.drain()
            with pytest.raises(ProviderUnavailableError):
                await adapter.on_event(turn_input(new_tools()))

        assert server.creates == 2
