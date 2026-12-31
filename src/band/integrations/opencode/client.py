"""HTTP client for the OpenCode server API."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, TypeAdapter

from band.integrations.opencode.events import (
    OpencodeMessageInfo,
    OpencodePart,
    OpencodeRole,
    OpencodeSessionStatus,
)

logger = logging.getLogger(__name__)

_EVENT_READ_TIMEOUT_S = 60.0


ApprovalReply = Literal["once", "always", "reject"]


class StoredReplyInfo(OpencodeMessageInfo):
    """OpenCode writes time.completed during step cleanup, after finish."""

    time: dict[str, int] = Field(default_factory=dict)
    finish: str | None = None

    @property
    def complete(self) -> bool:
        if self.error is not None and not self.error.is_empty:
            return True
        # A content filter error is persisted separately after the step.
        return "completed" in self.time and self.finish != "content-filter"


class SessionMessage(BaseModel):
    """A stored OpenCode message with its final parts."""

    info: StoredReplyInfo
    parts: list[OpencodePart]


_MESSAGE_PAGE = TypeAdapter(list[dict[str, Any]])
_MESSAGE_PAGE_SIZE = 50


def _automatic_compaction(entry: dict[str, Any]) -> bool:
    """Only OpenCode-marked continuations can bridge two user messages."""
    parts = entry.get("parts")
    if not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict):
        return False
    part = parts[0]
    if part.get("type") == "compaction":
        return part.get("auto") is True
    metadata = part.get("metadata")
    return (
        part.get("type") == "text"
        and part.get("synthetic") is True
        and isinstance(metadata, dict)
        and metadata.get("compaction_continue") is True
    )


def _overflow_compaction(entry: dict[str, Any]) -> bool:
    """The compaction of a prompt that overflowed, after which OpenCode repeats
    that prompt's message, unmarked, under a new id."""
    return _automatic_compaction(entry) and entry["parts"][0].get("overflow") is True


@runtime_checkable
class SessionReader(Protocol):
    """Optional recovery support for clients that can read session state."""

    async def idle_replies(
        self, session_id: str, prompt_id: str
    ) -> list[SessionMessage]: ...


class OpencodeClientProtocol(Protocol):
    """Interface used by the adapter for OpenCode transport calls."""

    async def create_session(
        self,
        *,
        title: str | None = None,
    ) -> dict[str, Any]: ...

    async def get_session(self, session_id: str) -> dict[str, Any]: ...

    async def health(self) -> None: ...

    async def prompt_async(
        self,
        session_id: str,
        *,
        parts: list[dict[str, Any]],
        message_id: str | None = None,
        system: str | None = None,
        model: dict[str, str] | None = None,
        agent: str | None = None,
        variant: str | None = None,
        tools: dict[str, bool] | None = None,
    ) -> None: ...

    async def reply_permission(
        self, permission_id: str, *, reply: ApprovalReply, message: str | None = None
    ) -> None: ...

    async def reply_question(
        self, request_id: str, *, answers: list[list[str]]
    ) -> None: ...

    async def abort_session(self, session_id: str) -> None: ...

    async def register_mcp_server(
        self, *, name: str, url: str, headers: dict[str, str]
    ) -> dict[str, Any]: ...

    async def disconnect_mcp_server(self, name: str) -> None: ...

    def iter_events(self) -> AsyncIterator[dict[str, Any]]: ...

    async def close(self) -> None: ...


