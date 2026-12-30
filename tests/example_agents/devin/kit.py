"""Load the standalone Devin examples by path."""

from __future__ import annotations

from band.integrations.acp.client_runtime import ACPRuntime
from tests.integrations.acp.acp_toolkit.agent import FakeACPAgent
from tests.integrations.acp.acp_toolkit.harness import spawn_in_process
from tests.loaders import load_script_module
from tests.paths import EXAMPLES_ROOT

example = EXAMPLES_ROOT / "devin"
runner = load_script_module(example / "run.py", "devin_run")
server = load_script_module(example / "server.py", "devin_server")


def runtime_for(reviewer: FakeACPAgent) -> ACPRuntime:
    return ACPRuntime(command=["example"], spawn_process=spawn_in_process(reviewer))
