"""Validate the outer watchdog when a slow scenario chooses a longer deadline."""

from __future__ import annotations

from tests.e2e.baseline.timeouts import slow_turn_budget
from tests.toolkit.timeouts import TIMEOUT_BACKSTOP_MARGIN_S, backstop_timeout


class TestSlowTurnBudget:
    def test_backstop_allows_both_barriers_with_a_configured_longer_deadline(
        self,
    ) -> None:
        turn_budget_s = 450
        barriers = 2

        budget = slow_turn_budget(
            turn_budget_s, barriers=barriers, deadline_s=turn_budget_s
        )

        assert budget.deadline_s == turn_budget_s
        assert backstop_timeout(turn_budget_s, extra_s=budget.extra_s) == (
            barriers * turn_budget_s + TIMEOUT_BACKSTOP_MARGIN_S
        )
