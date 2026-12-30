"""Letta's HTTP surface for the released client: one stopped run and the next."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence

import httpx

from band.integrations.letta.runresponse import (
    CANCELLED_STOP_REASON,
    VERIFIED_SERVER_VERSION,
)
from tests.adapters.letta.compaction.peer import RUN, frame, phase
from tests.adapters.letta.unconfirmed.kit import AGENT_ID

MESSAGES = f"/v1/agents/{AGENT_ID}/messages"
CANCEL = f"{MESSAGES}/cancel"


class CancellableRun(httpx.AsyncByteStream):
    """A foreground run that ends its response once it is cancelled."""

    def __init__(self) -> None:
        self.cancelled = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield frame(phase("ping"))
        await self.cancelled.wait()
        yield frame(
            {"message_type": "stop_reason", "stop_reason": CANCELLED_STOP_REASON}
        )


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
