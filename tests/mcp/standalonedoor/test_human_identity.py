"""Standalone sends apply the selected credential scope and verify the acting ID."""

from __future__ import annotations

import asyncio
import re
from http import HTTPStatus

import httpx
import pytest
from band_mcp.config import Config, Scope
from pytest_httpx import HTTPXMock

from band.runtime.tools.human import UNKNOWN_CONTEXT_ERROR
from band.runtime.tools.inputs.human_messages import SEND_MY_CHAT_MESSAGE_TOOL_NAME
from tests.mcp.standalonedoor.kit import call, refusal, standalone_door
from tests.mcp.standalonedoor.peer import (
    AGENT,
    AGENT_KEY,
    COLLEAGUE,
    OWNER,
    USER_KEY,
    Platform,
)

IDENTITY_URL = re.compile(r".*/api/v1/agent/me$")


class TestHumanIdentity:
    async def test_human_only_excludes_owner_even_with_an_unused_agent_key(
        self, platform: Platform, httpx_mock: HTTPXMock
    ) -> None:
        room = platform.open_room(OWNER)
        platform.join(room.id, AGENT)
        platform.join(room.id, COLLEAGUE)
        config = Config(user_key=USER_KEY, agent_key=AGENT_KEY, scope=[Scope.HUMAN])
        async with standalone_door(config) as door:
            response = await call(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=room.id,
                content="hi",
                everyone=True,
            )

        assert [row["id"] for row in response["data"]["recipients"]] == [
            AGENT.id,
            COLLEAGUE.id,
        ]
        assert httpx_mock.get_requests(url=IDENTITY_URL) == []

    async def test_requested_agent_scope_cannot_fall_back_to_human_only(
        self, platform: Platform
    ) -> None:
        room = platform.open_room(OWNER)
        platform.join(room.id, AGENT)
        config = Config(user_key=USER_KEY, scope=[Scope.AGENT, Scope.HUMAN])
        async with standalone_door(config) as door:
            error = await refusal(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=room.id,
                content="hi",
                everyone=True,
            )
            assert "no agent credential configured" in error
            assert room.messages == []
            result = await call(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=room.id,
                content="hi",
                recipients=AGENT.name,
            )
        assert [row["id"] for row in result["data"]["recipients"]] == [AGENT.id]

    @pytest.mark.parametrize("flag", ["true", 1])
    async def test_refuses_a_coercible_boolean_without_rest_io(
        self, httpx_mock: HTTPXMock, flag: object
    ) -> None:
        async with standalone_door() as door:
            error = await refusal(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=Platform().open_room(OWNER).id,
                content="hi",
                everyone=flag,
            )
        assert "everyone" in error
        assert httpx_mock.get_requests() == []

    @pytest.mark.parametrize("flag", [None, False])
    async def test_unset_flag_uses_the_named_path(
        self, platform: Platform, httpx_mock: HTTPXMock, flag: bool | None
    ) -> None:
        room = platform.open_room(OWNER)
        platform.join(room.id, AGENT)
        async with standalone_door() as door:
            result = await call(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=room.id,
                content="hi",
                everyone=flag,
                recipients=AGENT.name,
            )
        assert [row["id"] for row in result["data"]["recipients"]] == [AGENT.id]
        assert httpx_mock.get_requests(url=IDENTITY_URL) == []

    @pytest.mark.parametrize(
        ("identity_fields", "is_error", "message"),
        [
            ({"id": None}, True, "data.id"),
            ({}, True, "data.id"),
            ({"id": " "}, False, UNKNOWN_CONTEXT_ERROR),
            ({"id": f" {AGENT.id}"}, False, UNKNOWN_CONTEXT_ERROR),
        ],
    )
    async def test_invalid_agent_identity_is_rejected_and_retried(
        self,
        httpx_mock: HTTPXMock,
        identity_fields: dict[str, object],
        is_error: bool,
        message: str,
    ) -> None:
        platform = Platform()
        room = platform.open_room(OWNER)
        platform.join(room.id, AGENT)
        platform.join(room.id, COLLEAGUE)
        identity = platform.agent_me()
        del identity["id"]
        httpx_mock.add_response(
            method="GET",
            url=IDENTITY_URL,
            match_headers={"X-API-Key": AGENT_KEY},
            json={"data": {**identity, **identity_fields}},
        )
        httpx_mock.add_callback(platform.answer, is_reusable=True)

        async with standalone_door() as door:
            failed = await door.call_tool(
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                {"chat_id": room.id, "content": "hi", "everyone": True},
            )
            assert failed.isError is is_error
            assert message in failed.content[0].text
            assert room.messages == []

            result = await call(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=room.id,
                content="hi",
                everyone=True,
            )
        assert [row["id"] for row in result["data"]["recipients"]] == [COLLEAGUE.id]
        assert len(httpx_mock.get_requests(url=IDENTITY_URL)) == 2

    async def test_failed_identity_read_is_retried(self, httpx_mock: HTTPXMock) -> None:
        platform = Platform()
        room = platform.open_room(OWNER)
        platform.join(room.id, COLLEAGUE)
        httpx_mock.add_response(
            method="GET",
            url=IDENTITY_URL,
            match_headers={"X-API-Key": AGENT_KEY},
            status_code=HTTPStatus.UNAUTHORIZED,
            json={"error": {"message": "Identity unavailable"}},
        )
        httpx_mock.add_callback(platform.answer, is_reusable=True)
        async with standalone_door() as door:
            error = await refusal(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=room.id,
                content="hi",
                everyone=True,
            )
            assert "Identity unavailable" in error
            assert room.messages == []

            result = await call(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=room.id,
                content="hi",
                everyone=True,
            )
        assert [row["id"] for row in result["data"]["recipients"]] == [COLLEAGUE.id]
        assert len(httpx_mock.get_requests(url=IDENTITY_URL)) == 2

    async def test_concurrent_first_sends_share_the_agent_lookup(
        self, httpx_mock: HTTPXMock
    ) -> None:
        platform = Platform()
        room = platform.open_room(OWNER)
        platform.join(room.id, AGENT)
        platform.join(room.id, COLLEAGUE)
        lookup_started = asyncio.Event()
        release_lookup = asyncio.Event()
        both_profiles_read = asyncio.Event()
        profile_reads = 0

        async def hold_lookup(request: httpx.Request) -> httpx.Response:
            lookup_started.set()
            await release_lookup.wait()
            return platform.answer(request)

        def answer(request: httpx.Request) -> httpx.Response:
            nonlocal profile_reads
            if request.url.path == "/api/v1/me/profile":
                profile_reads += 1
                if profile_reads == 2:
                    both_profiles_read.set()
            return platform.answer(request)

        httpx_mock.add_callback(hold_lookup, url=IDENTITY_URL)
        httpx_mock.add_callback(answer, is_reusable=True)
        async with standalone_door() as door, asyncio.TaskGroup() as group:
            first = group.create_task(
                call(
                    door,
                    SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                    chat_id=room.id,
                    content="first",
                    everyone=True,
                )
            )
            await lookup_started.wait()
            second = group.create_task(
                call(
                    door,
                    SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                    chat_id=room.id,
                    content="second",
                    everyone=True,
                )
            )
            await both_profiles_read.wait()
            assert room.messages == []
            release_lookup.set()

        assert len(httpx_mock.get_requests(url=IDENTITY_URL)) == 1
        assert [row["id"] for row in first.result()["data"]["recipients"]] == [
            COLLEAGUE.id
        ]
        assert [row["id"] for row in second.result()["data"]["recipients"]] == [
            COLLEAGUE.id
        ]

    async def test_new_credentials_start_a_new_identity_lookup(
        self, httpx_mock: HTTPXMock
    ) -> None:
        platform = Platform()
        room = platform.open_room(OWNER)
        platform.join(room.id, AGENT)
        platform.join(room.id, COLLEAGUE)
        new_key = "replacement-agent-key"
        httpx_mock.add_response(
            method="GET",
            url=IDENTITY_URL,
            match_headers={"X-API-Key": new_key},
            json={"data": {**platform.agent_me(), "id": COLLEAGUE.id}},
        )
        httpx_mock.add_callback(platform.answer, is_reusable=True)
        async with standalone_door() as door:
            old = await call(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=room.id,
                content="hi",
                everyone=True,
            )
        config = Config(
            user_key=USER_KEY, agent_key=new_key, scope=[Scope.AGENT, Scope.HUMAN]
        )
        async with standalone_door(config) as door:
            new = await call(
                door,
                SEND_MY_CHAT_MESSAGE_TOOL_NAME,
                chat_id=room.id,
                content="hi",
                everyone=True,
            )
        assert [row["id"] for row in old["data"]["recipients"]] == [COLLEAGUE.id]
        assert [row["id"] for row in new["data"]["recipients"]] == [AGENT.id]
        assert len(httpx_mock.get_requests(url=IDENTITY_URL)) == 2
