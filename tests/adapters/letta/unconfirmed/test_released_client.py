"""The released Letta client's own stream and retries settle a stopped run."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence

import httpx
import pytest
from letta_client import AsyncLetta

from band.core.exceptions import ProviderUnavailableError
from band.integrations.letta.runresponse import VERIFIED_SERVER_VERSION
from tests.adapters.letta.compaction.peer import RUN, frame, phase
from tests.adapters.letta.lettakit import SELF_HOSTED
from tests.adapters.letta.unconfirmed.kit import (
    AGENT_ID,
    StreamingMode,
    adapter_over_recording_server,
    new_tools,
    stop,
)
from tests.framework_conformance.stopprobes import wait_until
from tests.framework_conformance.turnprobes import turn_input
from tests.toolkit.tasks import background

MESSAGES = f"/v1/agents/{AGENT_ID}/messages"
CANCEL = f"{MESSAGES}/cancel"


class CancellableRun(httpx.AsyncByteStream):
    """A foreground run that ends its response once it is cancelled."""

    def __init__(self) -> None:
        self.cancelled = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield frame(phase("ping"))
        await self.cancelled.wait()
        yield frame({"message_type": "stop_reason", "stop_reason": "cancelled"})


class LettaServer:
    """Letta's HTTP surface for one stopped run and the turn after it.

    ``refusals`` answer the first creates, before any run starts.
    """

    def __init__(self, refusals: Sequence[int]) -> None:
        self.refusals = list(refusals)
        self.run = CancellableRun()
        self.creates = 0
        self.cancel_bodies: list[dict[str, list[str]]] = []

    async def respond(self, request: httpx.Request) -> httpx.Response:
        match request.url.path:
            case "/v1/health/":
                return httpx.Response(
                    200, json={"status": "ok", "version": VERIFIED_SERVER_VERSION}
                )
            case path if path == CANCEL:
                self.cancel_bodies.append(json.loads(request.content))
                self.run.cancelled.set()
                return httpx.Response(200, json={RUN: "cancelled"})
            case path if path == MESSAGES:
                self.creates += 1
                if self.refusals:
                    return httpx.Response(
                        self.refusals.pop(0), headers={"retry-after-ms": "1"}
                    )
                return self._stream()
            case path:
                raise AssertionError(f"unexpected Letta request: {path}")

    def _stream(self) -> httpx.Response:
        headers = {"Content-Type": "text/event-stream"}
        if not self.run.cancelled.is_set():
            return httpx.Response(200, headers=headers, stream=self.run)
        answer = [
            phase("assistant_message", content="answered"),
            phase("stop_reason", stop_reason="end_turn"),
        ]
        return httpx.Response(
            200, headers=headers, content=b"".join(map(frame, answer))
        )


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
