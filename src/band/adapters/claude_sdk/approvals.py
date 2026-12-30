"""Which native tool calls need approval, and how the room is asked."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from band.adapters.claude_sdk.commands import ClaudeSDKCommand
from band.adapters.claude_sdk.config import ApprovalDecision
from band.runtime.tools import MCP_TOOL_PREFIX

if TYPE_CHECKING:
    from claude_agent_sdk.types import (  # type: ignore[import-not-found]
        HookContext,
        HookInput,
        HookJSONOutput,
    )

# Chat-facing approval prompt/resolution text (mirrors
# band.adapters.opencode.approvals.wording's constant style) -- named so callers
# (e.g. E2E smokes) can anchor on the exact wording instead of re-typing it.
APPROVAL_REQUESTED_TEMPLATE = (
    "Approval requested ({summary}). Token: `{token}`.\n"
    f"Reply `/{ClaudeSDKCommand.APPROVE} {{token}}` or "
    f"`/{ClaudeSDKCommand.DECLINE} {{token}}`.\n"
    f"Use `/{ClaudeSDKCommand.APPROVALS}` to list pending approvals."
)

APPROVAL_RESOLVED_TEMPLATE = "Approval `{token}` resolved as **{decision}**."

APPROVAL_TIMED_OUT_TEMPLATE = "Approval `{token}` timed out. Decision: **{decision}**."

# An auto_accept / auto_decline decision, announced without asking anyone.
APPROVAL_POLICY_DECISION_TEMPLATE = (
    "Approval requested ({summary}). Policy decision: **{decision}**."
)

APPROVAL_UNKNOWN_TOKEN_TEMPLATE = (
    "Unknown approval token `{token}`. Available: {available}."
)

APPROVAL_UNAUTHORIZED_MESSAGE = "You are not authorized to approve or decline tool use."

# A permission request from a CLI whose residency was retired or replaced.
RETIRED_SESSION_DENIAL = "This Claude session was retired"

# Claude Code's lookup for deferred tool definitions -- including Band's own, which
# it must load before it can reply. It only reads definitions, so gating it would
# make a room approve every lookup before the agent could answer.
TOOL_SEARCH = "ToolSearch"

# Band's MCP tools and ToolSearch are intentionally always available;
# Approvals only gate Claude Code's side-effecting native tools.
NATIVE_TOOL_MATCHER = rf"^(?!{re.escape(MCP_TOOL_PREFIX)}|{re.escape(TOOL_SEARCH)}$).+"


async def ask_before_native_tool(
    _hook_input: HookInput,
    _tool_name: str | None,
    _context: HookContext,
) -> HookJSONOutput:
    """PreToolUse hook that forces every native tool call to ``can_use_tool``.

    ``hookSpecificOutput.permissionDecision: "ask"`` is what actually routes a
    tool call to the ``can_use_tool`` callback (verified against
    ``claude_agent_sdk.types.ToolPermissionContext.decision_reason``'s own
    docstring). A bare ``continue_: True`` carries no permission decision, so
    the CLI falls back to its own ``permission_mode``-driven default instead
    of ever consulting ``can_use_tool`` -- silently skipping chat-based manual
    approval for native tools (Bash/Write/Edit) under the adapter's default
    ``ClaudePermissionMode.ACCEPT_EDITS``.
    """
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
        }
    }


@dataclass(frozen=True)
class ApprovalReply:
    """A room member's ``/approve`` or ``/decline`` for one pending approval."""

    decision: ApprovalDecision
    sender_id: str


@dataclass
class PendingApproval:
    """A tool-use approval request waiting for a chat-room decision.

    ``future`` resolves to ``None`` when eviction or room teardown forces a
    decline without any reply.
    """

    tool_name: str
    tool_input: dict[str, Any]
    summary: str
    created_at: datetime
    future: asyncio.Future[ApprovalReply | None]
