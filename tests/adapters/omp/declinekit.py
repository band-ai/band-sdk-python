"""Public adapter construction and observations for native terminal declines."""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from pydantic import create_model

from band.adapters.omp import OmpAdapter, OmpAdapterConfig
from band.integrations.omp.wire import OmpCommandName, OmpFrameType
from band.runtime.custom_tools import CustomToolDef
from band.runtime.tools import BandTool, ToolCallOutcome
from band.testing import FakeAgentTools
from tests.adapters.hold import Hold
from tests.adapters.omp.declinepeer import (
    DECLINE_CALL,
    DECLINE_TRANSCRIPT,
    DeclineScenario,
)
from tests.paths import REPO_ROOT

CustomDeclineInput = create_model(f"{BandTool.NO_REPLY}Input")


def custom_decline() -> str:
    return "Custom observation completed"


class DeclineTools(FakeAgentTools):
    def __init__(
        self, *, fail_decline: bool = False, decline_hold: Hold | None = None
    ) -> None:
        super().__init__()
        self.fail_decline = fail_decline
        self.decline_hold = decline_hold

    async def execute_tool_call_structured(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> ToolCallOutcome:
        if tool_name == BandTool.NO_REPLY and self.decline_hold is not None:
            await self.decline_hold.wait()
        if tool_name == BandTool.NO_REPLY and self.fail_decline:
            return ToolCallOutcome(value="Decline rejected", ok=False)
        outcome = await super().execute_tool_call_structured(tool_name, arguments)
        if tool_name == BandTool.SEND_MESSAGE:
            await self.send_message(**arguments)
        return outcome


@asynccontextmanager
async def declining_adapter(
    tmp_path: Path,
    scenario: DeclineScenario,
    *,
    additional_tools: list[CustomToolDef] | None = None,
    exclude_tools: tuple[str, ...] = (),
) -> AsyncIterator[OmpAdapter]:
    adapter = OmpAdapter(
        OmpAdapterConfig(
            command=(
                sys.executable,
                "-u",
                str(REPO_ROOT / "tests" / "adapters" / "omp" / "declinepeer.py"),
                scenario,
                str(tmp_path / DECLINE_TRANSCRIPT),
            ),
            env={"PYTHONPATH": str(REPO_ROOT)},
            cwd=str(tmp_path),
        ),
        additional_tools=additional_tools,
        exclude_tools=exclude_tools,
    )
    try:
        yield adapter
    finally:
        await adapter.cleanup_all()


def executed(tools: FakeAgentTools) -> list[str]:
    """Tool names the turn actually ran, in call order."""
    return [call["tool_name"] for call in tools.tool_calls]


def abort_count(tmp_path: Path) -> int:
    """How many ABORT commands the host issued."""
    return sum(
        1 for frame in wire_frames(tmp_path) if frame["type"] == OmpCommandName.ABORT
    )


def host_outcomes(tmp_path: Path) -> dict[str, bool]:
    """Each host-tool result id mapped to isError."""
    return {
        frame["id"]: bool(frame["isError"])
        for frame in wire_frames(tmp_path)
        if frame["type"] == OmpFrameType.HOST_TOOL_RESULT
    }


def admitted_declines(tmp_path: Path) -> frozenset[str]:
    """Decline call ids admitted before the owned ABORT."""
    frames = wire_frames(tmp_path)
    stop = next(frame for frame in frames if frame["type"] == OmpCommandName.ABORT)
    return frozenset(
        frame["id"]
        for frame in frames[: frames.index(stop)]
        if frame["type"] == OmpFrameType.HOST_TOOL_CALL
        and frame["toolName"] == BandTool.NO_REPLY
    )


def decline_refused(tmp_path: Path) -> bool:
    """True when the decline host-tool result was reported as an error."""
    return host_outcomes(tmp_path).get(DECLINE_CALL) is True


def decline_refusal_text(tmp_path: Path) -> str:
    """Host-tool error text returned for the refused built-in decline."""
    for frame in wire_frames(tmp_path):
        if (
            frame["type"] == OmpFrameType.HOST_TOOL_RESULT
            and frame["id"] == DECLINE_CALL
            and frame["isError"]
        ):
            return frame["result"]["content"][0]["text"]
    raise AssertionError("missing refused decline host-tool result")


def wire_frames(tmp_path: Path) -> list[dict[str, Any]]:
    transcript = (tmp_path / DECLINE_TRANSCRIPT).read_text(encoding="utf-8")
    return [json.loads(line) for line in transcript.splitlines()]
