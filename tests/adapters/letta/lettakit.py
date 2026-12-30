"""Shared factories for the Letta adapter tests.

Mock builders for Letta API objects (messages, responses, agents,
conversations, MCP servers/tools, async streams) and platform messages, used
by the ``letta`` test package and the conformance probes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, create_autospec
from uuid import uuid4

import httpx
from letta_client import AsyncLetta
from letta_client.types.agents.tool_call import ToolCall
from letta_client.types.agents.tool_call_message import ToolCallMessage
from letta_client.types.agents.tool_return import ToolReturn
from letta_client.types.health_response import HealthResponse
from letta_client.types.tool_return_message import ToolReturnMessage
from pytest_httpx import HTTPXMock
from typing_extensions import Unpack

from band.adapters.letta import LettaAdapter, LettaAdapterConfig, RoomContext
from band.core.types import FeatureKwargs, PlatformMessage
from band.integrations.letta.prompts import render_tool_enforcement
from band.integrations.letta.runresponse import (
    CANCELLED_STOP_REASON,
    RETRY_COUNT_HEADER,
    VERIFIED_SERVER_VERSION,
)
from band.integrations.mcp import BandMCPBackendSettings
from band.integrations.mcp.backends import backend_tool_registrations
from band.runtime.tools import CHAT_ID_FIELD_NAME
from tests.mcp.toolresults import result_text
from tests.mcpclient import in_memory_backend_session

SELF_HOSTED = "http://letta.invalid"


def make_platform_message(
    room_id: str = "room-1", content: str = "hello"
) -> PlatformMessage:
    return PlatformMessage(
        id=str(uuid4()),
        room_id=room_id,
        content=content,
        sender_id="user-1",
        sender_type="User",
        sender_name="Alice",
        message_type="text",
        metadata={},
        created_at=datetime.now(UTC),
    )


def make_letta_message(msg_type: str, **kwargs: Any) -> MagicMock:
    """Create a fake Letta response message."""
    msg = MagicMock()
    msg.message_type = msg_type
    msg.run_id = "run-0"
    for key, value in kwargs.items():
        setattr(msg, key, value)
    return msg


def make_assistant_message(content: str = "Hello!") -> MagicMock:
    return make_letta_message("assistant_message", content=content)


def make_tool_call_message(
    tool_name: str = "band_send_message",
    arguments: str = '{"content": "Hi", "mentions": ["@alice"]}',
) -> ToolCallMessage:
    return make_grouped_call_message(
        [ToolCall(name=tool_name, arguments=arguments, tool_call_id=call_id(tool_name))]
    )


def make_tool_return_message(
    tool_name: str = "band_send_message",
    tool_return: str = '{"status": "ok"}',
    status: Literal["success", "error"] = "success",
) -> ToolReturnMessage:
    return make_grouped_return_message(
        [
            ToolReturn(
                type="tool",
                tool_return=tool_return,
                status=status,
                tool_call_id=call_id(tool_name),
            )
        ],
        name=tool_name,
    )


def call_id(tool_name: str) -> str:
    return f"call-{tool_name}"


def make_grouped_call_message(calls: list[ToolCall]) -> ToolCallMessage:
    """Letta's shape: ``tool_call`` repeats only the first of ``tool_calls``."""
    return ToolCallMessage(
        id=f"message-{calls[0].tool_call_id}",
        date=datetime.now(UTC),
        message_type="tool_call_message",
        tool_call=calls[0],
        tool_calls=calls,
    )


def make_grouped_return_message(
    returns: list[ToolReturn], *, name: str
) -> ToolReturnMessage:
    """Letta's shape: ``name``/``status``/``tool_call_id`` describe only the
    first of ``tool_returns``."""
    first = returns[0]
    return ToolReturnMessage(
        id=f"message-return-{first.tool_call_id}",
        date=datetime.now(UTC),
        message_type="tool_return_message",
        name=name,
        status=first.status,
        tool_call_id=first.tool_call_id,
        tool_return=str(first.tool_return),
        tool_returns=returns,
    )


