"""How the Claude CLI is launched: its flags, settings and isolation."""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Self

from pydantic import (
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from band.core.adapterconfig import BaseAdapterConfig
from band.workspaces import is_host_absolute

try:
    from claude_agent_sdk.types import SdkPluginConfig  # type: ignore[import-not-found]
except ImportError:
    pass  # ClaudeSDKAdapter reports the missing extra

logger = logging.getLogger(__name__)

# Flags the SDK emits from the options the adapter builds (pinned against the
# SDK's real command by test_cli_options.py).
SDK_OWNED_CLI_FLAGS: frozenset[str] = frozenset(
    {
        "add-dir",
        "allowedTools",
        "append-system-prompt",
        "effort",
        "fallback-model",
        "input-format",
        "max-thinking-tokens",
        "mcp-config",
        "model",
        "output-format",
        "permission-mode",
        "permission-prompt-tool",
        "plugin-dir",
        "resume",
        "setting-sources",
        "settings",
        "thinking-display",
        "verbose",
    }
)

# Flags the adapter never sets that would still unhook the Band tools, bypass
# its permission gating or host-config isolation, or break per-room sessions.
BAND_UNSAFE_CLI_FLAGS: frozenset[str] = frozenset(
    {
        "allowed-tools",
        "disallowedTools",
        "disallowed-tools",
        "tools",
        "strict-mcp-config",
        "system-prompt",
        "system-prompt-file",
        "agents",
        "bare",
        "dangerously-skip-permissions",
        "allow-dangerously-skip-permissions",
        "continue",
        "fork-session",
        "session-id",
        "print",
    }
)

RESERVED_CLI_FLAGS: frozenset[str] = SDK_OWNED_CLI_FLAGS | BAND_UNSAFE_CLI_FLAGS

# The CLI expands ``${VAR}`` in MCP header values from its own environment, so
# the Band MCP server's token travels there, not in the argv others can read.
BAND_MCP_TOKEN_ENV = "BAND_MCP_TOKEN"

BAND_MCP_TOKEN_REF = f"${{{BAND_MCP_TOKEN_ENV}}}"

# Flag settings every launch carries over any host settings: the host's other
# Claude sessions cannot prompt the agent, and claude.ai connectors, which come
# from the login rather than a setting source, stay off.
ISOLATION_SETTINGS: Mapping[str, object] = MappingProxyType(
    {"crossSessionInbound": "refuse", "disableClaudeAiConnectors": True}
)

ISOLATION_OVERRIDE_WARNING = (
    "Claude settings keys %s are enforced by the adapter; the host's values are ignored"
)

LAUNCH_FILE_MISSING_WARNING = "Claude launch settings file %s was removed; rewriting it"


class SettingsRejection(StrEnum):
    """Why host Claude settings or env are refused; messages lead with the source."""

    UNREADABLE = "cannot be read"
    NOT_UTF8 = "is not UTF-8 text"
    NOT_JSON = "is not valid JSON"
    NOT_OBJECT = "must be a JSON object"
    BAND_TOKEN = (
        f"may not set {BAND_MCP_TOKEN_ENV}, which carries the Band MCP server's token"
    )
    NOT_INLINE_OR_ABSOLUTE = "must be inline JSON or an absolute file path"


def _reject_band_mcp_token(env: Mapping[str, object], where: str) -> None:
    if BAND_MCP_TOKEN_ENV in env:
        raise ValueError(f"{where} {SettingsRejection.BAND_TOKEN}")


def _finite_number(text: str) -> float:
    """Parse a JSON number that writes back as JSON; ``1e400`` overflows to
    ``inf``, which ``json.dumps`` writes as the non-JSON ``Infinity``."""
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"non-finite number {text}")
    return number


def _is_inline_json(settings: str) -> bool:
    return settings.lstrip().startswith("{")


