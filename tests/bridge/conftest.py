"""Conftest for bridge tests — adds band-bridge to sys.path and shared fixtures."""

from __future__ import annotations

import sys

import pytest

from tests.paths import REPO_ROOT

_bridge_dir = str(REPO_ROOT / "band-bridge")
if _bridge_dir not in sys.path:
    sys.path.insert(0, _bridge_dir)

from bridge_core.bridge import BandBridge
from bridge_core.config import AgentConfig, AgentCoreTarget, BridgeConfig, HTTPTarget
from bridge_core.forwarder import Forwarder

from tests.bridge.kit import FakeForwarder, make_http_agent, make_link_mock


def make_agentcore_agent(
    agent_id: str = "agent-1",
    api_key: str = "key-1",
    runtime_arn: str = "arn:aws:bedrock-agentcore:us-east-1:123:runtime/abc",
    region: str = "us-east-1",
) -> AgentConfig:
    return AgentConfig(
        agent_id=agent_id,
        api_key=api_key,
        target=AgentCoreTarget(runtime_arn=runtime_arn, region=region),
    )


@pytest.fixture
def http_agent() -> AgentConfig:
    return make_http_agent()


@pytest.fixture
def bridge_config(http_agent: AgentConfig) -> BridgeConfig:
    return BridgeConfig(agents=[http_agent])


@pytest.fixture
def fake_forwarder() -> FakeForwarder:
    return FakeForwarder()


@pytest.fixture
def bridge_with_fakes(
    bridge_config: BridgeConfig, fake_forwarder: FakeForwarder
) -> BandBridge:
    """BandBridge wired with a FakeForwarder and a mock link per agent."""
    forwarders: dict[str, Forwarder] = {
        a.agent_id: fake_forwarder for a in bridge_config.agents
    }
    links = {a.agent_id: make_link_mock() for a in bridge_config.agents}
    return BandBridge(
        config=bridge_config,
        forwarders=forwarders,
        links=links,
    )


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
