"""CLI launch options a host sets on the adapter reach the Claude CLI."""

from __future__ import annotations

from argparse import ArgumentParser
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk.types import (
    PermissionResultAllow,
    ToolPermissionContext,
)

from band.adapters.claude_sdk import (
    BAND_MCP_TOKEN_ENV,
    RESERVED_CLI_FLAGS,
    SDK_OWNED_CLI_FLAGS,
    ClaudeApprovalOptions,
    ClaudeCLIOptions,
    ClaudeSDKAdapterConfig,
)
from band.core.types import Emit
from tests.adapters.claude_sdk.helpers import (
    SEND_MESSAGE_MCP_NAME,
    OpenRoom,
    launch_options,
    sdk_cli_argv,
)
from tests.paths import host_absolute_path


def _emitted_flags(options: ClaudeAgentOptions) -> set[str]:
    """The ``--flags`` a room's owned transport would launch the CLI with."""
    return {
        token.removeprefix("--").partition("=")[0]
        for token in sdk_cli_argv(options)
        if token.startswith("--")
    }


def _permission_prompt_tool(options: ClaudeAgentOptions) -> str | None:
    """Where the launched CLI sends its permission prompts."""
    parser = ArgumentParser(allow_abbrev=False)
    parser.add_argument("--permission-prompt-tool")
    routing, _ = parser.parse_known_args(sdk_cli_argv(options)[1:])
    return routing.permission_prompt_tool


class TestCliOptions:
    def test_permission_prompts_reach_the_callback(self) -> None:
        async def allow(
            tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
        ) -> PermissionResultAllow:
            return PermissionResultAllow()

        options = ClaudeAgentOptions(can_use_tool=allow)

        assert _permission_prompt_tool(options) == "stdio"
        # The client rejects a callback combined with an explicit prompt tool.
        assert options.permission_prompt_tool_name is None

    def test_permission_prompts_are_not_routed_without_a_callback(self) -> None:
        assert _permission_prompt_tool(ClaudeAgentOptions()) is None

    async def test_cli_options_reach_the_cli(
        self, claude_room: OpenRoom, tmp_path: Path
    ) -> None:
        cli = ClaudeCLIOptions(
            cli_path=host_absolute_path("opt", "claude", "bin", "claude"),
            plugin_dirs=(str(tmp_path / "plugin"),),
            add_dirs=(str(tmp_path / "shared"),),
            env={"ANTHROPIC_API_KEY": "per-agent-key"},
            extra_args={"debug-to-stderr": None},
        )
        room = await claude_room(ClaudeSDKAdapterConfig(cli=cli))

        options = await launch_options(room)

        assert options.plugins == [{"type": "local", "path": str(tmp_path / "plugin")}]
        assert options.cli_path == cli.cli_path
        assert options.env == {
            "ANTHROPIC_API_KEY": "per-agent-key",
            BAND_MCP_TOKEN_ENV: room.mcp_backend.auth_token,
        }
        assert options.add_dirs == [str(tmp_path / "shared")]
        assert options.extra_args == {"debug-to-stderr": None}

    async def test_plugins_leave_band_wiring_in_place(
        self, claude_room: OpenRoom, tmp_path: Path
    ) -> None:
        room = await claude_room(
            ClaudeSDKAdapterConfig(cli=ClaudeCLIOptions(plugin_dirs=(str(tmp_path),)))
        )

        options = await launch_options(room)

        assert list(options.mcp_servers) == ["band"]
        assert SEND_MESSAGE_MCP_NAME in options.allowed_tools
        assert options.setting_sources == []

    async def test_sdk_owned_flags_match_what_the_adapter_makes_the_sdk_emit(
        self, claude_room: OpenRoom, tmp_path: Path
    ) -> None:
        room = await claude_room(
            ClaudeSDKAdapterConfig(
                model="sonnet",
                fallback_model="haiku",
                effort="high",
                max_thinking_tokens=1024,
                cwd=tmp_path,
                approvals=ClaudeApprovalOptions(mode="manual"),
                cli=ClaudeCLIOptions(
                    plugin_dirs=(str(tmp_path),), add_dirs=(str(tmp_path),)
                ),
            )
        )

        options = await launch_options(room, session_id="sess-1")

        assert _emitted_flags(options) == SDK_OWNED_CLI_FLAGS

    @pytest.mark.parametrize(
        ("emit", "display"),
        [(Emit.THOUGHTS, "summarized"), (Emit.TOOL_CALLS, None)],
        ids=["thoughts-posted", "thoughts-not-posted"],
    )
    async def test_thinking_text_is_requested_only_when_thoughts_are_posted(
        self, claude_room: OpenRoom, emit: Emit, display: str | None
    ) -> None:
        room = await claude_room(
            ClaudeSDKAdapterConfig(max_thinking_tokens=1024), emit=emit
        )

        options = await launch_options(room)

        assert options.thinking is not None
        assert options.thinking.get("display") == display

    @pytest.mark.parametrize("flag", sorted(RESERVED_CLI_FLAGS))
    def test_extra_args_cannot_replace_adapter_owned_flags(self, flag: str) -> None:
        with pytest.raises(ValueError, match="adapter-owned CLI flags"):
            ClaudeCLIOptions(extra_args={flag: "x"})

    def test_env_cannot_replace_the_band_mcp_token(self) -> None:
        with pytest.raises(ValueError, match=BAND_MCP_TOKEN_ENV):
            ClaudeCLIOptions(env={BAND_MCP_TOKEN_ENV: "x"})

    def test_extra_args_keys_are_bare_flag_names(self) -> None:
        with pytest.raises(ValueError, match="bare flag names"):
            ClaudeCLIOptions(extra_args={"--debug-to-stderr": None})
