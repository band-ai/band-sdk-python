"""Conformance to the shared versioned recipient cases."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from band.core.exceptions import BandToolError
from band.runtime.participants import (
    NO_ONE_ELSE_ERROR,
    UNKNOWN_SENDER_ERROR,
    everyone_except,
    require_roster,
)

_CASES = json.loads(
    Path(__file__).with_name("recipient-cases.json").read_text(encoding="utf-8")
)["cases"]
_RULE_CASES = [
    case
    for case in _CASES
    if "cap" not in case and case.get("complete", True) and case["roster"] is not None
]
_ERRORS = {
    "empty": (BandToolError, NO_ONE_ELSE_ERROR),
    "identity": (BandToolError, UNKNOWN_SENDER_ERROR),
    "unverified": (ValueError, "Couldn't verify room participants"),
}


class TestEveryoneRule:
    @pytest.mark.parametrize(
        "case",
        [case for case in _RULE_CASES if "ids" in case],
        ids=lambda case: case["name"],
    )
    def test_selects_shared_recipient_ids_in_roster_order(
        self, case: dict[str, Any]
    ) -> None:
        roster = [SimpleNamespace(id=identity) for identity in case["roster"]]
        excluded = [case["caller"]] if "caller" in case else []
        recipients = everyone_except(roster, excluded, sender_id=case["sender"])
        assert [row.id for row in recipients] == case["ids"]

    @pytest.mark.parametrize(
        "case",
        [case for case in _RULE_CASES if "error" in case],
        ids=lambda case: case["name"],
    )
    def test_refuses_shared_invalid_recipient_cases(self, case: dict[str, Any]) -> None:
        roster = [SimpleNamespace(id=identity) for identity in case["roster"]]
        excluded = [case["caller"]] if "caller" in case else []
        error, message = _ERRORS[case["error"]]

        with pytest.raises(error, match=message):
            everyone_except(roster, excluded, sender_id=case["sender"])

    def test_require_roster_checks_rows_by_id(self) -> None:
        rows = [SimpleNamespace(id="one"), SimpleNamespace(id="two")]
        assert require_roster(rows) == rows
