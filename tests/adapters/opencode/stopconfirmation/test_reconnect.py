"""Reconnect recovers only a completed reply to the outstanding prompt."""

from __future__ import annotations

import httpx
import pytest

from band.runtime.tools.types import TurnEffect
from band.testing import reported_failures
from tests.adapters.hold import Hold
from tests.adapters.opencode.helpers import ObservedOpencodeAdapter
from tests.adapters.opencode.resume.kit import answer, room_tools
from tests.adapters.opencode.stopconfirmation.peer import OpencodePeer, turn
from tests.toolkit.tasks import background

pytestmark = pytest.mark.looptime


class TestReconnect:
    async def test_idle_lost_during_disconnect_recovers_the_current_reply_once(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.older = [peer.reply("old", "stale"), peer.prompt()]
                peer.history = [peer.reply(peer.prompt_ids[0], "recovered")]
            await peer.events.disconnect().wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == ["recovered"]
        assert peer.aborted.is_set() is False

    @pytest.mark.parametrize(
        "status",
        [
            httpx.Response(200, json={"session-1": {"type": "busy"}}),
            httpx.Response(503),
        ],
    )
    async def test_busy_or_unavailable_status_leaves_live_events_in_charge(
        self,
        adapter: ObservedOpencodeAdapter,
        peer: OpencodePeer,
        status: httpx.Response,
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.status = status
                peer.history = [
                    peer.prompt(),
                    peer.reply(peer.prompt_ids[0], "premature"),
                ]
            await peer.events.disconnect().wait()
            for event in answer(peer.sessions[0], "live"):
                await peer.events.enqueue(event).wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == ["heron"]

    async def test_slow_history_does_not_block_live_completion(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.history_gate = Hold()
                peer.history = [peer.prompt(), peer.reply(peer.prompt_ids[0], "late")]
            await peer.events.disconnect().wait()
            async with peer.history_gate:
                for event in answer(peer.sessions[0], "live"):
                    await peer.events.enqueue(event).wait()
                await first
        assert [message["content"] for message in tools.messages_sent] == ["heron"]

    @pytest.mark.parametrize("finish", ["tool-calls", "unknown", ""])
    async def test_intermediate_assistant_step_does_not_end_the_prompt(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer, finish: str
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.history = [
                    peer.prompt(),
                    peer.reply(peer.prompt_ids[0], "partial", finish),
                ]
            await peer.events.disconnect().wait()
            for event in answer(peer.sessions[0], "live"):
                await peer.events.enqueue(event).wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == ["heron"]

    async def test_previous_prompt_cannot_complete_a_new_turn(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.history = [peer.prompt(), peer.reply("other", "stale")]
            await peer.events.disconnect().wait()
            for event in answer(peer.sessions[0], "live"):
                await peer.events.enqueue(event).wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == ["heron"]

    async def test_recovery_preserves_the_existing_band_reply(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                await tools.send_message("already sent", mentions=["@alice"])
                tools.turn.record(TurnEffect.REPLY)
                peer.history = [
                    peer.prompt(),
                    peer.reply(peer.prompt_ids[0], "duplicate"),
                ]
            await peer.events.disconnect().wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == [
            "already sent"
        ]
        assert reported_failures(tools) == []
        assert not peer.aborted.is_set()

    async def test_stored_provider_error_survives_the_gap(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                reply = peer.reply(peer.prompt_ids[0], "", "")
                reply["info"]["error"] = {
                    "name": "APIError",
                    "data": {"message": "provider unavailable"},
                }
                peer.history = [peer.prompt(), reply]
            await peer.events.disconnect().wait()
            await first
        assert [failure["message"] for failure in reported_failures(tools)] == [
            "APIError: provider unavailable"
        ]

    async def test_heartbeat_retries_a_failed_snapshot_without_resubmitting(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.status = httpx.Response(503)
                peer.history = [
                    peer.prompt(),
                    peer.reply(peer.prompt_ids[0], "recovered"),
                ]
            await peer.events.disconnect().wait()
            await peer.status_read.wait()
            peer.status = httpx.Response(200, json={})
            await peer.events.enqueue(
                {"type": "server.heartbeat", "properties": {}}
            ).wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == ["recovered"]
        assert peer.prompts == ["session-1"]
