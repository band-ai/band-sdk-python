"""Tests for the Parlant room file tools."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from band.core.exceptions import BandToolError
from band.integrations.parlant.tools import create_parlant_tools
from band.runtime.tools import DEFAULT_FILE_CAPTION, MISSING_MENTIONS_ERROR
from band.runtime.tools.agent import AgentTools
from band.testing import FakeAgentTools
from tests.integrations.parlant.enginecontext import bind_engine_tools
from tests.integrations.parlant.helpers import SESSION_ID
from tests.testing.support import seeded_participant

pytest.importorskip("parlant.sdk")  # real @p.tool schemas; dev-parlant venv only


class TestFileTools:
    """Drives the real file tools built by ``create_parlant_tools``."""

    async def test_send_room_file_error_hint_has_one_period(
        self,
        parlant_tools: dict[str, Any],
        mock_rest_client: MagicMock,
        mock_context: Any,
    ) -> None:
        tools = AgentTools(
            "room",
            mock_rest_client,
            [seeded_participant("alice", handle="alice")],
            agent_id="self",
        )
        await bind_engine_tools(mock_context.session_id, tools)

        result = await parlant_tools["band_send_room_file"](
            mock_context, "body", "café.txt", "alice", ""
        )

        assert (
            "Rename the file and try again. Available handles: ['alice']."
            in result.data
        )
        mock_rest_client.agent_api_files.upload_agent_chat_file.assert_not_awaited()
        mock_rest_client.agent_api_messages.create_agent_chat_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_list_room_files_returns_formatted_list(
        self, parlant_tools, mock_tools, mock_context
    ):
        """Should return formatted list of room files."""
        await bind_engine_tools(mock_context.session_id, mock_tools)

        list_room_files = parlant_tools["band_list_room_files"]
        result = await list_room_files(mock_context, "")

        mock_tools.list_room_files.assert_called_once_with(None)
        assert "report.txt" in result.data
        assert "file-1" in result.data

    @pytest.mark.asyncio
    async def test_list_room_files_passes_cursor(
        self, parlant_tools, mock_tools, mock_context
    ):
        """Should forward a non-empty cursor to the underlying tool."""
        await bind_engine_tools(mock_context.session_id, mock_tools)

        list_room_files = parlant_tools["band_list_room_files"]
        await list_room_files(mock_context, "cursor-1")

        mock_tools.list_room_files.assert_called_once_with("cursor-1")

    @pytest.mark.asyncio
    async def test_list_room_files_handles_empty_result(
        self, parlant_tools, mock_tools, mock_context
    ):
        """Should handle an empty room-file list."""
        mock_tools.list_room_files.return_value = {"data": [], "next_cursor": None}
        await bind_engine_tools(mock_context.session_id, mock_tools)

        list_room_files = parlant_tools["band_list_room_files"]
        result = await list_room_files(mock_context, "")

        assert "No files found in this room" in result.data

    @pytest.mark.asyncio
    async def test_read_room_file_returns_text(
        self, parlant_tools, mock_tools, mock_context
    ):
        """Should return the file's decoded text."""
        await bind_engine_tools(mock_context.session_id, mock_tools)

        read_room_file = parlant_tools["band_read_room_file"]
        result = await read_room_file(mock_context, "file-1")

        mock_tools.read_room_file.assert_called_once_with("file-1")
        assert "hello world" in result.data

    @pytest.mark.asyncio
    async def test_read_room_file_describes_image_instead_of_inlining(
        self, parlant_tools, mock_tools, mock_context
    ):
        """An image result must be described, not passed through as bytes."""
        mock_tools.read_room_file.return_value = {
            "content": [{"type": "image", "data": "ZmFrZQ==", "mimeType": "image/png"}]
        }
        await bind_engine_tools(mock_context.session_id, mock_tools)

        read_room_file = parlant_tools["band_read_room_file"]
        result = await read_room_file(mock_context, "file-1")

        assert "image/png" in result.data
        assert "ZmFrZQ==" not in result.data

    @pytest.mark.asyncio
    async def test_read_room_file_describes_non_previewable_file(
        self, parlant_tools, mock_tools, mock_context
    ):
        """A too-large/non-previewable file returns its description, not bytes."""
        mock_tools.read_room_file.return_value = {
            "name": "archive.zip",
            "content_type": "application/zip",
            "bytes": 999_999,
            "description": "File not shown inline: exceeds the inline text limit.",
        }
        await bind_engine_tools(mock_context.session_id, mock_tools)

        read_room_file = parlant_tools["band_read_room_file"]
        result = await read_room_file(mock_context, "file-1")

        assert "archive.zip" in result.data
        assert "not shown inline" in result.data

    @pytest.mark.asyncio
    async def test_send_room_file_calls_tools_send_room_file(
        self, parlant_tools, mock_tools, mock_context
    ):
        """Should call tools.send_room_file with parsed mentions."""
        await bind_engine_tools(mock_context.session_id, mock_tools)

        send_room_file = parlant_tools["band_send_room_file"]
        result = await send_room_file(
            mock_context, "file body", "notes.txt", "Alice, Bob", "here's a file"
        )

        mock_tools.send_room_file.assert_called_once_with(
            "file body", "notes.txt", "here's a file", ["Alice", "Bob"]
        )
        assert "notes.txt" in result.data
        assert "file-2" in result.data

    @pytest.mark.asyncio
    async def test_send_room_file_requires_mentions(self, parlant_tools, mock_context):
        """Refused before uploading, listing the handles to retry with once."""
        tools = FakeAgentTools(
            agent_id="self",
            participants=[
                seeded_participant("user-1", handle="alice"),
                seeded_participant("self", handle="self"),
            ],
        )
        await bind_engine_tools(mock_context.session_id, tools)

        files_before = list(tools.files)
        send_room_file = parlant_tools["band_send_room_file"]
        result = await send_room_file(mock_context, "body", "notes.txt", "", "")

        assert result.data.startswith(f"Error: {MISSING_MENTIONS_ERROR}")
        assert result.data.count("'alice'") == 1
        assert (tools.files, tools.messages_sent) == (files_before, [])

    @pytest.mark.asyncio
    async def test_send_room_file_translates_band_tool_error(
        self, parlant_tools, mock_tools, mock_context
    ):
        """BandToolError from underlying tool must surface as ToolResult, not crash."""
        mock_tools.send_room_file.side_effect = BandToolError(
            "Filename must use plain printable ASCII characters"
        )
        await bind_engine_tools(mock_context.session_id, mock_tools)

        send_room_file = parlant_tools["band_send_room_file"]
        result = await send_room_file(mock_context, "body", "café.txt", "Alice", "")

        assert "Error sending room file" in result.data
        assert "ASCII" in result.data

    @pytest.mark.parametrize(
        "name,args,field",
        [
            ("band_read_room_file", {"file_id": ""}, "file_id"),
            ("band_read_room_file", {"file_id": "../files/"}, "file_id"),
        ],
    )
    @pytest.mark.asyncio
    async def test_path_tools_reject_before_execution(
        self,
        parlant_tools: dict[str, Any],
        mock_tools: MagicMock,
        mock_context: SimpleNamespace,
        name: str,
        args: dict[str, object],
        field: str,
    ) -> None:
        method = name.removeprefix("band_")
        setattr(mock_tools, method, AsyncMock())
        await bind_engine_tools(mock_context.session_id, mock_tools)
        result = await parlant_tools[name](mock_context, **args)
        assert f"Invalid arguments for {name}" in result.data
        assert field in result.data
        getattr(mock_tools, method).assert_not_awaited()

    async def test_send_room_file_without_caption_uses_the_default(self, plugin_server):
        """The engine sends None for an omitted caption; the tool's default applies."""
        tools = FakeAgentTools()
        await bind_engine_tools(SESSION_ID, tools)
        await plugin_server.enable(create_parlant_tools())

        result = await plugin_server.call(
            "band_send_room_file",
            session_id=SESSION_ID,
            arguments={
                "content": "hello",
                "filename": "notes.txt",
                "mentions": "@alice",
                "caption": None,
            },
        )

        assert result.startswith("Uploaded 'notes.txt'")
        [message] = tools.messages_sent
        assert message["content"] == DEFAULT_FILE_CAPTION.format(filename="notes.txt")
