"""Local environment for the Devin CLI peer."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def cli_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USER", "example")
