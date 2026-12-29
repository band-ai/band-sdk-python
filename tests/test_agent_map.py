"""The guides agents navigate by must name only what exists."""

from __future__ import annotations

import re

import pytest

from tests.paths import REPO_ROOT, SRC_ROOT

GUIDES = "\n".join(
    (REPO_ROOT / guide).read_text(encoding="utf-8")
    for guide in (
        "AGENTS.md",
        "ARCHITECTURE.md",
        "tests/AGENTS.md",
        "examples/AGENTS.md",
    )
)
# Backticked paths from the repository root; placeholders and globs are not paths.
REPO_PATH = re.compile(
    r"`((?:src|tests|packages|docker|examples|\.github|\.claude)/[\w./-]+)`"
)
# A nested guide reaches the skills through ``../``.
SKILL_LINK = re.compile(r"\]\((?:\.\./)?(\.claude/[^)#]+)")
# One tree line may name several siblings: ``├── bridge/, release/  # ...``.
TREE_LINE = re.compile(r"^[├└]── ([^#\n]+)", re.MULTILINE)
SRC_TREE = "src/band/"
TESTS_TREE = "tests/"


def tree_entries(root: str) -> set[str]:
    """The top-level entries of the fenced tree that starts at ``root``."""
    tree = GUIDES.split(f"```\n{root}", 1)[1].split("```", 1)[0]
    return {
        entry.strip().rstrip("/")
        for line in TREE_LINE.findall(tree)
        for entry in line.split(",")
    }


def named_paths() -> set[str]:
    """Every repository path the map names, in prose, links or trees."""
    in_trees = {
        root + entry for root in (SRC_TREE, TESTS_TREE) for entry in tree_entries(root)
    }
    return {*REPO_PATH.findall(GUIDES), *SKILL_LINK.findall(GUIDES), *in_trees}


class TestAgentMap:
    @pytest.mark.parametrize("path", sorted(named_paths()))
    def test_a_named_path_exists(self, path: str) -> None:
        assert (REPO_ROOT / path).exists()

    @pytest.mark.parametrize(
        ("root", "package"),
        [
            (root, init.parent.name)
            for root, directory in (
                (SRC_TREE, SRC_ROOT),
                (TESTS_TREE, REPO_ROOT / "tests"),
            )
            for init in sorted(directory.glob("*/__init__.py"))
        ],
    )
    def test_a_tree_lists_every_package(self, root: str, package: str) -> None:
        assert package in tree_entries(root)
