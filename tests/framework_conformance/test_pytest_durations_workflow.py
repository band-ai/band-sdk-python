"""Durations rebalance is a weekly bot PR, not extra pull-request CI jobs."""

from __future__ import annotations

from typing import Any

import yaml

from tests.framework_conformance.venv_job_coverage import ci_jobs
from tests.paths import REPO_ROOT
from tests.testdurations import CLEAN_FLAG, DURATIONS_PATH_NAME, PATH_FLAG, STORE_FLAG
from tests.xdistworker import CI_XDIST_FLAGS

WORKFLOW_PATH = REPO_ROOT / ".github/workflows/pytest-durations.yml"


def load_workflow() -> dict[str, Any]:
    return yaml.load(WORKFLOW_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def step_script(job: dict[str, Any], name: str) -> str:
    return next(step["run"] for step in job["steps"] if step.get("name") == name)


def ignored_paths(script: str) -> set[str]:
    return {arg for arg in script.split() if arg.startswith("--ignore=")}


class TestPytestDurationsWorkflow:
    def test_runs_weekly_after_ci_and_on_demand_not_on_pull_requests(self) -> None:
        workflow = load_workflow()
        assert workflow["on"]["schedule"] == [{"cron": "17 4 * * 1"}]
        assert "workflow_dispatch" in workflow["on"]
        assert "pull_request" not in workflow["on"]

    def test_store_uses_in_job_xdist_on_the_unit_suite(self) -> None:
        script = step_script(
            load_workflow()["jobs"]["refresh"], "Store unit-test durations"
        )
        for flag in CI_XDIST_FLAGS:
            assert flag in script
        assert STORE_FLAG in script
        assert CLEAN_FLAG in script
        assert f'{PATH_FLAG}="$DURATIONS_PATH"' in script
        assert "-n0" not in script
        assert "--splits" not in script

    def test_store_runs_the_same_suite_as_the_unit_job(self) -> None:
        store = step_script(
            load_workflow()["jobs"]["refresh"], "Store unit-test durations"
        )
        unit = step_script(ci_jobs()["test"], "Run tests")
        assert ignored_paths(unit)
        assert ignored_paths(store) == ignored_paths(unit)

    def test_bot_opens_a_main_pr_only_when_durations_drift(self) -> None:
        workflow = load_workflow()
        steps = workflow["jobs"]["refresh"]["steps"]
        checkout = next(step for step in steps if step.get("name") == "Checkout main")
        assert checkout["with"]["ref"] == "main"
        pr = next(
            step
            for step in steps
            if step.get("name") == "Open, update, or close the durations PR"
        )
        script = pr["run"]
        assert 'git add -- "$DURATIONS_PATH"' in script
        assert "git diff --cached --quiet" in script
        assert "gh pr create" in script
        assert "--base main" in script
        assert workflow["env"]["DURATIONS_PATH"] == DURATIONS_PATH_NAME
        assert pr["env"]["GH_TOKEN"] == "${{ steps.app-token.outputs.token }}"