def make_parallel_tool_messages(
    results: list[tuple[str, Literal["success", "error"]]],
    *,
    reverse_returns: bool,
) -> tuple[ToolCallMessage, ToolReturnMessage]:
    calls = [
        ToolCall(name=name, arguments="{}", tool_call_id=f"call-{index}")
        for index, (name, _status) in enumerate(results)
    ]
    returns = [
        ToolReturn(
            type="tool",
            tool_return="result",
            status=status,
            tool_call_id=call.tool_call_id,
        )
        for call, (_name, status) in zip(calls, results, strict=True)
    ]
    if reverse_returns:
        returns.reverse()
    return (
        make_grouped_call_message(calls),
        make_grouped_return_message(returns, name=calls[0].name),
    )


def make_stop_reason_message(stop_reason: str = "end_turn") -> MagicMock:
    return make_letta_message("stop_reason", stop_reason=stop_reason)


def make_letta_response(*messages: Any) -> LettaStream:
    """A complete Letta stream: Letta always closes a finished run with a
    typed stop reason, so one is added unless the messages carry their own."""
    return LettaStream(_with_stop_reason(messages))


def _with_stop_reason(messages: Sequence[Any]) -> list[Any]:
    if any(getattr(m, "message_type", None) == "stop_reason" for m in messages):
        return list(messages)
    return [*messages, make_stop_reason_message()]


def ready_letta_adapter(
    config: LettaAdapterConfig | None = None,
    *,
    room_id: str = "room-1",
    **features: Unpack[FeatureKwargs],
) -> tuple[LettaAdapter, AsyncMock]:
    """An adapter past startup: client set, MCP path registered, and a Letta
    agent already bound to ``room_id``. Returns it with its mock client."""
    adapter = LettaAdapter(config, **features)
    client = AsyncMock()
    adapter._client = client
    adapter._system_prompt = "Test"
    adapter._mcp.server_id = "mcp-server-1"
    adapter._rooms[room_id] = RoomContext(agent_id="agent-1")
    return adapter, client


def band_mcp_settings(adapter: LettaAdapter) -> BandMCPBackendSettings:
    """The settings the adapter's Band MCP backend serves its tools with."""
    return adapter._mcp._backend_settings()


def band_mcp_registrations(adapter: LettaAdapter) -> dict[str, Any]:
    """The adapter's real Band MCP tools by name: the path Letta's MCP client
    reaches."""
    return {
        registration.name: registration
        for registration in backend_tool_registrations(band_mcp_settings(adapter))
    }


def scripted_letta_turn(
    adapter: LettaAdapter,
    *,
    room_id: str,
    tool_calls: Sequence[tuple[str, dict[str, Any]]] = (),
    final_text: str = "",
) -> Callable[..., Awaitable[MagicMock]]:
    """A self-hosted Letta agent's turn, as a ``messages.create`` side effect.

    Each tool call goes to the adapter's real Band MCP server (the one Letta's
    MCP client reaches), then the turn's messages come back as Letta's response.
    """

    async def create(**_kwargs: Any) -> MagicMock:
        messages: list[Any] = []
        async with in_memory_backend_session(band_mcp_settings(adapter)) as band:
            for name, arguments in tool_calls:
                messages.append(make_tool_call_message(name, json.dumps(arguments)))
                result = await band.call_tool(
                    name, {**arguments, CHAT_ID_FIELD_NAME: room_id}
                )
                messages.append(
                    make_tool_return_message(
                        name,
                        result_text(result),
                        "error" if result.isError else "success",
                    )
                )
        if final_text:
            messages.append(make_assistant_message(final_text))
        return make_letta_response(*messages)

    return create


def make_mock_mcp_server(
    server_id: str = "mcp-server-1",
    *,
    name: str | None = None,
    url: str | None = None,
) -> MagicMock:
    """Create a mock MCP server registration, as Letta stores one."""
    server = MagicMock()
    server.id = server_id
    if name is not None:
        server.server_name = name
    if url is not None:
        server.config = {"server_url": url}
    return server


def letta_mcp_servers_api() -> Any:
    """Letta's MCP-server API, specced from the installed letta-client so a
    call that drifts from its real signature fails."""
    client = AsyncLetta(base_url="http://letta.invalid", api_key="test")
    return create_autospec(client.mcp_servers, instance=True)


