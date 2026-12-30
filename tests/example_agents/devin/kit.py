"""Load the standalone Devin examples by path."""

from __future__ import annotations

from tests.loaders import load_script_module
from tests.paths import EXAMPLES_ROOT

example = EXAMPLES_ROOT / "devin"
runner = load_script_module(example / "run.py", "devin_run")
server = load_script_module(example / "server.py", "devin_server")
