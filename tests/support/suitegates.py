"""Which opt-in suites the environment opens."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class CollectionGateSettings(BaseSettings):
    """Env-var gates for which marked suites collect/run.

    Field name == env var (case-insensitive). Read via a fresh instance in the
    collection hooks so the current environment is always what decides.
    ``env_ignore_empty`` treats a set-but-empty gate (``E2E_TESTS_ENABLED=``, as some CI
    wrappers export) as unset instead of raising a ValidationError that would
    kill the whole run inside a collection hook.
    """

    model_config = SettingsConfigDict(
        extra="ignore", case_sensitive=False, env_ignore_empty=True
    )

    e2e_tests_enabled: bool = False  # E2E_TESTS_ENABLED
    docker_tests_enabled: bool = False  # DOCKER_TESTS_ENABLED
    vscode_chat_tests_enabled: bool = False  # VSCODE_CHAT_TESTS_ENABLED


# Opt-in suite gates: marker -> the CollectionGateSettings field that opens it.
# The env var IS the field name uppercased (the pydantic-settings contract), so
# the skip reason is derived — one row here is all a new gated suite needs.
GATED_MARKERS: dict[str, str] = {
    "e2e": "e2e_tests_enabled",
    "docker_build": "docker_tests_enabled",
    "vscode_chat": "vscode_chat_tests_enabled",
}