def make_mock_mcp_tool(tool_id: str, tool_name: str) -> MagicMock:
    """Create a mock MCP tool response."""
    tool = MagicMock()
    tool.id = tool_id
    tool.name = tool_name
    return tool


def make_mock_agent(agent_id: str = "agent-123") -> MagicMock:
    """Create a mock agent response."""
    agent = MagicMock()
    agent.id = agent_id
    return agent


def make_mock_conversation(
    conversation_id: str = "conv-123", *, agent_id: str | None = None
) -> MagicMock:
    """Create a mock conversation response."""
    conv = MagicMock()
    conv.id = conversation_id
    if agent_id is not None:
        conv.agent_id = agent_id
    return conv


def make_mock_tool_page(*tools: MagicMock) -> MagicMock:
    """Create a mock paginated tool list response."""
    page = MagicMock()
    page.items = list(tools)
    return page


def default_enforcement(room_id: str | None = None) -> str:
    """The enforcement preamble with the default (band_*) tool names."""
    return render_tool_enforcement(
        "band_send_message", "band_send_event", room_id=room_id
    )


def mock_org_user_provisioned(
    httpx_mock: HTTPXMock,
    *,
    base_url: str,
    org_id: str,
    user_id: str,
    name: str,
) -> None:
    """Wire httpx_mock for a fresh org+user provisioned under ``name``.

    Matches a no-existing-org/user startup, including the post-create read-back
    that makes the created identities safe to use. Tests covering pagination or
    duplicate edge cases stay inline next to what they cover.
    """
    httpx_mock.add_response(method="GET", url=f"{base_url}/v1/admin/orgs/", json=[])
    httpx_mock.add_response(
        method="POST",
        url=f"{base_url}/v1/admin/orgs/",
        json={"id": org_id, "name": name},
    )
    httpx_mock.add_response(
        method="GET",
        url=f"{base_url}/v1/admin/orgs/",
        json=[{"id": org_id, "name": name}],
        is_optional=True,
    )
    httpx_mock.add_response(
        method="GET",
        url=f"{base_url}/v1/admin/orgs/?after={org_id}",
        json=[],
        is_optional=True,
    )
    httpx_mock.add_response(method="GET", url=f"{base_url}/v1/admin/users/", json=[])
    httpx_mock.add_response(
        method="POST",
        url=f"{base_url}/v1/admin/users/",
        json={"id": user_id, "name": name, "organization_id": org_id},
    )
    httpx_mock.add_response(
        method="GET",
        url=f"{base_url}/v1/admin/users/",
        json=[{"id": user_id, "name": name, "organization_id": org_id}],
        is_optional=True,
    )
    httpx_mock.add_response(
        method="GET",
        url=f"{base_url}/v1/admin/users/?after={user_id}",
        json=[],
        is_optional=True,
    )


class LettaStream:
    """One run's response, with the released client's explicit close contract.

    Like Letta 0.16.8 it names its run in a first ping, stays open while the
    run works (until ``release``), and answers a run cancelled meanwhile with
    a ``cancelled`` stop reason instead of the run's messages. ``fails_with``
    is raised last, as a transport that drops mid-stream does. ``retries`` is
    how often the client re-sent the request before this answer. ``named``
    holds back the first ping, as a slow server does.
    """

    def __init__(
        self,
        messages: list[Any],
        *,
        fails_with: Exception | None = None,
        retries: int = 0,
        named: asyncio.Event | None = None,
    ) -> None:
        self.messages = messages
        self.fails_with = fails_with
        self.named = named
        self.closed = False
        self.run_id = "run-0"
        self.release: asyncio.Event | None = None
        self.cancelled = False
        self.response = httpx.Response(
            200,
            request=httpx.Request(
                "POST",
                SELF_HOSTED,
                headers={RETRY_COUNT_HEADER: str(retries)},
            ),
        )

    async def __aiter__(self) -> Any:
        if self.named is not None:
            await self.named.wait()
        yield make_letta_message("ping", run_id=self.run_id)
        if self.release is not None:
            await self.release.wait()
        ending = [make_stop_reason_message(CANCELLED_STOP_REASON)]
        for message in ending if self.cancelled else self.messages:
            yield message
        if self.fails_with is not None:
            raise self.fails_with

    async def close(self) -> None:
        self.closed = True


