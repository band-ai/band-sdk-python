"""The standalone door's human tools read the owner's profile and rooms over the real REST client."""

from __future__ import annotations

import pytest
from band_rest import (
    CreateMyChatRoomResponse,
    GetMyChatRoomResponse,
    GetMyProfileResponse,
    ListMyChatsResponse,
    SendMyChatMessageResponse,
)

from tests.mcp.standalonedoor.kit import call, read_as, standalone_door
from tests.mcp.standalonedoor.peer import (
    AGENT,
    COLLEAGUE,
    Platform,
    message_id,
    room_id,
    room_record,
)

FIRST_ROOM_ID = room_id(0)


@pytest.mark.usefixtures("platform")
class TestHumanDoor:
    async def test_profile_reports_the_signed_in_owner(
        self, platform: Platform
    ) -> None:
        async with standalone_door() as door:
            profile = await call(door, "band_get_my_profile")

        assert profile == read_as(
            GetMyProfileResponse, {"data": platform.owner_profile()}
        )

    async def test_created_room_is_listed_and_fetched_by_id(self) -> None:
        async with standalone_door() as door:
            created = await call(door, "band_create_my_chat_room")
            chats = await call(door, "band_list_my_chats")
            fetched = await call(door, "band_get_my_chat_room", chat_id=FIRST_ROOM_ID)

        assert created == read_as(
            CreateMyChatRoomResponse, {"data": room_record(FIRST_ROOM_ID)}
        )
        assert chats == read_as(
            ListMyChatsResponse,
            {
                "data": [room_record(FIRST_ROOM_ID)],
                "metadata": {
                    "page": 1,
                    "page_size": 1,
                    "total_count": 1,
                    "total_pages": 1,
                },
            },
        )
        assert fetched == read_as(
            GetMyChatRoomResponse, {"data": room_record(FIRST_ROOM_ID)}
        )

    async def test_everyone_matches_the_named_send_excluding_owner_and_agent(
        self, platform: Platform
    ) -> None:
        async with standalone_door() as door:
            await call(door, "band_create_my_chat_room")
            platform.join(FIRST_ROOM_ID, AGENT)
            platform.join(FIRST_ROOM_ID, COLLEAGUE)
            expanded = await call(
                door,
                "band_send_my_chat_message",
                chat_id=FIRST_ROOM_ID,
                content="hi",
                everyone=True,
            )
            named = await call(
                door,
                "band_send_my_chat_message",
                chat_id=FIRST_ROOM_ID,
                content="hi",
                recipients=COLLEAGUE.name,
            )

        expected_message = {
            "content": "hi",
            "mentions": [{"id": COLLEAGUE.id, "name": COLLEAGUE.name}],
        }
        assert platform.rooms[FIRST_ROOM_ID].messages == [
            {"id": message_id(0), **expected_message},
            {"id": message_id(1), **expected_message},
        ]
        expected_recipients = [
            {"id": COLLEAGUE.id, "handle": COLLEAGUE.handle, "name": COLLEAGUE.name}
        ]
        assert expanded == read_as(
            SendMyChatMessageResponse,
            {
                "data": {
                    "id": message_id(0),
                    "recipients": expected_recipients,
                    "success": True,
                }
            },
        )
        assert named == read_as(
            SendMyChatMessageResponse,
            {
                "data": {
                    "id": message_id(1),
                    "recipients": expected_recipients,
                    "success": True,
                }
            },
        )
