"""Result builders for the external human REST boundary."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOM_ID = "room"
OWNER = SimpleNamespace(id="owner", name="Olive")
AGENT = SimpleNamespace(id="agent", name="Scout")
ALICE = SimpleNamespace(id="alice", name="Alice")
BOB = SimpleNamespace(id="bob", username="Bob")


def rest_with_roster(*rows: SimpleNamespace) -> AsyncMock:
    rest = AsyncMock()
    rest.human_api_profile.get_my_profile.return_value = SimpleNamespace(data=OWNER)
    rest.human_api_participants.list_my_chat_participants.return_value = (
        SimpleNamespace(
            data=list(rows), metadata=SimpleNamespace(total_count=len(rows), page=1)
        )
    )
    return rest


def assert_no_send(rest: AsyncMock) -> None:
    rest.human_api_messages.send_my_chat_message.assert_not_awaited()


def assert_no_reads(rest: AsyncMock) -> None:
    rest.human_api_profile.get_my_profile.assert_not_awaited()
    rest.human_api_participants.list_my_chat_participants.assert_not_awaited()


def assert_mentions(rest: AsyncMock, expected: list[tuple[str, str]]) -> None:
    send = rest.human_api_messages.send_my_chat_message
    send.assert_awaited_once()
    request = send.call_args.kwargs
    assert request["chat_id"] == ROOM_ID
    assert request["message"].content == "hi"
    assert [(item.id, item.name) for item in request["message"].mentions] == expected
