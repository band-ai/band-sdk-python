"""An OpenCode peer whose stopped prompt starts one step at a time.

It follows 1.18.4: a prompt is accepted, its user message is stored, and only
then does a run exist. An abort without a run publishes an idle and stops nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from enum import IntEnum
from typing import Any

from band.adapters.opencode import OpencodeAdapter
from band.client.streaming import ControlMode
from band.core.exceptions import InputNotAccepted
from band.integrations.opencode.events import OpencodeSessionStatus
from band.runtime.tools import BandTool
from band.testing import FakeAgentTools
from tests.adapters.hold import Hold
from tests.adapters.opencode.activity.kit import SESSION, publish_events
from tests.adapters.opencode.helpers import (
    BandMCPCalls,
    FakeOpencodeClient,
    deliver_followup,
    event_named_error,
    event_session_busy,
    event_session_idle,
    event_session_status,
    event_user_message_updated,
    run_single_turn,
)
from tests.adapters.waiting import UNTIL_TIMEOUT_S
from tests.toolkit.tasks import background

IDLE = event_session_idle(SESSION)
# OpenCode announces every idle twice, first as a status.
IDLE_STATUS = event_session_status(SESSION, OpencodeSessionStatus.IDLE)
STOPPED_RESULT = "from the stopped prompt"
FOLLOWUP_ANSWER = "answer to the follow-up"


class Start(IntEnum):
    """How far OpenCode has got with a prompt."""

    SENT = 0
    ACCEPTED = 1
    STORED = 2
    RUNNING = 3


class StartingClient(FakeOpencodeClient):
    """Answers a first prompt at once, holds the second at each ``Start``, and
    lets that one, if it still runs, call Band while the third is answered."""

    def __init__(self, band: BandMCPCalls) -> None:
        followup = band.band_tool_attempt(
            BandTool.SEND_MESSAGE,
            {"content": FOLLOWUP_ANSWER, "mentions": ["@alice"]},
        )
        super().__init__(
            prompt_event_sequences=[[IDLE], [self.act_if_running, followup, IDLE]]
        )
        self.band = band
        self.submission = Hold()
        # Closed while OpenCode cannot be reached with an abort.
        self.abort_delivery = Hold()
        self.abort_delivery.released.set()
        self.abort_errors: list[Exception] = []
        self.submission_error: Exception | None = None
        self.reached = Start.SENT
        self.running = False
        # Whether what an abort publishes reaches the adapter.
        self.reports_aborts = True

    @property
    def held_prompt_id(self) -> str:
        return self.prompt_calls[1]["message_id"]

    async def prompt_async(self, session_id: str, **prompt: Any) -> None:
        if len(self.prompt_calls) != 1:
            await super().prompt_async(session_id, **prompt)
            return
        self.prompt_calls.append({"session_id": session_id, **prompt})
        await self.submission.wait()
        if self.submission_error is not None:
            raise self.submission_error

    async def abort_session(self, session_id: str) -> None:
        await self.abort_delivery.wait()
        if self.abort_errors:
            raise self.abort_errors.pop()
        await super().abort_session(session_id)
        aborted, self.running = self.running, False
        if not self.reports_aborts:
            return
        if aborted:
            await self.push_event(event_named_error(session_id, "MessageAbortedError"))
        await self.push_event(IDLE_STATUS)
        await self.push_event(IDLE)

    async def advance(self, target: Start) -> None:
        """Take the held prompt on to ``target``, its events handled."""
        for step in Start:
            if self.reached < step <= target:
                await self._enter(step)
                self.reached = step
        await publish_events(self)

    async def _enter(self, step: Start) -> None:
        match step:
            case Start.ACCEPTED:
                self.submission.released.set()
            case Start.STORED:
                await self.push_event(
                    event_user_message_updated(SESSION, self.held_prompt_id)
                )
            case Start.RUNNING:
                self.running = True
                await self.push_event(event_session_busy(SESSION))

    async def act_if_running(self) -> None:
        if self.running:
            await self.band.call(
                BandTool.SEND_MESSAGE,
                {"content": STOPPED_RESULT, "mentions": ["@alice"]},
            )


async def stop_second_prompt(
    adapter: OpencodeAdapter,
    client: StartingClient,
    tools: Sequence[FakeAgentTools],
    *,
    at: Start,
) -> None:
    """Complete a first turn, then stop a second once its prompt reached ``at``."""
    first, second = tools
    await run_single_turn(adapter, first)
    async with background(deliver_followup(adapter, second, content="two")) as turn:
        await client.submission.arrived()
        await client.advance(at)
        await adapter.on_interrupt("room-1", ControlMode.STOP)
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)


async def deliver_once_admitted(adapter: OpencodeAdapter, tools: FakeAgentTools) -> int:
    """Offer a follow-up as the runtime does, again whenever the room may be
    ready; return how often it was held."""
    held = 0
    while True:
        try:
            await deliver_followup(adapter, tools, content="three")
        except InputNotAccepted as refused:
            assert refused.ready is not None
            done, _ = await asyncio.wait({refused.ready}, timeout=UNTIL_TIMEOUT_S)
            assert done, "the room was never reopened"
            held += 1
        else:
            return held
