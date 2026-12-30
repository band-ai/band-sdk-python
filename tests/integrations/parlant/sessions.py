"""Isolation for the process-wide Parlant session registry."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from band.integrations.parlant.sessiontools import _session_tools


@contextmanager
def no_bound_sessions() -> Iterator[None]:
    """Start and end with no Parlant session bound to a room."""
    _session_tools.clear()
    try:
        yield
    finally:
        _session_tools.clear()