def make_mock_async_stream(*messages: Any) -> LettaStream:
    return make_letta_response(*messages)


class RecordingLettaClient:
    """A Letta server that records each turn sent and each run cancelled.

    ``hold()`` keeps every run at work until ``release`` is set, as one inside
    a tool call is. ``hold_cancel()`` does the same for each cancel's answer,
    which is journaled only once it finishes. ``reject_cancels`` answers each
    cancel with the server error Letta returns without Redis, leaving the run
    uncancelled. ``script_turns`` answers the next creates with the given
    streams, in order, instead of an ordinary completed turn. ``version`` is
    what the health endpoint reports. A journaled agent delete is answered once
    ``delete_release`` is set, and a health check once ``health_release`` is,
    with ``health_error`` when there is one.
    """

    def __init__(self) -> None:
        self.version = VERIFIED_SERVER_VERSION
        self.journal: list[str] = []
        self.runs: dict[str, LettaStream] = {}
        self.scripted: list[LettaStream] = []
        self.release = asyncio.Event()
        self.release.set()
        self.reject_cancels = False
        self.cancel_started = asyncio.Event()
        self._cancel_release: asyncio.Event | None = None
        self.delete_release = asyncio.Event()
        self.delete_release.set()
        self.health_release = asyncio.Event()
        self.health_release.set()
        self.health_error: Exception | None = None
        self.agents = SimpleNamespace(
            messages=SimpleNamespace(
                create=self._create_agent_turn, cancel=self._cancel_runs
            ),
            delete=self._delete_agent,
        )
        self.conversations = SimpleNamespace(
            messages=SimpleNamespace(create=self._create_conversation_turn),
        )

    def hold(self) -> None:
        self.release = asyncio.Event()

    def script_turns(self, *streams: LettaStream) -> None:
        self.scripted.extend(streams)

    def hold_cancel(self) -> asyncio.Event:
        """Each cancel waits for the returned event after it has started."""
        self._cancel_release = asyncio.Event()
        return self._cancel_release

    @property
    def sent(self) -> list[str]:
        return [entry for entry in self.journal if entry.startswith("send ")]

    @property
    def cancels(self) -> list[str]:
        return [entry for entry in self.journal if entry.startswith("cancel ")]

    async def health(self) -> HealthResponse:
        await self.health_release.wait()
        if self.health_error is not None:
            raise self.health_error
        return HealthResponse(status="ok", version=self.version)

    async def _create_agent_turn(
        self,
        *,
        agent_id: str,
        messages: list[dict[str, str]],
        streaming: bool,
        stream_tokens: bool,
        include_compaction_messages: bool,
    ) -> LettaStream:
        assert (streaming, stream_tokens, include_compaction_messages) == (
            True,
            False,
            True,
        )
        return self._start_run(f"send agent {agent_id}")

    async def _create_conversation_turn(
        self,
        *,
        conversation_id: str,
        messages: list[dict[str, str]],
        streaming: bool,
        stream_tokens: bool,
        include_compaction_messages: bool,
    ) -> LettaStream:
        assert (streaming, stream_tokens, include_compaction_messages) == (
            True,
            False,
            True,
        )
        return self._start_run(f"send conversation {conversation_id}")

    def _start_run(self, entry: str) -> LettaStream:
        self.journal.append(entry)
        stream = (
            self.scripted.pop(0)
            if self.scripted
            else make_mock_async_stream(make_assistant_message())
        )
        stream.run_id = f"run-{len(self.runs) + 1}"
        stream.release = self.release
        self.runs[stream.run_id] = stream
        return stream

    async def _cancel_runs(self, agent_id: str, *, run_ids: list[str]) -> None:
        self.cancel_started.set()
        if self._cancel_release is not None:
            await self._cancel_release.wait()
        self.journal.extend(f"cancel {agent_id} {run_id}" for run_id in run_ids)
        if self.reject_cancels:
            raise RuntimeError("Run cancellation requires Redis on the Letta server")
        for run_id in run_ids:
            self.runs[run_id].cancelled = True

    async def _delete_agent(self, agent_id: str) -> None:
        self.journal.append(f"delete agent {agent_id}")
        await self.delete_release.wait()
