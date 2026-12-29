"""Claude SDK adapter configuration."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Self

from pydantic import (
    DirectoryPath,
    Field,
    NonNegativeFloat,
    PositiveFloat,
    PositiveInt,
    field_validator,
    model_validator,
)

from band.adapters.claude_sdk.launch import ClaudeCLIOptions
from band.core.adapterconfig import BaseAdapterConfig
from band.core.retention import (
    RoomRetentionConfig,
    require_disabled_retention,
)
from band.core.turn_lifecycle import (
    TURN_SETTLE_GRACE_S,
    TurnSettleTimeout,
)
from band.core.types import ApprovalMode
from band.integrations.claude_sdk.dedup_tools import DEFAULT_DEDUP_TTL_SECONDS
from band.integrations.claude_sdk.session_manager import default_claude_retention

try:
    from claude_agent_sdk.types import (  # type: ignore[import-not-found]
        EffortLevel,
        SettingSource,
    )
except ImportError:
    if not TYPE_CHECKING:
        # ClaudeSDKAdapterConfig's annotations name these; without them the
        # config cannot be built, so the adapter's install hint is never reached.
        EffortLevel = SettingSource = str

ApprovalDecision = Literal["accept", "decline"]


class ClaudePermissionMode(StrEnum):
    """Claude Code's permission modes, exactly ``claude_agent_sdk``'s
    ``PermissionMode`` values (pinned by tests/adapters/claude_sdk/test_config.py).

    See https://code.claude.com/docs/en/permission-modes.
    """

    DEFAULT = "default"
    ACCEPT_EDITS = "acceptEdits"
    PLAN = "plan"
    BYPASS_PERMISSIONS = "bypassPermissions"
    # Denies every prompt without calling can_use_tool, so no approval policy
    # ever gets to decide.
    DONT_ASK = "dontAsk"
    AUTO = "auto"


# The mode the CLI starts in when the account or model can't run AUTO.
AUTO_FALLBACK_PERMISSION_MODE = ClaudePermissionMode.DEFAULT


class ClaudeApprovalOptions(BaseAdapterConfig):
    """Chat-based approval of Claude's native tool calls (Bash, Write, ...).

    Band's own tools are never gated.

    Attributes:
        mode: ``"manual"`` asks the room (``/approve``, ``/decline``);
            ``"auto_accept"`` and ``"auto_decline"`` decide without asking.
        text_notifications: Post a room message for each auto decision.
        wait_timeout_s: Seconds a manual approval waits before
            ``timeout_decision`` applies. The wait counts toward the
            adapter's ``turn_timeout_s``.
        timeout_decision: Decision applied when a manual approval times out.
        max_pending_per_room: Pending approvals kept per room; the oldest is
            declined when a new one would exceed it.
        authorized_senders: Sender ids allowed to ``/approve`` and
            ``/decline``. ``None`` admits any room participant.
    """

    mode: ApprovalMode
    text_notifications: bool = True
    wait_timeout_s: PositiveFloat = 300.0
    timeout_decision: ApprovalDecision = "decline"
    max_pending_per_room: PositiveInt = 50
    authorized_senders: frozenset[str] | None = None


class ClaudeSDKAdapterConfig(BaseAdapterConfig):
    """Runtime configuration for Claude Code sessions.

    ``effort`` and ``setting_sources`` are typed as ``claude_agent_sdk``'s own
    literals, so the installed SDK decides which values are valid.

    Attributes:
        model: Full model ID or family alias (``"sonnet"``, ``"opus"``,
            ``"haiku"``, ``"inherit"``). ``None`` pins
            ``band.core.defaultmodels.ANTHROPIC_MODEL``.
        fallback_model: Model the CLI uses when ``model`` is unavailable.
        retention: Room residency settings. Idle retention is unavailable;
            ``transition_timeout_s`` bounds each CLI startup and close a caller
            waits on, and defaults to ``CLI_STARTUP_TIMEOUT_S``.
        custom_section: Extra instructions appended to the system prompt.
        max_thinking_tokens: Extended-thinking budget; ``None`` disables it.
        effort: Response effort level; ``None`` uses the model default.
        permission_mode: Claude Code permission mode, forwarded to the CLI
            (see :class:`ClaudePermissionMode`). ``DONT_ASK`` cannot be
            combined with ``approvals``.
        cwd: Explicit shared working directory; omit for isolated room workspaces.
        setting_sources: Host settings the CLI loads (skills, subagents,
            settings under ``~/.claude`` and ``./.claude``). Empty by default
            so the agent's capabilities are defined by the adapter, not by
            whatever config sits on the host.
        turn_timeout_s: Seconds a turn may run before it is interrupted and
            a ``timeout`` failure is posted to the room; ``None`` leaves turns
            unbounded. Every timeout replaces the room's CLI process (the next
            turn resumes the conversation on a fresh one), which also ends any
            background task that room's CLI was running.
        send_message_dedup_ttl_seconds: Window in which identical
            ``band_send_message`` calls collapse into one post, absorbing CLI
            or MCP transport retries; ``0`` disables it.
        cli: How the Claude CLI process is launched.
        approvals: Chat-based approval of native tool calls; ``None`` leaves
            approvals to ``permission_mode``.
    """

    model: str | None = None
    fallback_model: str | None = None
    retention: RoomRetentionConfig = Field(default_factory=default_claude_retention)
    custom_section: str | None = None
    max_thinking_tokens: PositiveInt | None = None
    effort: EffortLevel | None = None
    permission_mode: ClaudePermissionMode = ClaudePermissionMode.ACCEPT_EDITS
    cwd: DirectoryPath | None = None
    setting_sources: tuple[SettingSource, ...] = ()
    turn_timeout_s: PositiveFloat | None = None
    turn_settle_timeout_s: TurnSettleTimeout = TURN_SETTLE_GRACE_S
    send_message_dedup_ttl_seconds: NonNegativeFloat = DEFAULT_DEDUP_TTL_SECONDS
    cli: ClaudeCLIOptions = Field(default_factory=ClaudeCLIOptions)
    approvals: ClaudeApprovalOptions | None = None

    @field_validator("retention")
    @classmethod
    def _require_safe_retention(
        cls, retention: RoomRetentionConfig
    ) -> RoomRetentionConfig:
        return require_disabled_retention(
            retention,
            reason=(
                "Claude idle retention is unavailable: native idle and background-task "
                "inventories do not account for asynchronous managed hooks; disconnect "
                "can cancel that work."
            ),
        )

    @model_validator(mode="after")
    def _check_approvals_can_decide(self) -> Self:
        if self.approvals is None:
            return self
        if self.permission_mode == ClaudePermissionMode.DONT_ASK:
            raise ValueError(
                f"permission_mode={ClaudePermissionMode.DONT_ASK.value!r} denies tool calls "
                "without consulting approvals; set approvals=None"
            )
        if (
            self.turn_timeout_s is not None
            and self.approvals.wait_timeout_s >= self.turn_timeout_s
        ):
            raise ValueError(
                "approvals.wait_timeout_s must be less than turn_timeout_s, "
                "or the turn times out before the approval does"
            )
        return self
