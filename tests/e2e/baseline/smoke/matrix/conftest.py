"""Fixtures for live adapter matrix scenarios."""

from __future__ import annotations

import logging

import pytest


@pytest.fixture
def turn_diagnostics(caplog: pytest.LogCaptureFixture) -> None:
    """Keep boundary observations in pytest's existing failure report."""
    for name in ("band.runtime.execution", "band.adapters.pydantic_ai"):
        caplog.set_level(logging.DEBUG, logger=name)
