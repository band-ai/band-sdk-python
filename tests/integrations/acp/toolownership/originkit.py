"""An ACP adapter with a scripted provider origin check."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from band.integrations.acp.client_adapter import ACPClientAdapter
from band.integrations.acp.client_types import ToolOrigin
from tests.integrations.acp.acp_toolkit import fake_agent_config


class CheckedAdapter(ACPClientAdapter):
    """An adapter whose origin check is scripted and records what it saw."""

    def __init__(self, check: Callable[[ToolOrigin], Any]) -> None:
        super().__init__(fake_agent_config(inject_band_tools=True))
        self.check = check
        self.seen: list[ToolOrigin] = []

    def _accept_tool_origin(self, origin: ToolOrigin) -> bool:
        self.seen.append(origin)
        return self.check(origin)
