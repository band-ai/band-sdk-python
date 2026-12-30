"""Conftest for bridge tests — adds band-bridge to sys.path and shared fixtures."""

from __future__ import annotations

import sys

import pytest

from tests.paths import REPO_ROOT

_bridge_dir = str(REPO_ROOT / "band-bridge")
if _bridge_dir not in sys.path:
    sys.path.insert(0, _bridge_dir)

from bridge_core.config import AgentConfig, AgentCoreTarget, HTTPTarget

from tests.bridge.kit import make_http_agent


@pytest.fixture
def http_agent() -> AgentConfig:
    return make_http_agent()


@pytest.fixture
def http_target() -> HTTPTarget:
    return HTTPTarget(url="https://example.com/invocations", timeout=10.0)


@pytest.fixture
def agentcore_target() -> AgentCoreTarget:
    return AgentCoreTarget(
        runtime_arn="arn:aws:bedrock-agentcore:us-east-1:123:runtime/abc",
        region="us-east-1",
        timeout=10.0,
    )
