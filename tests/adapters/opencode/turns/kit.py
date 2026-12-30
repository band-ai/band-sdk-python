"""OpenCode clients whose abort or failed prompt misbehaves as the server can."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from band.integrations.opencode import ApprovalReply
from tests.adapters.hold import Hold
from tests.adapters.opencode.helpers import (
    FIRST_ANSWER,
    SECOND_ANSWER,
    FakeOpencodeClient,
    ServerStep,
    event_session_idle,
    event_user_message_updated,
    model_answer,
)


class CancelOnAbortClient(FakeOpencodeClient):
    async def abort_session(self, session_id: str) -> None:
        raise asyncio.CancelledError


class UndeliveredReplyClient(FakeOpencodeClient):
    """OpenCode that loses an approval's reply once ``failing_reply`` lets it go."""

    def __init__(self, **fake: Any) -> None:
        super().__init__(**fake)
        self.failing_reply = Hold()

    async def reply_permission(
        self, permission_id: str, *, reply: ApprovalReply, message: str | None = None
    ) -> None:
        await self.failing_reply.wait()
        raise httpx.ConnectError("The approval was not delivered")


class FailingRunnerClient(UndeliveredReplyClient):
    """OpenCode whose second prompt fails in a session that already answered one.

    As in OpenCode 1.18.4, the failure publishes an error and an idle while the
    session's runner still cleans up. Until that ends with another idle, a new
    prompt is stored but never run, and an abort does not return.
    """

    def __init__(
        self,
        *failure: ServerStep,
        cleans_up_first: bool = False,
        abort_gate: Hold | None = None,
        unreachable: bool = False,
    ) -> None:
        idle: list[ServerStep] = [] if unreachable else [event_session_idle("sess-1")]
        cleaned_up: list[ServerStep] = [self._end_cleanup] if cleans_up_first else []
        super().__init__(
            prompt_event_sequences=[
                model_answer("msg-1", FIRST_ANSWER),
                [self._start_cleanup, *failure, *idle, *cleaned_up],
                model_answer("msg-3", SECOND_ANSWER),
            ]
        )
        self.abort_gate = abort_gate
        # Both of the failure's idles are lost with the connection.
        self.unreachable = unreachable
        self._cleaning_up = False

    async def _start_cleanup(self) -> None:
        self._cleaning_up = True

    async def _end_cleanup(self) -> None:
        if self._cleaning_up:
            self._cleaning_up = False
            await self.push_event(event_session_idle("sess-1"))

    async def prompt_async(
        self, session_id: str, *, message_id: str | None = None, **prompt: Any
    ) -> None:
        if not self._cleaning_up:
            await super().prompt_async(session_id, message_id=message_id, **prompt)
            return
        assert message_id is not None
        self.prompt_calls.append(
            {"session_id": session_id, "message_id": message_id, **prompt}
        )
        await self.push_event(event_user_message_updated(session_id, message_id))
        await self._end_cleanup()

    async def abort_session(self, session_id: str) -> None:
        await super().abort_session(session_id)
        if self.abort_gate:
            await self.abort_gate.wait()
        if self.unreachable:
            self._cleaning_up = False
            raise httpx.ConnectError("OpenCode is gone")
        await self._end_cleanup()
