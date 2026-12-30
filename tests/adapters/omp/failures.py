"""Inject external runtime and platform failures."""

from __future__ import annotations

import asyncio

from pydantic import JsonValue

from band.core.delivery import DeliveryFailedError
from band.integrations.omp.wire import (
    OmpCommandName,
    OmpHostToolCall,
)
from band.runtime.tools import ToolCallOutcome
from band.testing import FakeAgentTools
from tests.adapters.omp.lifecyclekit import FirstCloseFailsRuntime
from tests.adapters.omp.runtime import PendingRuntime


class CancelDuringFailureTools(FakeAgentTools):
    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def send_failure(self, failure):
        self.entered.set()
        await self.release.wait()
        return await super().send_failure(failure)


class FailedDeliveryTools(FakeAgentTools):
    async def execute_tool_call_structured(self, tool_name, arguments):
        return ToolCallOutcome(
            value={"error": "delivery rejected"},
            ok=False,
            error_message="delivery rejected",
        )


class FirstCloseFailsDeliveryRuntime(FirstCloseFailsRuntime):
    async def _prompt_body(self, _message, *, on_event, on_tool, on_ui):
        raise DeliveryFailedError(RuntimeError("delivery rejected"))


class HangAfterPromptRuntime(PendingRuntime):
    def __init__(self, *_args, **_kwargs):
        super().__init__(*_args, **_kwargs)
        self.prompted = False
        self.hung = asyncio.Event()

    async def _prompt_body(self, _message, *, on_event, on_tool, on_ui):
        await on_tool(
            OmpHostToolCall(
                id="host-call",
                toolCallId="reply",
                toolName="band_send_message",
                arguments={"content": "Already replied"},
            )
        )
        self.prompted = True

    async def request(self, command, **_parameters):
        if command == OmpCommandName.GET_STATE and self.prompted:
            self.hung.set()
            await asyncio.Event().wait()
        return await super().request(command, **_parameters)


class BoomGetStateAfterReplyRuntime(HangAfterPromptRuntime):
    async def request(self, command, **_parameters):
        if command == OmpCommandName.GET_STATE and self.prompted:
            raise RuntimeError("state failed")
        return await super().request(command, **_parameters)


class LeftoverHostToolRuntime(BoomGetStateAfterReplyRuntime):
    def __init__(self, *_args, **_kwargs):
        super().__init__(*_args, **_kwargs)
        self.leftover: asyncio.Task | None = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def _prompt_body(self, _message, *, on_event, on_tool, on_ui):
        await super()._prompt_body(
            _message, on_event=on_event, on_tool=on_tool, on_ui=on_ui
        )

        async def leftover_call() -> None:
            self.started.set()
            await self.release.wait()
            await on_tool(
                OmpHostToolCall(
                    id="late-call",
                    toolCallId="late",
                    toolName="band_send_message",
                    arguments={"content": "Late reply"},
                )
            )

        self.leftover = asyncio.create_task(leftover_call())


class CrashPromptRuntime(PendingRuntime):
    async def _prompt_body(self, _message, *, on_event, on_tool, on_ui):
        raise RuntimeError("provider crashed")


class LoggedRuntime(PendingRuntime):
    """Answer each prompt, recording it in the log its launcher shares."""

    def __init__(self, prompts: list[str]) -> None:
        super().__init__()
        self.prompts = prompts
        self.finish.set()

    async def _write_prompt(self, _message: str) -> None:
        self.prompts.append(_message)


class PromptCrashes(LoggedRuntime):
    async def _write_prompt(self, _message: str) -> None:
        await super()._write_prompt(_message)
        raise RuntimeError("provider crashed")


class PromptAndCloseCrash(PromptCrashes):
    """The failed prompt's process also fails its first close."""

    close_failed = False

    async def close(self) -> None:
        if not self.close_failed:
            self.close_failed = True
            raise RuntimeError("close failed")
        await super().close()


class StateReadCrashes(LoggedRuntime):
    """The prompt completes, then the state read that follows it fails."""

    async def request(
        self, command: str, **_parameters: JsonValue
    ) -> dict[str, JsonValue]:
        if self.prompts and command == OmpCommandName.GET_STATE:
            raise RuntimeError("state failed")
        return await super().request(command, **_parameters)


class PromptLog:
    """Launch ``first``, then healthy runtimes, logging every prompt."""

    def __init__(self) -> None:
        self.first: type[LoggedRuntime] = PromptCrashes
        self.prompts: list[str] = []
        self._launched = False

    def __call__(self, *_args: object, **_kwargs: object) -> LoggedRuntime:
        runtime = LoggedRuntime if self._launched else self.first
        self._launched = True
        return runtime(self.prompts)


class DeliveryCrashRuntime(PendingRuntime):
    async def _prompt_body(self, _message, *, on_event, on_tool, on_ui):
        raise DeliveryFailedError(RuntimeError("delivery rejected"))
