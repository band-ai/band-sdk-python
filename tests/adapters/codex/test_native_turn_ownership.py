"""Codex adapter: native turn ownership."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from band.adapters.codex import CodexAdapterConfig, CodexCommand
from band.adapters.codex.turnstate import TRANSPORT_LOST_ERROR, CodexContinuityError
from band.core.protocols import TurnResultAlreadyReported
from band.integrations.codex import (
    DYNAMIC_TOOL_CALL_METHOD,
    TRANSPORT_CLOSED,
    CodexJsonRpcError,
    RpcEvent,
)
from band.integrations.codex.types import (
    CodexItemType,
    CodexRequestMethod,
)
from band.runtime.tools import BandTool
from band.testing import (
    events_of_type,
    reported_failures,
)
from tests.adapters.codex.codexturns import (
    FIRST_THREAD_ID,
    FakeCodexClient,
    event_notification,
    event_request,
    final_text,
    make_codex_adapter,
    tool_call_request,
    turn_completed,
)
from tests.adapters.codex.kit import (
    ACCEPTED,
    DECLINED,
    HANG_GUARD_S,
    PATIENT_APPROVAL_S,
    PROCESS_EXITED,
    REFUSED_AUTONOMOUS_TURN,
    ROOM_ID,
    CodexRoom,
    CompletesWhileRefusingClient,
    CountingCloseClient,
    ExitsWhileAskedClient,
    SlowTurnStartClient,
    StopsReadingAfterTurnClient,
    ToolSchemaFakeTools,
    answer_to,
    asked_by_autonomous_turn,
    asked_by_sub_agent,
    delegated_to,
    parked_on_approval,
    refusals_of_autonomous_turn,
    residency_of,
    send_bootstrap,
    started_sub_agent,
    thread_of,
)
from tests.adapters.roompeer import NO_ROLLOUT


class TestNativeTurnOwnership:
    """Native callbacks reach only the Band turn that started their native
    turn, on the process that sent them, and a room keeps its lease through
    detached decisions."""

    @pytest.mark.asyncio
    async def test_a_parked_decision_keeps_its_turn_leased_until_it_finishes(
        self, codex_room: Callable[..., Awaitable[CodexRoom]]
    ) -> None:
        room = await codex_room(
            *parked_on_approval(turn_completed()),
            approval_wait_timeout_s=PATIENT_APPROVAL_S,
        )
        await room.send("run tests")
        residency = residency_of(room.adapter, ROOM_ID)
        assert residency is not None
        assert (residency.snapshot.leases, residency.snapshot.accepted) == (1, 1)

        await room.send(f"/{CodexCommand.APPROVE} {room.approval_token}")
        await room.settled()
        assert (residency.snapshot.leases, residency.snapshot.accepted) == (0, 0)

    @pytest.mark.asyncio
    async def test_native_work_no_band_turn_started_never_gets_band_tools(
        self, codex_room: Callable[..., Awaitable[CodexRoom]]
    ) -> None:
        room = await codex_room(
            tool_call_request(1, BandTool.NO_REPLY), turn_completed()
        )
        await room.send("hello")
        room.client.emit(*asked_by_autonomous_turn())

        assert await refusals_of_autonomous_turn(room.client) == REFUSED_AUTONOMOUS_TURN
        assert [call["tool_name"] for call in room.deliveries[0].tool_calls] == [
            BandTool.NO_REPLY
        ]

    @pytest.mark.asyncio
    async def test_a_running_turn_refuses_requests_from_another_native_turn(
        self, codex_room: Callable[..., Awaitable[CodexRoom]]
    ) -> None:
        room = await codex_room(
            *parked_on_approval(turn_completed()),
            approval_wait_timeout_s=PATIENT_APPROVAL_S,
        )
        await room.send("run tests")
        room.client.emit(*asked_by_autonomous_turn())

        assert await refusals_of_autonomous_turn(room.client) == REFUSED_AUTONOMOUS_TURN
        assert room.deliveries[0].tool_calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "delegation",
        [
            (delegated_to("thr-child"), asked_by_sub_agent(77, "thr-child")),
            (asked_by_sub_agent(77, "thr-child"), delegated_to("thr-child")),
            (started_sub_agent("thr-child"), asked_by_sub_agent(77, "thr-child")),
            (asked_by_sub_agent(77, "thr-child"), started_sub_agent("thr-child")),
        ],
        ids=["named-first", "asked-first", "v2-named-first", "v2-asked-first"],
    )
    async def test_a_sub_agent_the_turn_delegated_to_asks_its_room(
        self,
        codex_room: Callable[..., Awaitable[CodexRoom]],
        delegation: tuple[RpcEvent, RpcEvent],
    ) -> None:
        room = await codex_room(
            *delegation,
            tool_call_request(1, BandTool.NO_REPLY),
            turn_completed(),
            approval_wait_timeout_s=PATIENT_APPROVAL_S,
        )
        await room.send("delegate the cleanup")

        await room.send(f"/{CodexCommand.APPROVE} {room.approval_token}")
        await room.settled()

        assert await answer_to(room.client, 77) == ACCEPTED

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "named",
        [(), (delegated_to("thr-child"),)],
        ids=["nothing-named", "another-named"],
    )
    async def test_a_sub_agent_the_turn_never_named_is_refused_when_it_ends(
        self,
        codex_room: Callable[..., Awaitable[CodexRoom]],
        named: tuple[RpcEvent, ...],
    ) -> None:
        room = await codex_room(
            asked_by_sub_agent(77, "thr-elsewhere"),
            *named,
            tool_call_request(1, BandTool.NO_REPLY),
            turn_completed(),
        )

        await room.send("work")

        assert await answer_to(room.client, 77) == DECLINED
        assert room.chat == []

    @pytest.mark.asyncio
    async def test_a_late_item_is_not_charged_to_the_next_turn(
        self, codex_room: Callable[..., Awaitable[CodexRoom]]
    ) -> None:
        room = await codex_room(
            tool_call_request(1, BandTool.NO_REPLY),
            turn_completed("turn-1"),
            tool_call_request(2, BandTool.NO_REPLY),
            turn_completed("turn-2"),
        )
        await room.send("first")
        room.client.emit(
            event_notification(
                "item/completed",
                {
                    "threadId": FIRST_THREAD_ID,
                    "turnId": "turn-1",
                    "item": {
                        "type": CodexItemType.COMMAND_EXECUTION,
                        "id": "late",
                        "command": "make",
                        "aggregatedOutput": "late output",
                    },
                },
            )
        )

        await room.send("second")

        assert "late output" not in json.dumps(room.deliveries[-1].events_sent)

    @pytest.mark.asyncio
    async def test_events_ahead_of_the_turn_start_answer_reach_their_turn(
        self,
    ) -> None:
        client = SlowTurnStartClient(
            events=[
                final_text("on time"),
                event_request(
                    7,
                    DYNAMIC_TOOL_CALL_METHOD,
                    {"turnId": "someone-else", "tool": BandTool.SEND_MESSAGE},
                ),
                turn_completed(),
            ]
        )
        adapter = make_codex_adapter(client)
        tools = ToolSchemaFakeTools()
        await adapter.on_started("Codex Agent", "A coding agent")

        await send_bootstrap(adapter, tools=tools)

        assert [e["content"] for e in events_of_type(tools, "thought")] == ["on time"]
        assert (await answer_to(client, 7))["success"] is False
        assert tools.tool_calls == []

    @pytest.mark.asyncio
    async def test_early_events_stay_ahead_of_events_sent_while_refusing_others(
        self,
    ) -> None:
        client = CompletesWhileRefusingClient(
            events=[
                event_request(
                    7,
                    DYNAMIC_TOOL_CALL_METHOD,
                    {"turnId": "someone-else", "tool": BandTool.SEND_MESSAGE},
                ),
                final_text("on time"),
            ]
        )
        adapter = make_codex_adapter(client)
        tools = ToolSchemaFakeTools()
        await adapter.on_started("Codex Agent", "A coding agent")

        await send_bootstrap(adapter, tools=tools)

        assert [e["content"] for e in events_of_type(tools, "thought")] == ["on time"]

    @pytest.mark.asyncio
    async def test_a_process_that_stops_reading_cannot_hold_a_finished_turn(
        self,
    ) -> None:
        client = StopsReadingAfterTurnClient(
            events=[turn_completed(), turn_completed("turn-2")]
        )
        adapter = make_codex_adapter(
            client, config=CodexAdapterConfig(turn_settle_timeout_s=0.01)
        )
        await adapter.on_started("Codex Agent", "A coding agent")

        await asyncio.wait_for(send_bootstrap(adapter), timeout=HANG_GUARD_S)
        await asyncio.wait_for(send_bootstrap(adapter), timeout=HANG_GUARD_S)

        assert len(client.params_of(CodexRequestMethod.TURN_START)) == 2

    @pytest.mark.asyncio
    async def test_a_request_from_a_process_that_exited_is_never_put_to_the_room(
        self, codex_room: Callable[..., Awaitable[CodexRoom]]
    ) -> None:
        room = await codex_room(*parked_on_approval(PROCESS_EXITED))

        with pytest.raises(TurnResultAlreadyReported):
            await asyncio.wait_for(room.send("run tests"), timeout=HANG_GUARD_S)

        assert room.chat == []
        assert [f["message"] for f in reported_failures(room.deliveries[0])] == [
            TRANSPORT_LOST_ERROR
        ]

    @pytest.mark.asyncio
    async def test_requests_a_lost_process_left_waiting_are_not_answered_into_it(
        self, codex_room: Callable[..., Awaitable[CodexRoom]]
    ) -> None:
        room = await codex_room(asked_by_sub_agent(77, "thr-elsewhere"), PROCESS_EXITED)

        with pytest.raises(TurnResultAlreadyReported):
            await room.send("work")

        assert room.client.responses == []

    @pytest.mark.asyncio
    async def test_a_decision_the_exited_process_cannot_read_still_reports_the_loss(
        self, codex_room: Callable[..., Awaitable[CodexRoom]]
    ) -> None:
        exits = ExitsWhileAskedClient(events=list(parked_on_approval()))
        room = await codex_room(
            client=exits, approval_wait_timeout_s=PATIENT_APPROVAL_S
        )
        await room.send("run tests")

        exits.emit(PROCESS_EXITED)
        with pytest.raises(TurnResultAlreadyReported):
            await asyncio.wait_for(room.settled(), timeout=HANG_GUARD_S)

        assert [f["message"] for f in reported_failures(room.deliveries[0])] == [
            TRANSPORT_LOST_ERROR
        ]

    @pytest.mark.asyncio
    async def test_an_answer_a_live_process_cannot_read_fails_the_turn(
        self, codex_room: Callable[..., Awaitable[CodexRoom]]
    ) -> None:
        unreadable = ExitsWhileAskedClient(
            events=[tool_call_request(1, BandTool.NO_REPLY), turn_completed()]
        )
        room = await codex_room(client=unreadable)

        with pytest.raises(TurnResultAlreadyReported):
            await room.send("hello")

        assert len(reported_failures(room.deliveries[0])) == 1

    @pytest.mark.asyncio
    async def test_a_stale_process_loss_cannot_retire_its_replacement(self) -> None:
        client = CountingCloseClient(
            events=[
                PROCESS_EXITED,
                turn_completed("turn-2"),
                turn_completed("turn-3"),
            ]
        )
        adapter = make_codex_adapter(client)
        await adapter.on_started("Codex Agent", "A coding agent")
        with pytest.raises(TurnResultAlreadyReported):
            await send_bootstrap(adapter)
        room = adapter._room_clients[ROOM_ID]
        lost = room.generation
        await send_bootstrap(adapter)

        # Releasing a process stops its reader first, so no real event can
        # arrive this late; the loss is delivered as that reader would.
        adapter._lose_process(
            room, lost, event_notification(TRANSPORT_CLOSED, {"reason": "late"})
        )
        tools = ToolSchemaFakeTools()
        await send_bootstrap(adapter, tools=tools)

        assert reported_failures(tools) == []
        # Only the lost process was replaced; its replacement kept serving.
        assert (client.starts, client.closes) == (2, 1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("restore", "error", "refusal"),
        [
            (
                {"resumed_settings": {"modelProvider": "other"}},
                CodexContinuityError,
                "model_provider",
            ),
            (
                {"resumed_thread_id": "thr-elsewhere"},
                CodexContinuityError,
                "thr-elsewhere",
            ),
            (
                {
                    "resume_error": CodexJsonRpcError(
                        code=-32600, message=f"{NO_ROLLOUT} {FIRST_THREAD_ID}"
                    )
                },
                CodexJsonRpcError,
                NO_ROLLOUT,
            ),
        ],
        ids=["changed-settings", "other-thread", "no-rollout"],
    )
    async def test_a_refused_restore_keeps_the_thread_and_starts_no_other(
        self, restore: dict[str, Any], error: type[Exception], refusal: str
    ) -> None:
        client = FakeCodexClient(
            events=[
                tool_call_request(1, BandTool.NO_REPLY),
                turn_completed("turn-1"),
                PROCESS_EXITED,
            ],
            started_settings={"modelProvider": "openai"},
            **restore,
        )
        adapter = make_codex_adapter(client)
        await adapter.on_started("Codex Agent", "A coding agent")
        await send_bootstrap(adapter)
        with pytest.raises(TurnResultAlreadyReported):
            await send_bootstrap(adapter)
        tools = ToolSchemaFakeTools()

        with pytest.raises(error, match=refusal):
            await send_bootstrap(adapter, tools=tools)

        assert thread_of(adapter, ROOM_ID) == FIRST_THREAD_ID
        assert client.request_methods.count(CodexRequestMethod.THREAD_START) == 1
        assert refusal in reported_failures(tools)[0]["message"]
