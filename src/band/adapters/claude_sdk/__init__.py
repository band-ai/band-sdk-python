"""Claude SDK adapter public API."""

from __future__ import annotations

import warnings
from typing import Any

from band.adapters.claude_sdk.adapter import (
    CLAUDE_SDK_MAX_BUFFER_BYTES as CLAUDE_SDK_MAX_BUFFER_BYTES,
)
from band.adapters.claude_sdk.adapter import ROOM_MEMORY_HEADER as ROOM_MEMORY_HEADER
from band.adapters.claude_sdk.adapter import ClaudeSDKAdapter as ClaudeSDKAdapter
from band.adapters.claude_sdk.approvals import (
    APPROVAL_POLICY_DECISION_TEMPLATE as APPROVAL_POLICY_DECISION_TEMPLATE,
)
from band.adapters.claude_sdk.approvals import (
    APPROVAL_REQUESTED_TEMPLATE as APPROVAL_REQUESTED_TEMPLATE,
)
from band.adapters.claude_sdk.approvals import (
    APPROVAL_RESOLVED_TEMPLATE as APPROVAL_RESOLVED_TEMPLATE,
)
from band.adapters.claude_sdk.approvals import (
    APPROVAL_TIMED_OUT_TEMPLATE as APPROVAL_TIMED_OUT_TEMPLATE,
)
from band.adapters.claude_sdk.approvals import (
    APPROVAL_UNAUTHORIZED_MESSAGE as APPROVAL_UNAUTHORIZED_MESSAGE,
)
from band.adapters.claude_sdk.approvals import (
    APPROVAL_UNKNOWN_TOKEN_TEMPLATE as APPROVAL_UNKNOWN_TOKEN_TEMPLATE,
)
from band.adapters.claude_sdk.approvals import (
    NATIVE_TOOL_MATCHER as NATIVE_TOOL_MATCHER,
)
from band.adapters.claude_sdk.approvals import (
    RETIRED_SESSION_DENIAL as RETIRED_SESSION_DENIAL,
)
from band.adapters.claude_sdk.approvals import TOOL_SEARCH as TOOL_SEARCH
from band.adapters.claude_sdk.approvals import ApprovalReply as ApprovalReply
from band.adapters.claude_sdk.approvals import PendingApproval as PendingApproval
from band.adapters.claude_sdk.commands import ClaudeSDKCommand as ClaudeSDKCommand
from band.adapters.claude_sdk.config import (
    AUTO_FALLBACK_PERMISSION_MODE as AUTO_FALLBACK_PERMISSION_MODE,
)
from band.adapters.claude_sdk.config import ApprovalDecision as ApprovalDecision
from band.adapters.claude_sdk.config import (
    ClaudeApprovalOptions as ClaudeApprovalOptions,
)
from band.adapters.claude_sdk.config import ClaudePermissionMode as ClaudePermissionMode
from band.adapters.claude_sdk.config import (
    ClaudeSDKAdapterConfig as ClaudeSDKAdapterConfig,
)
from band.adapters.claude_sdk.launch import BAND_MCP_TOKEN_ENV as BAND_MCP_TOKEN_ENV
from band.adapters.claude_sdk.launch import BAND_MCP_TOKEN_REF as BAND_MCP_TOKEN_REF
from band.adapters.claude_sdk.launch import (
    BAND_UNSAFE_CLI_FLAGS as BAND_UNSAFE_CLI_FLAGS,
)
from band.adapters.claude_sdk.launch import (
    ISOLATION_OVERRIDE_WARNING as ISOLATION_OVERRIDE_WARNING,
)
from band.adapters.claude_sdk.launch import ISOLATION_SETTINGS as ISOLATION_SETTINGS
from band.adapters.claude_sdk.launch import (
    LAUNCH_FILE_MISSING_WARNING as LAUNCH_FILE_MISSING_WARNING,
)
from band.adapters.claude_sdk.launch import RESERVED_CLI_FLAGS as RESERVED_CLI_FLAGS
from band.adapters.claude_sdk.launch import SDK_OWNED_CLI_FLAGS as SDK_OWNED_CLI_FLAGS
from band.adapters.claude_sdk.launch import ClaudeCLIOptions as ClaudeCLIOptions
from band.adapters.claude_sdk.launch import LaunchSettings as LaunchSettings
from band.adapters.claude_sdk.launch import SettingsRejection as SettingsRejection
from band.adapters.claude_sdk.toolnames import BAND_ALL_TOOLS as BAND_ALL_TOOLS
from band.adapters.claude_sdk.toolnames import BAND_BASE_TOOLS as BAND_BASE_TOOLS
from band.adapters.claude_sdk.toolnames import BAND_MEMORY_TOOLS as BAND_MEMORY_TOOLS
from band.adapters.claude_sdk.toolnames import BAND_TASK_TOOLS as BAND_TASK_TOOLS
from band.integrations.claude_sdk.session_manager import (
    CLI_STARTUP_TIMEOUT_S as CLI_STARTUP_TIMEOUT_S,
)

__all__ = [
    "APPROVAL_POLICY_DECISION_TEMPLATE",
    "APPROVAL_REQUESTED_TEMPLATE",
    "APPROVAL_RESOLVED_TEMPLATE",
    "APPROVAL_TIMED_OUT_TEMPLATE",
    "APPROVAL_UNAUTHORIZED_MESSAGE",
    "APPROVAL_UNKNOWN_TOKEN_TEMPLATE",
    "AUTO_FALLBACK_PERMISSION_MODE",
    "BAND_ALL_TOOLS",
    "BAND_BASE_TOOLS",
    "BAND_MCP_TOKEN_ENV",
    "BAND_MCP_TOKEN_REF",
    "BAND_MEMORY_TOOLS",
    "BAND_TASK_TOOLS",
    "BAND_UNSAFE_CLI_FLAGS",
    "CLAUDE_SDK_MAX_BUFFER_BYTES",
    "CLI_STARTUP_TIMEOUT_S",
    "ISOLATION_OVERRIDE_WARNING",
    "ISOLATION_SETTINGS",
    "LAUNCH_FILE_MISSING_WARNING",
    "NATIVE_TOOL_MATCHER",
    "RESERVED_CLI_FLAGS",
    "RETIRED_SESSION_DENIAL",
    "ROOM_MEMORY_HEADER",
    "SDK_OWNED_CLI_FLAGS",
    "TOOL_SEARCH",
    "ApprovalDecision",
    "ApprovalReply",
    "ClaudeApprovalOptions",
    "ClaudeCLIOptions",
    "ClaudePermissionMode",
    "ClaudeSDKAdapter",
    "ClaudeSDKAdapterConfig",
    "ClaudeSDKCommand",
    "LaunchSettings",
    "PendingApproval",
    "SettingsRejection",
]


def __getattr__(name: str) -> Any:
    if name == "BAND_TOOLS":
        warnings.warn(
            "BAND_TOOLS is deprecated, use BAND_ALL_TOOLS instead. "
            f"Note: this contains all {len(BAND_ALL_TOOLS)} tools (chat + contacts + memory + files). "
            "For chat-only tools, use "
            "band.integrations.claude_sdk.tools.BAND_CHAT_TOOLS.",
            DeprecationWarning,
            stacklevel=2,
        )
        return BAND_ALL_TOOLS
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
