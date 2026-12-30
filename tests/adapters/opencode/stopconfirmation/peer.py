"""An HTTP/SSE peer with gated submissions and independently delivered idle events."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from band.adapters.opencode.adapter import MCP_REGISTRATION_CONNECTED_STATUS
from band.core.types import AgentInput
from band.testing import FakeAgentTools
from tests.adapters.hold import Hold
from tests.adapters.opencode.helpers import (
    batch_input,
    event_message_updated,
    event_session_busy,
    event_text_part,
    event_user_message_updated,
    make_platform_message,
)
from tests.adapters.opencode.resume.kit import answer, room_tools


class EventStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.frames: asyncio.Queue[tuple[dict[str, Any] | None, asyncio.Event]] = (
            asyncio.Queue()
        )
        self.closed = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            event, handled = await self.frames.get()
            if event is None:
                raise httpx.ReadTimeout("injected event stream timeout")
            yield f"data: {json.dumps(event)}\n\n".encode()
            handled.set()

    async def aclose(self) -> None:
        self.closed.set()

    def disconnect(self) -> asyncio.Event:
        self.frames.put_nowait((None, asyncio.Event()))
        return self.enqueue({"type": "server.connected", "properties": {}})

    def enqueue(self, event: dict[str, Any]) -> asyncio.Event:
        handled = asyncio.Event()
        self.frames.put_nowait((event, handled))
        return handled


class OpencodePeer:
    """Keep abort acknowledgment separate from the server's terminal evidence."""

    def __init__(self) -> None:
        self.events = EventStream()
        self.first_prompt = Hold()
        self.fail_first = False
        self.prompt_ids: list[str] = []
        self.status_read = asyncio.Event()
        self.status_gate: Hold | None = None
        self.status: httpx.Response | Exception = httpx.Response(200, json={})
        self.history: list[dict[str, Any]] = []
        self.older: list[dict[str, Any]] = []
        self.history_gate: Hold | None = None
        self.sessions: list[str] = []
        self.prompts: list[str] = []
        self.aborted = asyncio.Event()

    def prompt(self) -> dict[str, Any]:
        return {
            "info": {
                "role": "user",
                "sessionID": self.sessions[0],
                "id": self.prompt_ids[0],
            },
            "parts": [],
        }

    def reply(self, parent: str, text: str, finish: str = "stop") -> dict[str, Any]:
        session = self.sessions[0]
        message = f"reply-{parent}"
        info = event_message_updated(session, message, parent_id=parent)["properties"][
            "info"
        ]
        part = event_text_part(session, message, text)["properties"]["part"]
        return {
            "info": {**info, "finish": finish, "time": {"created": 1, "completed": 2}},
            "parts": [part],
        }

    async def request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        match request.method, path:
            case "GET", "/event":
                self.events.closed.clear()
                return httpx.Response(
                    200,
                    stream=self.events,
                    headers={"Content-Type": "text/event-stream"},
                )
            case "GET", "/session/status":
                self.status_read.set()
                if self.status_gate:
                    await self.status_gate.wait()
                if isinstance(self.status, Exception):
                    raise self.status
                return self.status
            case "GET", _ if path.endswith("/message"):
                assert path == f"/session/{self.sessions[0]}/message"
                if self.history_gate:
                    await self.history_gate.wait()
                if "before" in request.url.params:
                    assert request.url.params["before"] == "older" and self.older
                    return httpx.Response(200, json=self.older)
                headers = {"X-Next-Cursor": "older"} if self.older else {}
                return httpx.Response(200, json=self.history, headers=headers)
            case "GET", _ if path.startswith("/session/"):
                session = path.split("/")[2]
                assert session in self.sessions
                return httpx.Response(200, json={"id": session})
            case "POST", "/mcp":
                name = json.loads(request.content)["name"]
                return httpx.Response(
                    200, json={name: {"status": MCP_REGISTRATION_CONNECTED_STATUS}}
                )
            case "POST", "/session":
                session = f"session-{len(self.sessions) + 1}"
                self.sessions.append(session)
                return httpx.Response(200, json={"id": session})
            case "POST", _ if path.startswith("/mcp/") and path.endswith("/disconnect"):
                return httpx.Response(200, json={})
            case "POST", _ if path.endswith("/prompt_async"):
                session = path.split("/")[2]
                self.prompts.append(session)
                self.prompt_ids.append(json.loads(request.content)["messageID"])
                self.events.enqueue(
                    event_user_message_updated(session, self.prompt_ids[-1])
                )
                self.events.enqueue(event_session_busy(session))
                if len(self.prompts) == 1:
                    await self.first_prompt.wait()
                    if self.fail_first:
                        return httpx.Response(
                            500, json={"error": "injected submission failure"}
                        )
                else:
                    for event in answer(session, f"reply-{len(self.prompts)}"):
                        self.events.enqueue(event)
                return httpx.Response(204)
            case "POST", _ if path.endswith("/abort"):
                self.aborted.set()
                return httpx.Response(200, json=True)
            case _:
                raise AssertionError(f"Unexpected request: {request.method} {path}")


def turn(room: str = "room-1", tools: FakeAgentTools | None = None) -> AgentInput:
    return batch_input(
        [make_platform_message(room_id=room)],
        tools or room_tools(),
        is_session_bootstrap=True,
    )
