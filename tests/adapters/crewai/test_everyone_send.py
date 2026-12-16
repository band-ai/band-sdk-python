"""The CrewAI send wrapper forwards strict audiences and preserves its history."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from band_rest import ListAgentChatParticipantsResponse, MessageSentResponse

from band.core.types import Capability
from band.integrations.crewai.reporting import (
    CrewAIToolContext,
    CrewAIToolReporter,
    ReplyTracker,
)
from band.integrations.crewai.tools import build_band_crewai_tools
from band.runtime.participants import (
    BOTH_AUDIENCES_ERROR,
    NO_ONE_ELSE_ERROR,
    UNKNOWN_SENDER_ERROR,
)
from band.runtime.tools import DEFAULT_FILE_CAPTION, BandTool, file_content_placeholder
from band.runtime.tools.agent import AgentTools
from band.testing.fake_tools import FakeAgentTools
from tests.runtime.conftest import make_participant
from tests.testing.support import seeded_participant


def send_tool(tools: AgentTools, reporter: Any, history: ReplyTracker) -> Any:
    context = CrewAIToolContext("room", tools, reply_tracker=history)
    return next(
        tool
        for tool in build_band_crewai_tools(
            get_context=lambda: context, reporter=reporter
        )
        if tool.name == "band_send_message"
    )


def send_file_tool(tools: FakeAgentTools, reporter: CrewAIToolReporter) -> Any:
    context = CrewAIToolContext("room", tools)
    return next(
        tool
        for tool in build_band_crewai_tools(
            get_context=lambda: context,
            reporter=reporter,
            capabilities=frozenset({Capability.FILES}),
        )
        if tool.name == BandTool.SEND_ROOM_FILE
    )


class TestEveryoneSend:
    async def test_send_room_file_forwards_everyone(
        self, crewai_mocks: MagicMock
    ) -> None:
        tools = FakeAgentTools(
            agent_id="me",
            participants=[
                seeded_participant(identity, handle=identity)
                for identity in ("alice", "me", "bob")
            ],
        )
        reporter = AsyncMock(spec=CrewAIToolReporter)
        send = send_file_tool(tools, reporter)

        result = await asyncio.to_thread(
            send._run, content="hi", filename="f.txt", everyone=True
        )

        (attachment,) = tools.files
        assert json.loads(result) == {
            "status": "success",
            "attachment": attachment,
            "message_id": "msg-0",
        }
        assert tools.messages_sent == [
            {
                "id": "msg-0",
                "content": DEFAULT_FILE_CAPTION.format(filename="f.txt"),
                "mentions": [
                    {"id": "alice", "handle": "alice"},
                    {"id": "bob", "handle": "bob"},
                ],
            }
        ]
        reporter.report_call.assert_awaited_once_with(
            tools,
            BandTool.SEND_ROOM_FILE,
            {
                "content": file_content_placeholder(2),
                "filename": "f.txt",
                "caption": "",
                "mentions": [],
                "everyone": True,
            },
        )

    @pytest.mark.parametrize("flag", ["true", "false", 1, 0])
    async def test_send_room_file_refuses_coercible_flags(
        self, crewai_mocks: MagicMock, flag: str | int
    ) -> None:
        tools = FakeAgentTools(
            agent_id="me", participants=[seeded_participant("alice")]
        )
        reporter = AsyncMock(spec=CrewAIToolReporter)
        send = send_file_tool(tools, reporter)

        result = await asyncio.to_thread(
            send._run, content="hi", filename="f.txt", mentions=["alice"], everyone=flag
        )

        assert (
            "everyone: Input should be a valid boolean"
            in json.loads(result.message)["message"]
        )
        assert tools.files == []
        assert tools.messages_sent == []

    @pytest.mark.parametrize("flag", [{}, {"everyone": False}, {"everyone": None}])
    async def test_send_room_file_preserves_named_control(
        self, crewai_mocks: MagicMock, flag: dict[str, bool | None]
    ) -> None:
        tools = FakeAgentTools(
            agent_id="me", participants=[seeded_participant("alice", handle="everyone")]
        )
        reporter = AsyncMock(spec=CrewAIToolReporter)
        send = send_file_tool(tools, reporter)

        result = await asyncio.to_thread(
            send._run, content="hi", filename="f.txt", mentions='["everyone"]', **flag
        )

        (attachment,) = tools.files
        assert json.loads(result) == {
            "status": "success",
            "attachment": attachment,
            "message_id": "msg-0",
        }
        assert tools.messages_sent == [
            {
                "id": "msg-0",
                "content": DEFAULT_FILE_CAPTION.format(filename="f.txt"),
                "mentions": ["everyone"],
            }
        ]
        reporter.report_call.assert_awaited_once_with(
            tools,
            BandTool.SEND_ROOM_FILE,
            {
                "content": file_content_placeholder(2),
                "filename": "f.txt",
                "caption": "",
                "mentions": ["everyone"],
            },
        )

    async def test_true_mode_reports_the_actual_recipients(
        self, crewai_mocks: MagicMock, mock_rest_client: MagicMock
    ) -> None:
        read = mock_rest_client.agent_api_participants.list_agent_chat_participants
        read.return_value = ListAgentChatParticipantsResponse(
            data=[
                make_participant(seeded_participant(who, name=who, handle=who))
                for who in ("me", "alice", "bob")
            ]
        )
        post = mock_rest_client.agent_api_messages.create_agent_chat_message
        receipt = {
            "id": "sent",
            "success": True,
            "recipients": [
                {"id": "alice", "handle": "alice", "name": "Alice"},
                {"id": "bob", "handle": "bob", "name": "Bob"},
            ],
        }
        post.return_value.data = MessageSentResponse.model_validate(receipt)
        reporter = AsyncMock(spec=CrewAIToolReporter)
        history = ReplyTracker()
        tools = AgentTools("room", mock_rest_client, agent_id="me")
        send = send_tool(tools, reporter, history)
        schema = send.args_schema.model_json_schema()

        output = await asyncio.to_thread(send._run, content="briefing", everyone=True)

        assert schema["required"] == ["content"]
        assert {
            branch["type"] for branch in schema["properties"]["everyone"]["anyOf"]
        } == {"boolean", "null"}
        assert json.loads(output) == {
            "status": "success",
            "message": "Message sent",
            "recipients": receipt["recipients"],
        }
        assert history.posts == ["(to everyone) briefing"]
        reporter.report_call.assert_awaited_once_with(
            tools,
            "band_send_message",
            {"content": "briefing", "mentions": [], "everyone": True},
        )
        reporter.report_result.assert_awaited_once_with(
            tools, "band_send_message", receipt
        )
        assert [
            mention.id for mention in post.await_args.kwargs["message"].mentions
        ] == ["alice", "bob"]
        post.assert_awaited_once()

    @pytest.mark.parametrize("flag", [{}, {"everyone": False}, {"everyone": None}])
    @pytest.mark.parametrize("mentions", [["@everyone"], '["@everyone"]'])
    async def test_named_mode_preserves_its_report_and_payload(
        self,
        crewai_mocks: MagicMock,
        mock_rest_client: MagicMock,
        flag: dict[str, Any],
        mentions: list[str] | str,
    ) -> None:
        reporter = AsyncMock(spec=CrewAIToolReporter)
        history = ReplyTracker()
        tools = AgentTools(
            "room",
            mock_rest_client,
            [seeded_participant("peer", handle="everyone")],
            agent_id="me",
        )
        send = send_tool(tools, reporter, history)

        result = await asyncio.to_thread(
            send._run, content="hi", mentions=mentions, **flag
        )

        assert json.loads(result) == {"status": "success", "message": "Message sent"}
        assert history.posts == ["(to @everyone) hi"]
        reporter.report_call.assert_awaited_once_with(
            tools, "band_send_message", {"content": "hi", "mentions": ["@everyone"]}
        )
        reporter.report_result.assert_awaited_once_with(
            tools, "band_send_message", "success"
        )
        mock_rest_client.agent_api_participants.list_agent_chat_participants.assert_not_awaited()
        post = mock_rest_client.agent_api_messages.create_agent_chat_message
        assert [
            mention.id for mention in post.await_args.kwargs["message"].mentions
        ] == ["peer"]
        post.assert_awaited_once()

    @pytest.mark.parametrize(
        ("arguments", "reason"),
        [
            ({"everyone": "true", "mentions": ["alice"]}, "valid boolean"),
            ({"everyone": 1, "mentions": ["alice"]}, "valid boolean"),
            ({"everyone": True, "mentions": ["alice"]}, BOTH_AUDIENCES_ERROR),
            ({"everyone": True}, NO_ONE_ELSE_ERROR),
        ],
    )
    async def test_refusals_do_not_record_a_successful_post(
        self,
        crewai_mocks: MagicMock,
        mock_rest_client: MagicMock,
        arguments: dict[str, Any],
        reason: str,
    ) -> None:
        mock_rest_client.agent_api_participants.list_agent_chat_participants.return_value = ListAgentChatParticipantsResponse(
            data=[make_participant(seeded_participant("me", name="Me", handle="me"))]
        )
        reporter = AsyncMock(spec=CrewAIToolReporter)
        history = ReplyTracker()
        send = send_tool(
            AgentTools("room", mock_rest_client, agent_id="me"), reporter, history
        )

        result = await asyncio.to_thread(send._run, content="hi", **arguments)

        assert reason in json.loads(result.message)["message"]
        assert history.posts == []
        mock_rest_client.agent_api_messages.create_agent_chat_message.assert_not_awaited()

    @pytest.mark.parametrize(
        ("agent_id", "read_error", "reason"),
        [
            (None, None, UNKNOWN_SENDER_ERROR),
            ("me", TimeoutError("membership unavailable"), "membership unavailable"),
        ],
    )
    async def test_unverified_audience_is_reported_as_a_failure(
        self,
        crewai_mocks: MagicMock,
        mock_rest_client: MagicMock,
        agent_id: str | None,
        read_error: Exception | None,
        reason: str,
    ) -> None:
        read = mock_rest_client.agent_api_participants.list_agent_chat_participants
        read.return_value = ListAgentChatParticipantsResponse(
            data=[
                make_participant(seeded_participant(who, name=who))
                for who in ("me", "alice")
            ]
        )
        read.side_effect = read_error
        reporter = AsyncMock(spec=CrewAIToolReporter)
        history = ReplyTracker()
        tools = AgentTools("room", mock_rest_client, agent_id=agent_id)
        send = send_tool(tools, reporter, history)

        result = await asyncio.to_thread(send._run, content="hi", everyone=True)

        assert json.loads(result.message) == {"status": "error", "message": reason}
        reporter.report_result.assert_awaited_once_with(
            tools, "band_send_message", reason, is_error=True
        )
        assert history.posts == []
        mock_rest_client.agent_api_messages.create_agent_chat_message.assert_not_awaited()
