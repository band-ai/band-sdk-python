"""Editors must decode Band replies with the protocol the server actually speaks."""

from unittest.mock import MagicMock

import pytest

from band.integrations.acp.server_adapter import BandACPServerAdapter
from tests.integrations.acp.protocolkit import protocol_pair


class TestNegotiation:
    @pytest.mark.parametrize("offered", [1, 2])
    @pytest.mark.asyncio
    async def test_selects_v1_for_the_v1_message_stream(
        self, offered: int, mock_rest_client: MagicMock
    ) -> None:
        adapter = BandACPServerAdapter(rest_client=mock_rest_client)
        async with protocol_pair(adapter) as (client, _, _):
            response = await client.initialize(protocol_version=offered)
            assert response.protocol_version == 1
