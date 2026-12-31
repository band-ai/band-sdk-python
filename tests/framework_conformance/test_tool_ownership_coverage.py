"""No exported adapter ships without proof that delayed tool calls stay owned."""

from __future__ import annotations

import pytest

import band.adapters
from tests.framework_conformance.toolownership import (
    EXEMPT,
    OWNERSHIP_TESTS,
    classification_errors,
    names_a_test,
)
from tests.paths import REPO_ROOT

EXPORTED = {name for name in band.adapters.__all__ if name.endswith("Adapter")}
NODE_IDS = sorted({node for nodes in OWNERSHIP_TESTS.values() for node in nodes})


class TestToolOwnershipCoverage:
    def test_every_export_is_classified_exactly_once(self) -> None:
        assert classification_errors(EXPORTED) == set()

    @pytest.mark.parametrize(
        ("exported", "exempt", "error"),
        [
            (EXPORTED | {"NewAdapter"}, EXEMPT, "NewAdapter: not classified"),
            (EXPORTED, {**EXEMPT, "GoneAdapter": "x"}, "GoneAdapter: not exported"),
            (EXPORTED, {**EXEMPT, "OmpAdapter": "x"}, "OmpAdapter: classified twice"),
        ],
        ids=["omitted-export", "stale-exemption", "exempt-and-owned"],
    )
    def test_a_misclassified_adapter_is_named(
        self, exported: set[str], exempt: dict[str, str], error: str
    ) -> None:
        assert classification_errors(exported, exempt=exempt) == {error}

    @pytest.mark.parametrize("node_id", NODE_IDS)
    def test_the_named_proof_exists(self, node_id: str) -> None:
        assert names_a_test(node_id, REPO_ROOT)

    def test_a_missing_proof_is_noticed(self) -> None:
        path = NODE_IDS[0].split("::")[0]

        assert not names_a_test(f"{path}::TestGone::test_gone", REPO_ROOT)
        assert not names_a_test("tests/gone.py::TestGone", REPO_ROOT)
