"""OMP's approval form is told apart from every other elicitation form."""

from __future__ import annotations

import pytest

from band.integrations.omp import (
    OMP_FORM_APPROVE,
    OMP_FORM_DENY,
    OMP_SESSION_APPROVAL_SUFFIX,
    is_omp_approve_deny_form,
)


class TestOmpApprovalForm:
    @pytest.mark.parametrize(
        ("choices", "is_approval"),
        [
            ([OMP_FORM_APPROVE, OMP_FORM_DENY], True),
            (
                [
                    OMP_FORM_APPROVE,
                    f"Approve write{OMP_SESSION_APPROVAL_SUFFIX}",
                    OMP_FORM_DENY,
                ],
                True,
            ),
            (
                [
                    OMP_FORM_APPROVE,
                    f"Always{OMP_SESSION_APPROVAL_SUFFIX}",
                    OMP_FORM_DENY,
                ],
                False,
            ),
            (
                [
                    f"Approve write{OMP_SESSION_APPROVAL_SUFFIX}",
                    OMP_FORM_APPROVE,
                    OMP_FORM_DENY,
                ],
                False,
            ),
            ([OMP_FORM_APPROVE, "Revise", OMP_FORM_DENY], False),
            ([OMP_FORM_APPROVE, 1, OMP_FORM_DENY], False),
            (["Yes", "No"], False),
            (None, False),
        ],
        ids=[
            "per-call",
            "session-offered",
            "other-session-choice",
            "session-choice-first",
            "unknown-extra",
            "not-text",
            "unrelated",
            "no-enum",
        ],
    )
    def test_only_approval_choices_are_recognized(
        self, choices: list[object] | None, is_approval: bool
    ) -> None:
        schema = {
            "type": "object",
            "properties": {"choice": {"type": "string", "enum": choices}},
            "required": ["choice"],
        }

        assert is_omp_approve_deny_form(schema) is is_approval
