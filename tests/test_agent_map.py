"""The guides agents navigate by must name only what exists."""

from __future__ import annotations

import re

import pytest

from tests.paths import REPO_ROOT, SRC_ROOT

GUIDES = {
    guide: (REPO_ROOT / guide).read_text(encoding="utf-8")
    for guide in (
        "AGENTS.md",
        "ARCHITECTURE.md",
        "tests/AGENTS.md",
        "examples/AGENTS.md",
    )
}
# Backticked paths from the repository root; placeholders and globs are not paths.
REPO_PATH = re.compile(
    r"`((?:src|tests|packages|docker|examples|\.github|\.claude)/[\w./-]+)`"
)
# The path of a relative link; web links and same-page anchors have none.
RELATIVE_LINK = re.compile(r"\]\((?!https?:)([^)#\s]+)")
# One tree line may name several siblings: ``├── bridge/, release/  # ...``.
TREE_LINE = re.compile(r"^[├└]── ([^#\n]+)", re.MULTILINE)
SRC_TREE = "src/band/"
TESTS_TREE = "tests/"


def tree_entries(root: str) -> set[str]:
    """The top-level entries of the fenced tree that starts at ``root``."""
    tree = GUIDES["AGENTS.md"].split(f"```\n{root}", 1)[1].split("```", 1)[0]
    return {
        entry.strip().rstrip("/")
        for line in TREE_LINE.findall(tree)
        for entry in line.split(",")
    }


def named_paths() -> set[str]:
    """Every repository path the guides name, in prose or trees."""
    in_trees = {
        root + entry for root in (SRC_TREE, TESTS_TREE) for entry in tree_entries(root)
    }
    in_prose = {path for text in GUIDES.values() for path in REPO_PATH.findall(text)}
    return in_prose | in_trees


def relative_links() -> set[tuple[str, str]]:
    """Each guide with a path it links to, relative to that guide."""
    return {
        (guide, target)
        for guide, text in GUIDES.items()
        for target in RELATIVE_LINK.findall(text)
    }


class TestAgentMap:
    @pytest.mark.parametrize("path", sorted(named_paths()))
    def test_a_named_path_exists(self, path: str) -> None:
        assert (REPO_ROOT / path).exists()

    @pytest.mark.parametrize(("guide", "target"), sorted(relative_links()))
    def test_a_link_resolves_from_its_guide(self, guide: str, target: str) -> None:
        assert ((REPO_ROOT / guide).parent / target).exists()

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
