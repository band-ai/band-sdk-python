"""Doubles for the Fern REST client and its models."""

from __future__ import annotations

from functools import cache
from unittest.mock import MagicMock

from band.client.rest import AsyncRestClient


def make_participant_mock(
    participant_id: str,
    name: str,
    type: str,
    handle: str | None = None,
    description: str | None = None,
) -> MagicMock:
    """A mock REST participant/peer model: attribute access + ``model_dump()``.

    One field list drives both access styles, so the mock cannot drift into a
    shape a real Fern model never has. ``mock.name`` must be assigned after
    construction — passing ``name=`` to ``MagicMock()`` sets the mock's
    identity, not its ``.name`` attribute.
    """
    fields = {
        "id": participant_id,
        "name": name,
        "type": type,
        "handle": handle,
        "description": description,
    }
    mock = MagicMock(**{k: v for k, v in fields.items() if k != "name"})
    mock.name = name
    mock.model_dump.return_value = dict(fields)
    return mock


@cache
def agent_api_namespace_classes() -> dict[str, type]:
    """The Fern client's agent-side namespace classes, keyed by attribute name.

    The namespaces are lazy properties, so the classes are harvested from a
    throwaway client instance (constructing one performs no I/O).
    """
    harvest = AsyncRestClient(api_key="spec-harvest", base_url="http://localhost:0")
    return {
        name: type(getattr(harvest, name))
        for name in dir(type(harvest))
        if name.startswith("agent_api_")
    }
