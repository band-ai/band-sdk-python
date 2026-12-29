"""Contact events: how an agent chooses to handle them, and the tools to do so."""

from __future__ import annotations

from band.runtime.contacts.config import ContactEventConfig as ContactEventConfig
from band.runtime.contacts.config import ContactEventStrategy as ContactEventStrategy
from band.runtime.contacts.tools import ContactTools as ContactTools

__all__ = [
    "ContactEventConfig",
    "ContactEventStrategy",
    "ContactTools",
]
