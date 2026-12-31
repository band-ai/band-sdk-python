"""Compaction is visible before either Letta endpoint finishes its SSE response."""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Any

import pytest

from band.adapters.letta import LettaAdapter, LettaRun
from band.core.types import TurnUsage
from band.integrations.letta.runresponse import RunResponse
from band.testing import FakeAgentTools
from band.testing.activity import SHOWN_MEMORY, SHOWN_REASONING, ActivityRecorder
from tests.adapters.letta.compaction.peer import RESULT, CompactionStream


class TestStreamCompaction:
    @pytest.mark.parametrize(
        ("conversation", "expected_usage"),
        [
            (None, TurnUsage(input_tokens=11, output_tokens=7)),
            ("conversation", TurnUsage()),
        ],
        ids=["per-room", "shared"],
    )
    async def test_memory_precedes_completion_and_durable_output_keeps_its_value(
        self,
        streamed_client: tuple[Any, CompactionStream],
        conversation: str | None,
        expected_usage: TurnUsage,
    ) -> None:
        client, peer = streamed_client
        adapter = LettaAdapter(emit=())
        tools = FakeAgentTools()
        recorder = ActivityRecorder()
        recorder.observing(tools)
        messages = [{"role": "user", "content": "perform work"}]
        run = LettaRun(
            client,
            "agent",
            conversation,
            "room",
            tools,
            RunResponse(
                partial(adapter._open_stream, client, "agent", conversation, messages)
            ),
        )
        run.response.start()
        try:
            async with asyncio.TaskGroup() as group:
                running = group.create_task(adapter._call_provider(run))
                await peer.paused.wait()
                assert recorder.events == [SHOWN_MEMORY]
                assert not running.done()
                peer.release.set()
                response, usage = await running
        finally:
            peer.release.set()
        await peer.closed.wait()
        assert recorder.events == [SHOWN_MEMORY, SHOWN_REASONING]
        assert usage == expected_usage
        assert [message.message_type for message in response] == [
            "assistant_message",
            "stop_reason",
        ]
        assert response[0].content == RESULT
        assert peer.requests == [
            {
                "messages": messages,
                "streaming": True,
                "stream_tokens": False,
                "include_compaction_messages": True,
            }
        ]
