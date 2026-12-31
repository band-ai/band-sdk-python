"""Conftests are pytest's to load: tests share helpers through plain modules."""

from __future__ import annotations

import ast
from collections.abc import Iterator

import pytest

from tests.paths import REPO_ROOT

HOOK_PREFIX = "pytest_"


def conftest_helpers(source: str) -> Iterator[str]:
    """Names ``source`` imports from a conftest; a hook under test is not a helper."""
    for node in ast.walk(ast.parse(source)):
        match node:
            case ast.ImportFrom(module=str(module), names=names) if (
                module.split(".")[-1] == "conftest"
            ):
                yield from (
                    alias.name
                    for alias in names
                    if not alias.name.startswith(HOOK_PREFIX)
                )
            case ast.ImportFrom(names=names) | ast.Import(names=names):
                yield from (
                    alias.name
                    for alias in names
                    if alias.name.split(".")[-1] == "conftest"
                )


class TestConftestImports:
    def test_no_module_imports_a_helper_from_a_conftest(self) -> None:
        offenders = {
            str(path.relative_to(REPO_ROOT)): helpers
            for path in (REPO_ROOT / "tests").rglob("*.py")
            if (helpers := list(conftest_helpers(path.read_text(encoding="utf-8"))))
        }
        assert offenders == {}, (
            "move these into a plain module (the package's kit, or tests/support/)"
        )

    @pytest.mark.parametrize(
        ("source", "helpers"),
        [
            ("from tests.conftest import make_event", ["make_event"]),
            ("from .conftest import Peer", ["Peer"]),
            ("from tests.runtime import conftest", ["conftest"]),
            ("import tests.conftest", ["tests.conftest"]),
            ("from tests.e2e.baseline.conftest import pytest_configure", []),
            ("from tests.support.events import make_message_event", []),
        ],
    )
    def test_every_import_form_is_recognised(
        self, source: str, helpers: list[str]
    ) -> None:
        assert list(conftest_helpers(source)) == helpers
