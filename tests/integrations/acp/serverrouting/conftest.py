"""Band-backed sessions for ACP router tests."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from band.integrations.acp.server import ACPServer
from band.integrations.acp.server_adapter import BandACPServerAdapter
from tests.integrations.acp.serverrouting.editor import WORKSPACE, WireEditor


@pytest.fixture
def adapter(mock_rest_client: MagicMock) -> BandACPServerAdapter:
    """Adapter with only the REST boundary faked."""
    adapter = BandACPServerAdapter()
    adapter._rest = mock_rest_client
    return adapter


@pytest.fixture
def server(adapter: BandACPServerAdapter) -> ACPServer:
    return ACPServer(adapter)


@pytest.fixture
def editor(
    server: ACPServer, adapter: BandACPServerAdapter, mock_rest_client: MagicMock
) -> WireEditor:
    return WireEditor(server, adapter, mock_rest_client)


@pytest.fixture
async def session_id(adapter: BandACPServerAdapter) -> str:
    """A session created through the adapter's real create_session()."""
    return await adapter.create_session(cwd=WORKSPACE)
