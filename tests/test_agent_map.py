"""``AGENTS.md`` is the map agents navigate by, so what it names must exist."""

from __future__ import annotations

import re

import pytest

from tests.paths import REPO_ROOT, SRC_ROOT

AGENTS_MD = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
# Backticked paths from the repository root; placeholders and globs are not paths.
REPO_PATH = re.compile(
    r"`((?:src|tests|packages|docker|examples|\.github|\.claude)/[\w./-]+)`"
)
TREE_ENTRY = re.compile(r"^├── ([\w.]+)|^└── ([\w.]+)", re.MULTILINE)


class TestAgentMap:
    @pytest.mark.parametrize("path", sorted(set(REPO_PATH.findall(AGENTS_MD))))
    def test_a_named_path_exists(self, path: str) -> None:
        assert (REPO_ROOT / path).exists()

    def test_the_source_tree_lists_every_package(self) -> None:
        tree = AGENTS_MD.split("src/band/  ", 1)[1].split("```", 1)[0]
        listed = {first or last for first, last in TREE_ENTRY.findall(tree)}
        packages = {init.parent.name for init in SRC_ROOT.glob("*/__init__.py")}
        assert packages <= listed