def _settings_object(text: str, source: str) -> dict[str, Any]:
    """Parse ``text`` as the JSON object Claude settings must be, rejecting
    what the CLI's own parser rejects."""
    try:
        value = json.loads(
            text, parse_constant=_finite_number, parse_float=_finite_number
        )
    except ValueError as error:
        raise ValueError(f"{source} {SettingsRejection.NOT_JSON}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"{source} {SettingsRejection.NOT_OBJECT}")
    if isinstance(env := value.get("env"), dict):
        _reject_band_mcp_token(env, f"{source} env")
    return value


def _read_settings_file(path: str) -> dict[str, Any]:
    source = f"Claude settings file {path}"
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(
            f"{source} {SettingsRejection.UNREADABLE}: {error.strerror}"
        ) from error
    except UnicodeDecodeError as error:
        raise ValueError(f"{source} {SettingsRejection.NOT_UTF8}") from error
    return _settings_object(text, source)


def _flag_settings(host: Mapping[str, Any]) -> str:
    """The CLI's ``--settings`` JSON: host settings under the isolation keys."""
    if overridden := sorted(
        key
        for key, value in ISOLATION_SETTINGS.items()
        if key in host and host[key] != value
    ):
        logger.warning(ISOLATION_OVERRIDE_WARNING, overridden)
    return json.dumps({**host, **ISOLATION_SETTINGS})


class LaunchSettings:
    """The ``--settings`` value every CLI launch of one adapter start reads.

    Isolation alone holds no secrets and travels inline. Host settings may, so
    they go to a file only this user can read, kept off argv where ``ps``
    shows it. A launch rewrites the file if it is gone, because a temp-dir
    cleaner can remove it under a long-running agent.
    """

    def __init__(self, host: Mapping[str, Any]) -> None:
        self._json = _flag_settings(host)
        self._private = bool(host)
        self._file: Path | None = None

    def for_launch(self) -> str:
        if not self._private:
            return self._json
        if self._file is not None and not self._file.exists():
            logger.warning(LAUNCH_FILE_MISSING_WARNING, self._file)
            self._file = None
        if self._file is None:
            self._file = self._write()
        return str(self._file)

    def remove(self) -> None:
        if self._file is not None:
            self._file.unlink(missing_ok=True)
            self._file = None

    def _write(self) -> Path:
        descriptor, name = tempfile.mkstemp(
            prefix="band-claude-settings-", suffix=".json"
        )
        path = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                file.write(self._json)
        except BaseException:
            # A partial file holds part of the host's secrets and is untracked.
            path.unlink(missing_ok=True)
            raise
        return path


class ClaudeCLIOptions(BaseAdapterConfig):
    """How the Claude CLI process is launched; never how Band is wired into it.

    Attributes:
        cli_path: ``claude`` executable to launch instead of the one bundled
            with ``claude-agent-sdk``.
        plugin_dirs: Local Claude Code plugin folders to load; their skills
            load without changing ``cwd`` or ``setting_sources``.
        add_dirs: Additional directories Claude may access (``--add-dir``).
        env: Extra environment variables for the CLI process only; the host's
            ``os.environ`` is left untouched. ``BAND_MCP_TOKEN`` is reserved
            for the Band MCP server's token.
        extra_args: Additional CLI flags by bare name, ``{"flag": "value"}``
            or ``{"flag": None}`` for a bare flag. Flags in
            ``RESERVED_CLI_FLAGS`` are rejected.
        settings: Host Claude settings, as inline JSON or an absolute
            settings file path. The adapter layers them under
            ``ISOLATION_SETTINGS``, whose keys always win, into the CLI's
            single ``--settings`` value (see ``LaunchSettings``). A file is
            read when the adapter starts, so edits apply on the next start,
            and a missing or malformed file fails that start. Like ``env``,
            their ``env`` may not set ``BAND_MCP_TOKEN``. They must also
            satisfy Claude Code's settings schema, which this SDK does not
            check: the CLI skips a ``--settings`` value it cannot load as a
            whole, isolation keys included, and under the SDK it reports
            nothing. Selecting settings does not open user
            or project setting sources. The contents are trusted operator
            configuration: permission rules, hooks and plugins inside keep
            Claude Code's own precedence, which this SDK does not validate.
    """

    cli_path: str | None = None
    plugin_dirs: tuple[str, ...] = ()
    add_dirs: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    extra_args: dict[str, str | None] = Field(default_factory=dict)
    settings: str | None = None
    _inline_settings: dict[str, Any] | None = PrivateAttr(default=None)

    @field_validator("extra_args")
    @classmethod
    def _reject_unsafe_flags(
        cls, extra_args: dict[str, str | None]
    ) -> dict[str, str | None]:
        if dashed := sorted(flag for flag in extra_args if flag.startswith("-")):
            raise ValueError(f"extra_args keys are bare flag names: {dashed}")
        if reserved := sorted(RESERVED_CLI_FLAGS.intersection(extra_args)):
            raise ValueError(
                f"extra_args may not set adapter-owned CLI flags: {reserved}"
            )
        return extra_args

    @field_validator("env")
    @classmethod
    def _reject_reserved_env(cls, env: dict[str, str]) -> dict[str, str]:
        _reject_band_mcp_token(env, "env")
        return env

    @model_validator(mode="after")
    def _check_settings(self) -> Self:
        match self.settings:
            case str(inline) if _is_inline_json(inline):
                self._inline_settings = _settings_object(
                    inline, "inline Claude settings"
                )
            case str(path) if not is_host_absolute(path):
                raise ValueError(f"settings {SettingsRejection.NOT_INLINE_OR_ABSOLUTE}")
        return self

    def host_settings(self) -> dict[str, Any]:
        """The host's settings: the parsed inline JSON, or the file read now."""
        if self._inline_settings is not None:
            return dict(self._inline_settings)
        if self.settings is None:
            return {}
        return _read_settings_file(self.settings)

    def sdk_fields(self) -> dict[str, Any]:
        """The ``ClaudeAgentOptions`` fields these options own."""
        return {
            "cli_path": self.cli_path,
            "plugins": [
                SdkPluginConfig(type="local", path=path) for path in self.plugin_dirs
            ],
            "add_dirs": list(self.add_dirs),
            "env": dict(self.env),
            "extra_args": dict(self.extra_args),
        }
