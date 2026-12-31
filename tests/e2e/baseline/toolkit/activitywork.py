"""Real resource-backed work held at explicit invocation boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import cast
from uuid import uuid4

import httpx
from pydantic import BaseModel

from tests.e2e.baseline.toolkit.observations.tool_calls import ToolCall
from tests.e2e.baseline.toolkit.tools import ToolSpec

LOOKUP_PATH = "/users/1"
ACTIVITY_PROMPT = "For each request call the requested activity tool afresh, then report its complete opaque result using band_send_message. Earlier results cannot answer a new request."


class Operation(StrEnum):
    A = "A"
    B = "B"
    C = "C"


class ActivityLookupInput(BaseModel):
    """Retrieve a fresh opaque result for the requested operation."""

    key: Operation
    private_note: str


@dataclass
class Invocation:
    # Unique per operation, so a model cannot run one it was not yet asked for.
    note: str = field(default_factory=lambda: uuid4().hex)
    repeats: int = 0
    started: bool = False
    cancelled: bool = False
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    result: str = ""


def repeated_invocation(key: Operation) -> ValueError:
    """What a second call of one operation raises, so the model sees it fail."""
    return ValueError(f"Operation {key.value} already has an invocation")


class ActivityWork:
    def __init__(
        self, client: httpx.AsyncClient, base_url: str, *, deadline_s: float
    ) -> None:
        self._client, self._base_url = client, base_url
        self.deadline_s = deadline_s
        self.operations = {key: Invocation() for key in Operation}
        self.tool = ToolSpec(ActivityLookupInput, self.execute)

    def __getitem__(self, key: Operation) -> Invocation:
        return self.operations[key]

    async def execute(self, args: BaseModel) -> str:
        request = cast(ActivityLookupInput, args)
        work = self.operations[request.key]
        if request.private_note != work.note:
            raise ValueError("The operation requires its current private note")
        if work.started:
            work.repeats += 1
            raise repeated_invocation(request.key)
        work.started = True
        try:
            response = await self._client.get(f"{self._base_url}{LOOKUP_PATH}")
            response.raise_for_status()
            work.result = f"{response.json()['name']}-{uuid4().hex}"
            work.entered.set()
            await work.release.wait()
            return work.result
        except asyncio.CancelledError:
            work.cancelled = True
            raise
        finally:
            work.settled.set()

    def request(self, key: Operation) -> ActivityLookupInput:
        return ActivityLookupInput(key=key, private_note=self[key].note)

    def instruction(self, key: Operation) -> str:
        return f"Call {self.tool.name} now with key={key.value} and private_note={self[key].note}. Report only its fresh result to this room."

    async def entered(self, key: Operation) -> None:
        async with asyncio.timeout(self.deadline_s):
            await self[key].entered.wait()

    async def settled(self, key: Operation) -> None:
        async with asyncio.timeout(self.deadline_s):
            await self[key].settled.wait()

    async def completed(self, key: Operation) -> str:
        """Wait for ``key``'s call to return; fail if it was cancelled instead."""
        await self.settled(key)
        if self[key].cancelled:
            raise AssertionError(
                f"Operation {key.value} was cancelled before the test released it"
            )
        return self[key].result

    def assert_model_repeats(
        self,
        key: Operation,
        calls: Sequence[ToolCall],
        *,
        model_requests: Sequence[ToolCall] | None = None,
    ) -> None:
        """Require a distinct model call for each repeated execution."""
        repeats = self[key].repeats
        if not repeats:
            return

        def matching_ids(events: Sequence[ToolCall]) -> list[str | None]:
            return [
                call.tool_call_id
                for call in events
                if call.name == self.tool.name
                and call.args.get("key") == key.value
                and call.args.get("private_note") == self[key].note
            ]

        call_ids = matching_ids(calls)
        if model_requests is not None and all(call_id is None for call_id in call_ids):
            assert len(call_ids) == repeats + 1, (
                f"Operation {key.value} executed {repeats + 1} times but reported "
                f"{len(call_ids)} room tool calls"
            )
            call_ids = matching_ids(model_requests)
        assert (
            len(call_ids) == repeats + 1
            and all(call_ids)
            and len(set(call_ids)) == len(call_ids)
        ), (
            f"Operation {key.value} repeated without a distinct model tool-call id: {call_ids}"
        )

    @asynccontextmanager
    async def releasing_on_exit(self) -> AsyncIterator[None]:
        try:
            yield
        finally:
            for work in self.operations.values():
                work.release.set()
            for key, work in self.operations.items():
                if work.started:
                    await self.settled(key)
