"""Reconnect recovers only a completed reply to the outstanding prompt."""

from __future__ import annotations

import httpx
import pytest

from band.runtime.tools.types import TurnEffect
from band.testing import reported_failures
from tests.adapters.hold import Hold
from tests.adapters.opencode.helpers import (
    ObservedOpencodeAdapter,
    event_session_error,
    event_tool_part,
)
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
                partial = peer.reply(peer.prompt_ids[0], "partial", finish)
                partial["info"]["time"] = {"created": 1}
                peer.history = [peer.prompt(), partial]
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
                reply = peer.reply(peer.prompt_ids[0], "", "content-filter")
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

    @pytest.mark.parametrize(
        "failure", [httpx.Response(503), RuntimeError("transport failure")]
    )
    async def test_heartbeat_retries_a_failed_snapshot_without_resubmitting(
        self,
        adapter: ObservedOpencodeAdapter,
        peer: OpencodePeer,
        failure: httpx.Response | Exception,
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.status = failure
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

    async def test_prompt_can_start_while_history_is_in_flight(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.history_gate = Hold()
                await peer.events.disconnect().wait()
                await peer.history_gate.arrived()
            async with peer.history_gate:
                peer.status = httpx.Response(
                    200, json={peer.sessions[0]: {"type": "busy"}}
                )
                peer.history = [
                    peer.prompt(),
                    peer.reply(peer.prompt_ids[0], "partial"),
                ]
            await peer.status_read.wait()
            peer.status = httpx.Response(200, json={})
            await peer.events.enqueue(
                {"type": "server.heartbeat", "properties": {}}
            ).wait()
            for event in answer(peer.sessions[0], "live"):
                await peer.events.enqueue(event).wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == ["heron"]

    @pytest.mark.parametrize("user_ids", [[], ["newer"]])
    async def test_matching_parent_without_the_latest_user_anchor_is_ignored(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer, user_ids: list[str]
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.history = [peer.reply(peer.prompt_ids[0], "unanchored")]
                for user_id in user_ids:
                    newer = peer.prompt()
                    newer["info"]["id"] = user_id
                    peer.history.append(newer)
            await peer.events.disconnect().wait()
            for event in answer(peer.sessions[0], "live"):
                await peer.events.enqueue(event).wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == ["heron"]

    async def test_rejected_tool_can_be_the_final_step_of_an_idle_session(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                reply = peer.reply(
                    peer.prompt_ids[0], "permission declined", "tool-calls"
                )
                tool = event_tool_part(
                    peer.sessions[0],
                    reply["info"]["id"],
                    tool="bash",
                    call_id="call-1",
                    status="error",
                    input_data={},
                    error="Permission rejected",
                )
                reply["parts"].append(tool["properties"]["part"])
                peer.history = [peer.prompt(), reply]
            await peer.events.disconnect().wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == [
            "permission declined"
        ]

    async def test_automatic_compaction_preserves_the_prompt_anchor(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                compact = peer.prompt()
                compact["info"]["id"] = "compact"
                compact["parts"] = [{"type": "compaction", "auto": True}]
                continuation = peer.prompt()
                continuation["info"]["id"] = "continue"
                continuation["parts"] = [
                    {
                        "type": "text",
                        "synthetic": True,
                        "metadata": {"compaction_continue": True},
                    }
                ]
                peer.history = [
                    peer.prompt(),
                    compact,
                    continuation,
                    peer.reply("continue", "resumed"),
                ]
            await peer.events.disconnect().wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == ["resumed"]

    async def test_a_prompt_repeated_after_an_overflow_is_recovered(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        """OpenCode compacts an overflowed session, then repeats the prompt's
        message under a new id with nothing to mark it."""
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                compact, repeated = peer.prompt(), peer.prompt()
                compact["info"]["id"] = "compact"
                compact["parts"] = [
                    {"type": "compaction", "auto": True, "overflow": True}
                ]
                repeated["info"]["id"] = "repeated"
                peer.history = [
                    peer.prompt(),
                    compact,
                    repeated,
                    peer.reply("repeated", "answered"),
                ]
            await peer.events.disconnect().wait()
            await first
        assert tools.chat == ["answered"]

    async def test_new_user_blocks_recovery_of_their_reply(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                newer = peer.prompt()
                newer["info"]["id"] = "newer"
                peer.history = [peer.prompt(), newer, peer.reply("newer", "not ours")]
            await peer.events.disconnect().wait()
            for event in answer(peer.sessions[0], "live"):
                await peer.events.enqueue(event).wait()
            await first
        assert [message["content"] for message in tools.messages_sent] == ["heron"]

    async def test_content_filter_step_waits_for_the_provider_error(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.history = [
                    peer.prompt(),
                    peer.reply(peer.prompt_ids[0], "cut off", "content-filter"),
                ]
            await peer.events.disconnect().wait()
            await peer.events.enqueue(
                event_session_error(peer.sessions[0], "filtered")
            ).wait()
            await first
        assert tools.messages_sent == []
        assert [failure["message"] for failure in reported_failures(tools)] == [
            "APIError: filtered"
        ]

    async def test_turn_finishing_during_status_read_uses_the_final_reply(
        self, adapter: ObservedOpencodeAdapter, peer: OpencodePeer
    ) -> None:
        tools = room_tools()
        async with background(adapter.on_event(turn(tools=tools))) as first:
            async with peer.first_prompt:
                peer.status_gate = Hold()
                step = peer.reply(peer.prompt_ids[0], "", "tool-calls")
                step["info"]["id"] = "tool-step"
                step["parts"] = [
                    event_tool_part(
                        peer.sessions[0],
                        "tool-step",
                        tool="read",
                        call_id="read-1",
                        status="completed",
                        input_data={},
                    )["properties"]["part"]
                ]
                peer.history = [peer.prompt(), step]
            await peer.events.disconnect().wait()
            async with peer.status_gate:
                peer.history.append(peer.reply(peer.prompt_ids[0], "final"))
            await first
        assert [message["content"] for message in tools.messages_sent] == ["final"]
