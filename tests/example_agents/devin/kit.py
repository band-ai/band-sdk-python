"""Load the standalone Devin examples by path."""

from __future__ import annotations

from band.client.rest import ChatMessage
from tests.loaders import load_script_module
from tests.paths import EXAMPLES_ROOT

example = EXAMPLES_ROOT / "devin"
runner = load_script_module(example / "run.py", "devin_run")
server = load_script_module(example / "acp" / "server.py", "devin_server")


def history(*rows: tuple[str, str, str]) -> list[ChatMessage]:
    return [
        ChatMessage(
            id=str(index),
            sender_id=sender,
            sender_type="Agent",
            message_type=kind,
            content=content,
        )
        for index, (sender, kind, content) in enumerate(rows)
    ]
