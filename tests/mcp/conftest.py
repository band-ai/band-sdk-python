"""Pytest configuration for band-mcp tests.

Fixtures from band-testing-python are auto-loaded via pytest entry point.
"""

from __future__ import annotations

import pytest
from band_rest import RestClient


def assert_no_method_name_collisions() -> None:
    """Verify method names are unique within agent and human namespace groups.

    Several tests in this suite map every ``agent_api_*`` namespace onto one
    shared mock (and every ``human_api_*`` namespace onto another) rather
    than spec'ing each namespace separately. If two namespaces in the same
    group ever share a method name, such a test would silently pass with the
    wrong assertion instead of failing loudly.
    """
    try:
        client = RestClient(api_key="dummy", base_url="http://localhost")
    except Exception as exc:
        raise AssertionError(
            f"Could not instantiate RestClient for collision check: {exc}"
        ) from exc

    for prefix in ("agent_api_", "human_api_"):
        method_to_namespace: dict[str, str] = {}
        for attr_name in dir(client):
            if not attr_name.startswith(prefix):
                continue
            obj = getattr(client, attr_name)
            methods = [
                m
                for m in dir(obj)
                if not m.startswith("_") and callable(getattr(obj, m))
            ]
            for method in methods:
                if method in method_to_namespace:
                    raise AssertionError(
                        f"Method name collision: '{method}' exists in both "
                        f"'{method_to_namespace[method]}' and '{attr_name}'. "
                        f"The shared mock strategy in tests/mcp is no longer safe. "
                        f"Split into per-namespace mock objects."
                    )
                method_to_namespace[method] = attr_name


@pytest.fixture(scope="session", autouse=True)
def _check_mock_safety() -> None:
    """Session-scoped guard against mock method-name collisions."""
    assert_no_method_name_collisions()
