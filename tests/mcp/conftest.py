"""Pytest configuration for band-mcp tests.

Fixtures from band-testing-python are auto-loaded via pytest entry point.
"""

from __future__ import annotations

import pytest

from tests.mcp.humantools import assert_no_method_name_collisions


@pytest.fixture(scope="session", autouse=True)
def _check_mock_safety() -> None:
    """Session-scoped guard against mock method-name collisions."""
    assert_no_method_name_collisions()
