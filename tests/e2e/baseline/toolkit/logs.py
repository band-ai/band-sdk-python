"""Scoped SDK log levels for baseline scenarios."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from types import ModuleType

import pytest

from band.logging_config import more_verbose
from tests.e2e.baseline.settings import BaselineSettings


def apply_run_log_level() -> None:
    """Raise the Band and Parlant loggers to this run's diagnostic level.

    Parlant sets its own level while the server boots, so call this again after
    the server is ready. An empty ``BAND_E2E_LOG_LEVEL`` leaves both loggers
    alone.
    """
    level_name = BaselineSettings().run.log_level.strip()
    if not level_name:
        return
    level = logging.getLevelNamesMapping()[level_name.upper()]
    for name in ("band", "parlant"):
        logging.getLogger(name).setLevel(level)


@contextmanager
def sdk_logs_at(package: ModuleType | str, level: int) -> Iterator[None]:
    """Let ``package``'s records at ``level`` reach pytest's captured log, which
    a failing test prints; the root logger's WARNING default otherwise drops them.
    Never raises the threshold, so a run at ``--log-level=DEBUG`` keeps its DEBUG."""
    sdk_logger = logging.getLogger(
        package if isinstance(package, str) else package.__name__
    )
    previous_level = sdk_logger.level
    sdk_logger.setLevel(more_verbose(level, sdk_logger.getEffectiveLevel()))
    try:
        yield
    finally:
        sdk_logger.setLevel(previous_level)


# Client libraries log every HTTP request at INFO. Live logging is INFO for
# the nightly run; these stay quiet so an adapter line is readable.
HTTP_CLIENT_LOGGERS = ("httpx", "httpx2", "httpcore", "httpcore2")


def _live_logging(config: pytest.Config) -> bool:
    # `--log-cli-level` enables live logging; `log_cli` is ini-only and is not
    # an attribute of config.option.
    return config.getoption("--log-cli-level") is not None or config.getini("log_cli")


@contextmanager
def quiet_http_client_loggers(config: pytest.Config) -> Iterator[None]:
    """Hold HTTP client loggers at WARNING for one baseline test, then restore."""
    if not _live_logging(config):
        yield
        return
    previous = {name: logging.getLogger(name).level for name in HTTP_CLIENT_LOGGERS}
    for name in HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        yield
    finally:
        for name, level in previous.items():
            logging.getLogger(name).setLevel(level)
