"""Only confirmed turns launch the CLI, resuming in the same workspace."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from tests.example_agents.devin.kit import runner

# The child records the prompt and whether Devin was asked to resume.
CLI = (
    sys.executable,
    "-c",
    """
import sys
with open("turns", "a") as stream:
    stream.write(f"{sys.argv[-1]} {'--continue' in sys.argv}\\n")
sys.stdout.write("sent")
""",
)


@pytest.mark.usefixtures("cli_environment")
class TestCli:
    @pytest.mark.asyncio
    async def test_only_confirmed_followup_resumes(self, tmp_path: Path) -> None:
        with (
            create_pipe_input() as keys,
            create_app_session(input=keys, output=DummyOutput()),
        ):
            keys.send_text("y\r")
            assert await runner.devin(tmp_path, "draft", command=CLI) == "sent"
            keys.send_text("\r")
            with pytest.raises(SystemExit, match="Stopped"):
                await runner.devin(tmp_path, "declined", followup=True, command=CLI)
            keys.send_text("y\r")
            await runner.devin(tmp_path, "revision", followup=True, command=CLI)
        assert (tmp_path / "turns").read_text().splitlines() == [
            "draft False",
            "revision True",
        ]

    @pytest.mark.asyncio
    async def test_interrupt_stops_before_launch(self, tmp_path: Path) -> None:
        with (
            create_pipe_input() as keys,
            create_app_session(input=keys, output=DummyOutput()),
        ):
            keys.send_text("\x03")
            with pytest.raises(SystemExit, match="Stopped"):
                await runner.devin(tmp_path, "cancelled", command=CLI)
        assert not (tmp_path / "turns").exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "child",
        ["pass", "import sys; sys.stdout.write('partial'); sys.exit(1)"],
        ids=["empty", "failed"],
    )
    async def test_incomplete_output_cannot_become_a_draft(
        self, tmp_path: Path, child: str
    ) -> None:
        with (
            create_pipe_input() as keys,
            create_app_session(input=keys, output=DummyOutput()),
        ):
            keys.send_text("y\r")
            with pytest.raises(RuntimeError, match="did not complete"):
                await runner.devin(
                    tmp_path, "draft", command=(sys.executable, "-c", child)
                )
