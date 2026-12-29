"""The CLI children a Claude session manager launches."""

from __future__ import annotations

from dataclasses import dataclass, field

from band.integrations.claude_sdk.session_manager import ClaudeSessionManager
from tests.adapters.claude_sdk.process import WorkspaceProcess


@dataclass
class Launches:
    """The real CLI children a manager started, each failing its startup."""

    manager: ClaudeSessionManager
    children: list[WorkspaceProcess] = field(default_factory=list)
    # Whether each child launched from now on refuses every close.
    refuse_close: bool = False