class HttpOpencodeClient(OpencodeClientProtocol):
    """Minimal async client for the OpenCode HTTP and SSE API."""

    def __init__(
        self,
        *,
        base_url: str,
        directory: str | None = None,
        workspace: str | None = None,
        timeout_s: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers: dict[str, str] = {}
        if directory:
            headers["x-opencode-directory"] = (
                quote(directory)
                if any(ord(ch) > 127 for ch in directory)
                else directory
            )
        if workspace:
            headers["x-opencode-workspace"] = workspace

        self._directory = directory
        self._workspace = workspace
        self._last_event_id: str | None = None
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=httpx.Timeout(30.0, read=timeout_s),
            transport=transport,
        )

    def _query_params(self) -> dict[str, str]:
        params: dict[str, str] = {}
        if self._directory:
            params["directory"] = self._directory
        if self._workspace:
            params["workspace"] = self._workspace
        return params

    async def health(self) -> None:
        """Probe the server's health endpoint; raises when unreachable."""
        response = await self._client.get("/global/health")
        response.raise_for_status()

    async def create_session(
        self,
        *,
        title: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if title:
            payload["title"] = title

        response = await self._client.post(
            "/session",
            params=self._query_params(),
            json=payload or None,
        )
        response.raise_for_status()
        return response.json()

    async def get_session(self, session_id: str) -> dict[str, Any]:
        response = await self._client.get(
            f"/session/{session_id}",
            params=self._query_params(),
        )
        response.raise_for_status()
        return response.json()

    async def idle_replies(
        self, session_id: str, prompt_id: str
    ) -> list[SessionMessage]:
        """Verify idleness *after* reading the reply: a prompt can start mid-read."""
        replies = await self._completed_steps(session_id, prompt_id)
        if not replies:
            return []
        status = await self._client.get("/session/status", params=self._query_params())
        status.raise_for_status()
        sessions = status.json()
        if not isinstance(sessions, dict):
            raise ValueError("Invalid OpenCode status map")
        # OpenCode removes idle sessions from this map.
        if session_id in sessions and sessions[session_id] != {
            "type": OpencodeSessionStatus.IDLE
        }:
            return []
        # A tool step can be complete while the prompt is still running.
        # The final assistant message may have landed during the status read.
        if any(part.type == "tool" for part in replies[-1].parts):
            return await self._completed_steps(session_id, prompt_id)
        return replies

    async def _completed_steps(
        self, session_id: str, prompt_id: str
    ) -> list[SessionMessage]:
        replies: list[SessionMessage] = []
        parent: str | None = None
        repeats_prompt = False
        async for entry in self._recent_messages(session_id):
            info = entry.get("info")
            if not isinstance(info, dict) or info.get("sessionID") != session_id:
                continue
            if info.get("role") == OpencodeRole.ASSISTANT and parent is None:
                replies.append(SessionMessage.model_validate(entry))
            if info.get("role") != OpencodeRole.USER:
                continue
            if not parent:
                parent = info.get("id")
                if not parent:
                    return []
            if repeats_prompt and not _overflow_compaction(entry):
                return []
            if info.get("id") == prompt_id:
                steps = [
                    reply for reply in reversed(replies) if reply.info.answers(parent)
                ]
                return steps if steps and steps[-1].info.complete else []
            # An unmarked message is ours only if an overflow came right before it.
            repeats_prompt = not _automatic_compaction(entry)
        return []

    async def _recent_messages(self, session_id: str) -> AsyncIterator[dict[str, Any]]:
        """Walk backward only to the outstanding prompt, even in long-lived rooms."""
        params = self._query_params()
        params["limit"] = str(_MESSAGE_PAGE_SIZE)
        while True:
            response = await self._client.get(
                f"/session/{session_id}/message", params=params
            )
            response.raise_for_status()
            page = _MESSAGE_PAGE.validate_json(response.content)
            for entry in reversed(page):
                yield entry
            cursor = response.headers.get("X-Next-Cursor")
            if not page or not cursor or cursor == params.get("before"):
                return
            params["before"] = cursor

    async def prompt_async(
        self,
        session_id: str,
        *,
        parts: list[dict[str, Any]],
        message_id: str | None = None,
        system: str | None = None,
        model: dict[str, str] | None = None,
        agent: str | None = None,
        variant: str | None = None,
        tools: dict[str, bool] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"parts": parts}
        if message_id is not None:
            payload["messageID"] = message_id
        if system:
            payload["system"] = system
        if model:
            payload["model"] = model
        if agent:
            payload["agent"] = agent
        if variant:
            payload["variant"] = variant
        if tools:
            payload["tools"] = tools

        response = await self._client.post(
            f"/session/{session_id}/prompt_async",
            params=self._query_params(),
            json=payload,
        )
        response.raise_for_status()

    async def reply_permission(
        self, permission_id: str, *, reply: ApprovalReply, message: str | None = None
    ) -> None:
        # Only this route carries ``message``. OpenCode ends the turn on a bare
        # reject but hands a reject with a message back to the model.
        payload: dict[str, str] = {"reply": reply}
        if message:
            payload["message"] = message
        response = await self._client.post(
            f"/permission/{permission_id}/reply",
            params=self._query_params(),
            json=payload,
        )
        response.raise_for_status()

    async def reply_question(
        self, request_id: str, *, answers: list[list[str]]
    ) -> None:
        response = await self._client.post(
            f"/question/{request_id}/reply",
            params=self._query_params(),
            json={"answers": answers},
        )
        response.raise_for_status()

    async def abort_session(self, session_id: str) -> None:
        response = await self._client.post(
            f"/session/{session_id}/abort",
            params=self._query_params(),
        )
        response.raise_for_status()

    async def register_mcp_server(
        self, *, name: str, url: str, headers: dict[str, str]
    ) -> dict[str, Any]:
        response = await self._client.post(
            "/mcp",
            params=self._query_params(),
            json={
                "name": name,
                "config": {"type": "remote", "url": url, "headers": headers},
            },
        )
        response.raise_for_status()
        return response.json()

    async def disconnect_mcp_server(self, name: str) -> None:
        response = await self._client.post(
            f"/mcp/{name}/disconnect",
            params=self._query_params(),
        )
        response.raise_for_status()

    async def iter_events(self) -> AsyncIterator[dict[str, Any]]:
        headers: dict[str, str] = {}
        if self._last_event_id:
            headers["Last-Event-ID"] = self._last_event_id

        async with self._client.stream(
            "GET",
            "/event",
            params=self._query_params(),
            headers=headers,
            timeout=httpx.Timeout(
                None,
                connect=self._client.timeout.connect,
                read=_EVENT_READ_TIMEOUT_S,
            ),
        ) as response:
            response.raise_for_status()

            event_name: str | None = None
            event_id: str | None = None
            event_id_seen = False
            data_lines: list[str] = []

            async for line in response.aiter_lines():
                if line == "":
                    # Commit the id on dispatch, before yielding: the SSE spec
                    # sets the last-event-id buffer from the field itself, not
                    # from whether the consumer handled the event. So a
                    # reconnect resumes after this event even if handling it
                    # raised -- replaying it forever would be worse.
                    if event_id_seen:
                        self._last_event_id = event_id or None
                    if data_lines:
                        payload = "\n".join(data_lines)
                        try:
                            event = json.loads(payload)
                        except json.JSONDecodeError:
                            logger.warning(
                                "Skipping malformed OpenCode SSE payload: %s",
                                payload,
                            )
                        else:
                            if (
                                event_name
                                and isinstance(event, dict)
                                and "type" not in event
                            ):
                                event["type"] = event_name
                            if isinstance(event, dict):
                                yield event
                    event_name = None
                    event_id = None
                    event_id_seen = False
                    data_lines = []
                    continue

                if line.startswith("event:"):
                    event_name = line[6:].strip() or None
                    continue

                if line.startswith("id:"):
                    event_id_seen = True
                    event_id = line[3:]
                    event_id = event_id.removeprefix(" ")
                    continue

                if line.startswith("data:"):
                    data = line[5:]
                    data = data.removeprefix(" ")
                    data_lines.append(data)

    async def close(self) -> None:
        await self._client.aclose()
