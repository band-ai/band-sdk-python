"""Claude subprocess construction, including permission prompt routing."""

from __future__ import annotations

from dataclasses import replace

from claude_agent_sdk import ClaudeAgentOptions, Transport
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport


def create_transport(options: ClaudeAgentOptions) -> Transport:
    """Build the CLI transport, sending permission prompts to ``can_use_tool``.

    The client routes prompts over stdio only for a transport it builds itself.
    It still validates the original options when it connects.
    """
    if options.can_use_tool is not None:
        options = replace(options, permission_prompt_tool_name="stdio")
    return SubprocessCLITransport(prompt="", options=options)
