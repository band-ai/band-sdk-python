"""ACP partial updates describe running operations without activating pending calls."""

from __future__ import annotations

import pytest
from acp.schema import ToolCallProgress, ToolCallStart

from band.core.types import Emit
from band.integrations.acp.types import ToolStatus
from band.runtime.activity import UNKNOWN_ACTIVITY_TOOL_NAME
from band.runtime.tools.types import BandTool
from band.testing.activity import SHOWN_REASONING, shown_tool
from tests.integrations.acp.acp_toolkit.agent import cursor_mcp_naming
from tests.integrations.acp.clientbehavior.kit import (
    band_activity_call,
    band_activity_metadata,
)
from tests.integrations.acp.clientbehavior.nativeactivity import collect_native_activity

FIRST = BandTool.GET_PARTICIPANTS
SECOND = BandTool.LOOKUP_PEERS


class TestActivityTransitions:
    @pytest.mark.parametrize(
        "emit", [(), (Emit.TOOL_CALLS,)], ids=["silent", "narrated"]
    )
    @pytest.mark.parametrize(
        ("updates", "expected"),
        [
            (
                [
                    band_activity_call("a", FIRST, ToolStatus.IN_PROGRESS),
                    band_activity_call("b", SECOND, ToolStatus.PENDING),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.COMPLETED),
                    ToolCallProgress(tool_call_id="b", status=ToolStatus.IN_PROGRESS),
                    ToolCallProgress(tool_call_id="b", status=ToolStatus.COMPLETED),
                ],
                [
                    shown_tool(FIRST),
                    SHOWN_REASONING,
                    shown_tool(SECOND),
                    SHOWN_REASONING,
                ],
            ),
            (
                [
                    band_activity_call("a", FIRST, None),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.IN_PROGRESS),
                    ToolCallProgress(tool_call_id="a", title="another private title"),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.COMPLETED),
                ],
                [shown_tool(FIRST), SHOWN_REASONING],
            ),
            (
                [
                    band_activity_call("a", FIRST, ToolStatus.COMPLETED),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.IN_PROGRESS),
                ],
                [],
            ),
            (
                [
                    band_activity_call("a", FIRST, ToolStatus.IN_PROGRESS),
                    band_activity_call("b", SECOND, ToolStatus.IN_PROGRESS),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.PENDING),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.IN_PROGRESS),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.COMPLETED),
                    ToolCallProgress(tool_call_id="b", status=ToolStatus.FAILED),
                ],
                [
                    shown_tool(FIRST),
                    shown_tool(SECOND),
                    shown_tool(FIRST),
                    SHOWN_REASONING,
                ],
            ),
            (
                [
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.IN_PROGRESS),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.COMPLETED),
                ],
                [shown_tool(UNKNOWN_ACTIVITY_TOOL_NAME), SHOWN_REASONING],
            ),
            (
                [
                    ToolCallStart(
                        tool_call_id="a", title="private", status=ToolStatus.IN_PROGRESS
                    ),
                    band_activity_call("b", SECOND, ToolStatus.IN_PROGRESS),
                    cursor_mcp_naming("a", "band", FIRST, {}),
                    ToolCallProgress(tool_call_id="b", status=ToolStatus.COMPLETED),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.COMPLETED),
                ],
                [
                    shown_tool(UNKNOWN_ACTIVITY_TOOL_NAME),
                    shown_tool(SECOND),
                    SHOWN_REASONING,
                ],
            ),
            (
                [
                    ToolCallStart(
                        tool_call_id="a", title="private", status=ToolStatus.IN_PROGRESS
                    ),
                    ToolCallProgress(tool_call_id="a").model_copy(
                        update={"field_meta": band_activity_metadata(FIRST)},
                    ),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.COMPLETED),
                ],
                [
                    shown_tool(UNKNOWN_ACTIVITY_TOOL_NAME),
                    shown_tool(FIRST),
                    SHOWN_REASONING,
                ],
            ),
            (
                [
                    band_activity_call("a", FIRST, ToolStatus.IN_PROGRESS),
                    ToolCallProgress(tool_call_id="a").model_copy(
                        update={"field_meta": {"mcp": None}}
                    ),
                    ToolCallProgress(tool_call_id="a").model_copy(
                        update={"field_meta": band_activity_metadata(FIRST)},
                    ),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.COMPLETED),
                ],
                [
                    shown_tool(FIRST),
                    shown_tool(UNKNOWN_ACTIVITY_TOOL_NAME),
                    shown_tool(FIRST),
                    SHOWN_REASONING,
                ],
            ),
            (
                [
                    ToolCallStart(
                        tool_call_id="a", title="private", status=ToolStatus.IN_PROGRESS
                    ),
                    band_activity_call("b", SECOND, ToolStatus.IN_PROGRESS),
                    ToolCallProgress(tool_call_id="a").model_copy(
                        update={"field_meta": band_activity_metadata(FIRST)},
                    ),
                    ToolCallProgress(tool_call_id="b", status=ToolStatus.COMPLETED),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.COMPLETED),
                ],
                [
                    shown_tool(UNKNOWN_ACTIVITY_TOOL_NAME),
                    shown_tool(SECOND),
                    SHOWN_REASONING,
                ],
            ),
            (
                [
                    band_activity_call("a", FIRST, ToolStatus.IN_PROGRESS),
                    ToolCallProgress(tool_call_id="a").model_copy(
                        update={"field_meta": {"other": "metadata"}}
                    ),
                    ToolCallProgress(tool_call_id="a", status=ToolStatus.COMPLETED),
                ],
                [shown_tool(FIRST), SHOWN_REASONING],
            ),
        ],
        ids=[
            "pending-does-not-hide-running",
            "partial-update-retains-running",
            "terminal-does-not-resurrect",
            "resume-starts-again",
            "update-without-start",
            "late-name-keeps-order",
            "metadata-only-renames-running",
            "metadata-only-rejection-and-recovery",
            "metadata-only-rename-keeps-order",
            "unrelated-metadata-retains-identity",
        ],
    )
    async def test_partial_call_lifecycle(
        self,
        emit: tuple[Emit, ...],
        updates: list[ToolCallStart | ToolCallProgress],
        expected: list[dict[str, str]],
    ) -> None:
        recorder = await collect_native_activity(updates, emit=emit)
        assert recorder.events == expected
