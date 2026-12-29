# /// script
# requires-python = ">=3.11"
# dependencies = ["band-sdk[acp]", "python-dotenv"]
# [tool.uv.sources]
# band-sdk = { path = "../../.." }
# ///
"""Run an editor-facing Band ACP agent that invites one reviewer per session."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from band import Agent
from band.adapters import ACPServer, BandACPServerAdapter
from band.client.rest import AsyncRestClient, ParticipantRequest
from band.config import load_agent_config
from band.integrations.acp import run_acp_server

# Desktop starts this script from the private credentials directory.
EXAMPLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EXAMPLE))
from reviewpolicy import REVIEWER

ROOMS = Path("review-rooms.txt")


def record_room(room: str | None = None) -> None:
    with ROOMS.open("a", encoding="utf-8") as ledger:
        if room:
            ledger.write(f"{room}\n")


class ReviewAdapter(BandACPServerAdapter):
    def __init__(
        self, reviewer_id: str, *, rest_client: AsyncRestClient | None = None
    ) -> None:
        super().__init__(rest_client=rest_client)
        self.reviewer_id = reviewer_id

    async def create_session(
        self, cwd: str = ".", mcp_servers: list[Any] | None = None
    ) -> str:
        await asyncio.to_thread(record_room)
        return await super().create_session(cwd, mcp_servers)

    async def _emit_session_event(self, room_id: str, session_id: str) -> None:
        # First point in SDK 9.3.2 with a room ID, before session persistence can fail.
        await asyncio.to_thread(record_room, room_id)
        await super()._emit_session_event(room_id, session_id)
        await self.rest.agent_api_participants.add_agent_chat_participant(
            chat_id=room_id,
            participant=ParticipantRequest(
                participant_id=self.reviewer_id, role="member"
            ),
        )


async def main() -> None:
    load_dotenv(EXAMPLE.parents[1] / ".env.test", override=True)
    reviewer_id, _ = load_agent_config(REVIEWER)
    agent_id, api_key = load_agent_config("devin_acp")
    if agent_id == reviewer_id:
        raise ValueError("The ACP agent and reviewer need separate identities")
    adapter = ReviewAdapter(reviewer_id)
    server = ACPServer(adapter)
    async with Agent.create(adapter=adapter, agent_id=agent_id, api_key=api_key):
        await run_acp_server(server)


if __name__ == "__main__":
    asyncio.run(main())
