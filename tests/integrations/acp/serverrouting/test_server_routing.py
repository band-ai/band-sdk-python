"""Dispatch editor requests through the real ACP router."""

from __future__ import annotations

import asyncio
from typing import cast
from unittest.mock import MagicMock

import pytest
from acp._transport import memory_transport_pair
from acp.agent.router import build_agent_router
from acp.exceptions import RequestError
from acp.interfaces import Agent
from acp.schema import ResumeSessionResponse

from band.integrations.acp.server import ACPServer, run_acp_server
from band.integrations.acp.server_adapter import BandACPServerAdapter
from tests.integrations.acp.serverkit import has_pending_prompt
from tests.integrations.acp.serverrouting.editor import (
    BLOCKING_METHODS,
    NOTIFICATION_METHODS,
    REQUESTS,
    WORKSPACE,
    WireEditor,
    payload_for,
    routed_methods,
)
from tests.paths import host_absolute_path


class TestServerRouting:
    @pytest.mark.parametrize(
        "method",
        [key for key, (_, response) in REQUESTS.items() if isinstance(response, type)],
    )
    async def test_dispatch_returns_the_declared_response(
        self, method: str, editor: WireEditor, session_id: str
    ) -> None:
        """Each method dispatches and returns its ACP response type.

        A parameter renamed or reordered against the request model raises
        TypeError here; an unregistered route raises method_not_found.
        """
        expected = REQUESTS[method][1]

        result = await editor.request(method, payload_for(method, session_id))

        assert isinstance(result, expected)

    @pytest.mark.parametrize(
        "method",
        [
            key
            for key, (_, response) in REQUESTS.items()
            if not isinstance(response, type)
        ],
    )
    async def test_dispatch_returns_the_serialized_response(
        self, method: str, editor: WireEditor, session_id: str
    ) -> None:
        assert (
            await editor.request(method, payload_for(method, session_id))
            == REQUESTS[method][1]
        )

    async def test_new_session_creates_a_room_and_registers_the_session(
        self,
        editor: WireEditor,
        adapter: BandACPServerAdapter,
        mock_rest_client: MagicMock,
    ) -> None:
        """session/new maps a new ACP session onto a freshly created Band room."""
        result = await editor.request(
            "session/new", {"cwd": WORKSPACE, "mcpServers": []}
        )

        mock_rest_client.agent_api_chats.create_agent_chat.assert_awaited_once()
        assert adapter.has_session(result.session_id)
        assert adapter.get_session_cwd(result.session_id) == WORKSPACE

    async def test_close_session_removes_the_session(
        self, editor: WireEditor, adapter: BandACPServerAdapter, session_id: str
    ) -> None:
        """session/close drops the session from the adapter."""
        assert adapter.has_session(session_id)

        await editor.request("session/close", {"sessionId": session_id})

        assert not adapter.has_session(session_id)

    async def test_load_session_reports_a_miss_for_unknown_session(
        self, editor: WireEditor, adapter: BandACPServerAdapter
    ) -> None:
        """session/load returns an empty result and creates nothing."""
        result = await editor.request(
            "session/load",
            {"cwd": WORKSPACE, "sessionId": "never-created", "mcpServers": []},
        )

        assert result == {}
        assert not adapter.has_session("never-created")

    async def test_fork_session_creates_a_second_session(
        self, editor: WireEditor, adapter: BandACPServerAdapter, session_id: str
    ) -> None:
        """session/fork adds a session without disturbing the original."""
        result = await editor.request(
            "session/fork", {"sessionId": session_id, "cwd": WORKSPACE}
        )

        assert result.session_id != session_id
        assert adapter.has_session(session_id)
        assert adapter.has_session(result.session_id)

    async def test_set_mode_is_applied_to_the_session(
        self, editor: WireEditor, adapter: BandACPServerAdapter, session_id: str
    ) -> None:
        """session/set_mode records the mode the editor selected."""
        await editor.request(
            "session/set_mode", {"sessionId": session_id, "modeId": "code"}
        )

        assert adapter.get_session_mode(session_id) == "code"

    async def test_prompt_posts_the_text_to_the_room(
        self, editor: WireEditor, session_id: str, mock_rest_client: MagicMock
    ) -> None:
        """session/prompt sends the prompt to the room before waiting for a reply."""
        async with editor.prompting(session_id, "hello"):
            sent = mock_rest_client.agent_api_messages.create_agent_chat_message
            sent.assert_awaited_once()
            assert "hello" in sent.await_args.kwargs["message"].content

    async def test_cancel_notification_releases_the_pending_prompt(
        self, editor: WireEditor, adapter: BandACPServerAdapter, session_id: str
    ) -> None:
        """session/cancel dispatches as a notification and unblocks the prompt."""
        async with editor.prompting(session_id, "hi") as room_id:
            await editor.notify("session/cancel", {"sessionId": session_id})

            assert not has_pending_prompt(adapter, room_id)

    async def test_default_router_resumes_and_closes_a_session(
        self, server: ACPServer, adapter: BandACPServerAdapter, session_id: str
    ) -> None:
        router = build_agent_router(cast(Agent, server))
        cwd = host_absolute_path("resumed")
        resumed = await router(
            "session/resume", {"sessionId": session_id, "cwd": cwd}, False
        )
        assert isinstance(resumed, ResumeSessionResponse)
        assert adapter.get_session_cwd(session_id) == cwd
        assert await router("session/close", {"sessionId": session_id}, False) == {}
        assert not adapter.has_session(session_id)

    async def test_default_router_rejects_fork(
        self, server: ACPServer, session_id: str
    ) -> None:
        router = build_agent_router(cast(Agent, server))
        with (
            pytest.warns(UserWarning, match="unstable protocol"),
            pytest.raises(RequestError) as error,
        ):
            await router("session/fork", payload_for("session/fork", session_id), False)
        assert error.value.code == RequestError.method_not_found("session/fork").code

    async def test_running_server_accepts_fork(
        self, server: ACPServer, adapter: BandACPServerAdapter, session_id: str
    ) -> None:
        editor, agent = memory_transport_pair()
        async with asyncio.TaskGroup() as group:
            group.create_task(run_acp_server(server, input_stream=agent))
            try:
                await editor.send(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "session/fork",
                        "params": payload_for("session/fork", session_id),
                    }
                )
                response = await editor.receive()
                assert response is not None
                forked = response["result"]["sessionId"]
                assert forked != session_id
                assert adapter.has_session(forked)
            finally:
                await editor.close()

    def test_requests_cover_every_method_the_router_binds(
        self, editor: WireEditor
    ) -> None:
        """REQUESTS covers every ACP method the router bound to ACPServer.

        Without this, a new handler added with no entry would leave the
        dispatch tests above silently passing. The covered set is derived from
        the router's own handler resolution, so a handler rename on either
        side fails here as a coverage mismatch rather than only as a dispatch
        error.
        """
        expected = set(REQUESTS) | BLOCKING_METHODS | NOTIFICATION_METHODS

        assert routed_methods(editor.router) == expected
