"""A stopped room stays closed when nothing proves that its run ended."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from band.integrations.letta.config import LettaMCPConfig
from tests.adapters.letta.lettakit import (
    LettaStream,
    RecordingLettaClient,
    make_assistant_message,
    make_letta_response,
)
from tests.adapters.letta.unconfirmed.kit import (
    MODES,
    StreamingMode,
    adapter_over_recording_server,
    cancelled,
    new_tools,
    refused_as_unavailable,
    running_turn,
    stop,
)
from tests.framework_conformance.stopprobes import wait_until

EXTERNAL_MCP = LettaMCPConfig(mode="external", server_url="http://band-mcp.invalid/sse")


def answered_by(stream: Callable[[], LettaStream]) -> Callable[..., None]:
    def script(client: RecordingLettaClient) -> None:
        client.script_turns(stream())

    return script


def ordinary(client: RecordingLettaClient) -> None:
    """A run that ends as a proven one would."""


def other_version(client: RecordingLettaClient) -> None:
    client.version = "0.16.7"


def unreadable_version(client: RecordingLettaClient) -> None:
    client.health_error = ConnectionError("no answer")


UNPROVEN = [
    pytest.param(
        answered_by(
            lambda: LettaStream([], fails_with=ConnectionResetError("dropped"))
        ),
        {},
        "cut off (ConnectionResetError)",
        id="connection-dropped-after-the-cancelled-frame",
    ),
    pytest.param(
        answered_by(lambda: LettaStream([], retries=1)),
        {},
        "re-sent",
        id="request-was-re-sent",
    ),
    pytest.param(
        other_version, {}, "not a verified one", id="unverified-server-version"
    ),
    pytest.param(
        unreadable_version, {}, "not a verified one", id="unreadable-server-version"
    ),
    pytest.param(
        ordinary,
        {"base_url": "https://api.letta.com"},
        "not a verified one",
        id="letta-cloud",
    ),
    pytest.param(
        ordinary, {"mcp": EXTERNAL_MCP}, "external MCP server", id="external-band-mcp"
    ),
]


class TestUnprovenEnd:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize(("script", "settings", "reason"), UNPROVEN)
    async def test_the_room_fails_new_input_and_logs_why(
        self,
        mode: StreamingMode,
        script: Callable[[RecordingLettaClient], None],
        settings: dict[str, Any],
        reason: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        adapter, client = adapter_over_recording_server(mode, **settings)
        script(client)
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            client.release.set()
            await adapter.backend_turns.drain()
        refused = await refused_as_unavailable(adapter)

        assert refused.messages_sent == []
        assert client.journal == [mode.sent, cancelled(1)]
        assert reason in caplog.text

    @pytest.mark.looptime
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize(
        "settings",
        [
            pytest.param({}, id="self-hosted"),
            pytest.param({"mcp": EXTERNAL_MCP}, id="external-band-mcp"),
        ],
    )
    async def test_a_run_named_only_after_the_stop_ran_out_of_time_is_cancelled(
        self, mode: StreamingMode, settings: dict[str, Any]
    ) -> None:
        adapter, client = adapter_over_recording_server(mode, **settings)
        named = asyncio.Event()
        client.script_turns(LettaStream([], named=named))
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            await adapter.backend_turns.drain()
            assert client.cancels == []

            named.set()
            await wait_until(lambda: bool(client.cancels))
            client.release.set()

        assert client.cancels == [cancelled(1)]

    @pytest.mark.looptime
    async def test_input_is_refused_while_the_run_is_still_unnamed(
        self,
    ) -> None:
        adapter, client = adapter_over_recording_server(
            StreamingMode.PER_ROOM, mcp=EXTERNAL_MCP
        )
        named = asyncio.Event()
        client.script_turns(LettaStream([], named=named))
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            await adapter.backend_turns.drain()

            await refused_as_unavailable(adapter)

            named.set()
            client.release.set()

    async def test_a_run_that_ends_without_a_stop_reason_is_unproven(self) -> None:
        adapter, client = adapter_over_recording_server(StreamingMode.PER_ROOM)
        client.reject_cancels = True
        client.script_turns(LettaStream([make_assistant_message("partial")]))
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            client.release.set()
            await adapter.backend_turns.drain()

        await refused_as_unavailable(adapter)

    async def test_a_re_sent_request_is_unproven_even_when_its_run_completes(
        self,
    ) -> None:
        adapter, client = adapter_over_recording_server(StreamingMode.PER_ROOM)
        client.reject_cancels = True
        completed = make_letta_response(make_assistant_message("done"))
        client.script_turns(LettaStream(completed.messages, retries=1))
        async with running_turn(adapter, client, new_tools()) as turn:
            await stop(adapter, turn)
            client.release.set()
            await adapter.backend_turns.drain()

        await refused_as_unavailable(adapter)
