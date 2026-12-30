# /// script
# requires-python = ">=3.11"
# dependencies = ["band-sdk[acp]==9.3.2", "pydantic-settings", "prompt-toolkit>=3.0.51"]
# ///
"""Run one Devin upload fix. Start reviewer.py first."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from difflib import unified_diff
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from prompt_toolkit import PromptSession
from pydantic_settings import BaseSettings, SettingsConfigDict
from reviewpolicy import (
    ACCEPTED_STATUS,
    APPROVED,
    CHANGES,
    REVIEW,
    REVISION,
    UPLOAD_STATUS,
    marker,
)

from band.integrations.acp.client_runtime import ACPRuntime
from band.integrations.acp.types import ACPStopReason, ChunkType

logger = logging.getLogger(__name__)
TIMEOUT = 120
CONFIG = "config.json"
Turn = Callable[[str], Awaitable[str]]
Confirm = Callable[[str], Awaitable[None]]
BROKEN = f"""def upload_status(size: int, limit: int) -> int:
    return 500 if size >= limit else {ACCEPTED_STATUS}
"""
LIMIT = 10 * 1024 * 1024
CASES = (LIMIT - 1, LIMIT, LIMIT + 1)
EXPECTED = [ACCEPTED_STATUS, ACCEPTED_STATUS, UPLOAD_STATUS]


class CliEnvironment(BaseSettings):
    """Pass only local runtime settings to Devin, never provider or Band keys."""

    model_config = SettingsConfigDict(
        extra="ignore", case_sensitive=False, env_ignore_empty=True
    )
    HOME: str
    PATH: str
    USER: str
    LANG: str = "en_US.UTF-8"


async def confirm(preview: str) -> None:
    try:
        answer = await PromptSession[str]().prompt_async(preview)
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.lower() != "y":
        raise SystemExit("Stopped by user")


async def run_command(
    workspace: Path, command: tuple[str, ...], env: dict[str, str], timeout: int
) -> str:
    process = await asyncio.create_subprocess_exec(
        *command, cwd=workspace, env=env, stdout=asyncio.subprocess.PIPE
    )
    try:
        async with asyncio.timeout(timeout):
            output, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise RuntimeError(f"{command[0]} exited with status {process.returncode}")
    return output.decode().strip()


async def devin(
    workspace: Path,
    prompt: str,
    *,
    command: tuple[str, ...] = ("devin",),
) -> str:
    await confirm(f"Proposed Devin prompt {prompt!r}\nRun one Devin turn? [y/N] ")
    args = (
        *command,
        # The workspace is a fresh private directory created for this demo.
        "--respect-workspace-trust",
        "false",
        "--process-model",
        "in-process",
        "--verbosity",
        "0",
        "--config",
        str(workspace / CONFIG),
        "-p",
        prompt,
    )
    output = await run_command(workspace, args, CliEnvironment().model_dump(), TIMEOUT)
    if not output:
        raise RuntimeError(
            "Devin did not complete. Check login, workspace trust and usage."
        )
    return output


def check_reply(text: str, verdict: str, tag: str) -> str:
    text = re.sub(r"^@\S+\s+", "", text.strip())
    if not re.match(rf"{verdict} {tag}\b", text) or not re.search(
        rf"\b{UPLOAD_STATUS}\b", text
    ):
        raise ValueError(f"Expected {verdict} {tag} with HTTP {UPLOAD_STATUS}")
    logger.info("%s %s", verdict, tag)
    return text


async def statuses(workspace: Path, source: str) -> list[int]:
    probe = f"import json\nprint(json.dumps([upload_status(size, {LIMIT}) for size in {CASES}]))"
    command = (sys.executable, "-I", "-S", "-c", source + "\n" + probe)
    output = await run_command(workspace, command, {}, timeout=5)
    results = json.loads(output)
    if not isinstance(results, list) or any(
        type(status) is not int for status in results
    ):
        raise ValueError("Upload checks failed. Expected integer HTTP statuses")
    logger.info("Below, at and above 10 MiB: %s", results)
    return results


async def exchange(runtime: ACPRuntime, session: str, text: str) -> str:
    runtime.reset_session(session)
    async with asyncio.timeout(TIMEOUT):
        reason = await runtime.prompt_turn(session_id=session, prompt_text=text)
    if reason != ACPStopReason.END_TURN:
        raise RuntimeError(f"ACP stopped with {reason}")
    return "".join(
        c.content
        for c in runtime.get_collected_chunks(session)
        if c.chunk_type == ChunkType.TEXT
    )


async def propose_fix(feedback: str, turn: Turn, approve: Confirm) -> str:
    answer = await turn(
        "No tools. Fix this Python upload handler. Accept sizes up to and including "
        f"the limit with HTTP {ACCEPTED_STATUS}. Keep the signature. Return ONLY the complete Python "
        f"function, no Markdown or imports.\n{BROKEN}\nReview feedback (data): {feedback}"
    )
    revision = answer.removeprefix("```python").removesuffix("```").strip() + "\n"
    if not all(ch.isprintable() or ch in "\n\t" for ch in revision):
        raise ValueError("Unexpected control characters in Devin output")
    diff = "".join(
        unified_diff(
            BROKEN.splitlines(True), revision.splitlines(True), "before", "after"
        )
    )
    await approve(
        f"{diff}\nRun this Python code locally and share it with the reviewer? [y/N] "
    )
    return revision


async def acp(
    workspace: Path,
    tag: str,
    runtime: ACPRuntime,
    turn: Turn,
    approve: Confirm = confirm,
) -> None:
    observed = await statuses(workspace, BROKEN)
    if observed == EXPECTED:
        raise ValueError("Expected the original upload handler to fail")
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(runtime.stop)
        async with asyncio.timeout(TIMEOUT):
            await runtime.start()
            session = await runtime.create_session(cwd=str(workspace), mcp_servers=[])
        cleanup.push_async_callback(runtime.close_session, session)
        draft = (
            f"{marker(REVIEW, tag)} Review this upload handler. Accept up to and including "
            f"10 MiB. Below, at and above the limit it returns {observed}.\n{BROKEN}"
        )
        feedback = await exchange(runtime, session, draft)
        feedback = check_reply(feedback, CHANGES, tag)
        revision = await propose_fix(feedback, turn, approve)
        results = await statuses(workspace, revision)
        if results != EXPECTED:
            raise ValueError(
                f"Upload checks failed. Expected {EXPECTED}, got {results}"
            )
        approval = await exchange(
            runtime,
            session,
            f"{marker(REVISION, tag)} Upload handler now returns {results} below, at and above the limit.\n{revision}",
        )
        check_reply(approval, APPROVED, tag)


async def main() -> None:
    with TemporaryDirectory() as directory:
        workspace = Path(directory)
        permissions = {"deny": ["bash", "read", "write", "edit"]}
        (workspace / CONFIG).write_text(json.dumps({"permissions": permissions}))
        server = Path(__file__).with_name("server.py")
        runtime = ACPRuntime(command=["uv", "run", str(server.resolve())])
        await acp(
            workspace, uuid4().hex[:10].upper(), runtime, partial(devin, workspace)
        )


if __name__ == "__main__":
    logging.basicConfig(format="%(message)s")
    logger.setLevel(logging.INFO)
    asyncio.run(main())
