"""Cursor is told to trust only the room folders the adapter keeps itself."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from acp.exceptions import RequestError

from band.adapters.cursor_acp import (
    CURSOR_TRUST_WORKSPACE_FLAG,
    DEFAULT_CURSOR_ACP_COMMAND,
    CursorACPAdapter,
    CursorACPAdapterConfig,
)
from tests.adapters.cursor_acp.kit import cursor_in
from tests.adapters.cursor_acp.turns.kit import cursor_session
from tests.integrations.acp.acp_toolkit.agent import FakeACPAgent, untrusted_workspace
from tests.integrations.acp.acp_toolkit.harness import launch_for, room_holder

ROOM = "room-a"
TRUSTING_COMMAND = (*DEFAULT_CURSOR_ACP_COMMAND, CURSOR_TRUST_WORKSPACE_FLAG)


class WrappedCursorConfig(CursorACPAdapterConfig):
    command: tuple[str, ...] = ("wrapper", "acp")


def link(path: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target, target_is_directory=True)


def rooted_at(root: Path) -> CursorACPAdapter:
    return CursorACPAdapter(CursorACPAdapterConfig(cwd=str(root)))


class TestWorkspaceTrust:
    async def test_a_room_folder_under_cwd_is_trusted(self, tmp_path: Path) -> None:
        launch = await launch_for(rooted_at(tmp_path), ROOM)

        assert launch.command == TRUSTING_COMMAND

    async def test_a_default_room_folder_is_trusted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)

        launch = await launch_for(CursorACPAdapter(), ROOM)

        assert launch.command == TRUSTING_COMMAND

    async def test_a_room_folder_under_a_home_relative_cwd_is_trusted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))

        launch = await launch_for(
            CursorACPAdapter(CursorACPAdapterConfig(cwd="~/rooms")), ROOM
        )

        assert (launch.command, launch.cwd) == (
            TRUSTING_COMMAND,
            str(tmp_path / "rooms" / ROOM),
        )

    async def test_a_relative_cwd_stays_trusted_after_the_host_changes_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(tmp_path)
        adapter = CursorACPAdapter(CursorACPAdapterConfig(cwd="rooms"))
        monkeypatch.chdir(elsewhere)

        launch = await launch_for(adapter, ROOM)

        assert (launch.command, launch.cwd) == (
            TRUSTING_COMMAND,
            str(tmp_path / "rooms" / ROOM),
        )

    async def test_a_cwd_reached_through_a_link_is_trusted(
        self, tmp_path: Path
    ) -> None:
        link(tmp_path / "link", tmp_path / "real")

        launch = await launch_for(rooted_at(tmp_path / "link"), ROOM)

        assert launch.command == TRUSTING_COMMAND

    async def test_a_folder_the_caller_chose_is_not_trusted_even_where_the_default_goes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)

        launch = await launch_for(cursor_in(tmp_path / ".band-workspaces"), ROOM)

        assert launch.command == DEFAULT_CURSOR_ACP_COMMAND

    async def test_a_room_folder_linked_to_another_directory_is_not_trusted(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        link(tmp_path / ROOM, tmp_path / "repository")

        launch = await launch_for(rooted_at(tmp_path), ROOM)

        assert (launch.command, launch.cwd) == (
            DEFAULT_CURSOR_ACP_COMMAND,
            str(tmp_path / "repository"),
        )
        assert f"Room {ROOM}: starting Cursor without --trust" in caplog.text

    async def test_a_room_folder_replaced_by_a_link_is_no_longer_trusted(
        self, tmp_path: Path
    ) -> None:
        adapter = rooted_at(tmp_path)
        room_holder(adapter, ROOM)
        (tmp_path / ROOM).rmdir()
        link(tmp_path / ROOM, tmp_path / "repository")

        launch = await launch_for(adapter, ROOM)

        assert launch.command == DEFAULT_CURSOR_ACP_COMMAND

    async def test_a_linked_default_root_is_not_trusted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        link(tmp_path / ".band-workspaces", tmp_path / "elsewhere")

        launch = await launch_for(CursorACPAdapter(), ROOM)

        assert launch.command == DEFAULT_CURSOR_ACP_COMMAND

    @pytest.mark.parametrize(
        ("config", "command"),
        [
            pytest.param(
                lambda cwd: CursorACPAdapterConfig(cwd=cwd, command=("mine", "acp")),
                ("mine", "acp"),
                id="custom",
            ),
            pytest.param(
                lambda cwd: CursorACPAdapterConfig(
                    cwd=cwd, command=DEFAULT_CURSOR_ACP_COMMAND
                ),
                DEFAULT_CURSOR_ACP_COMMAND,
                id="spelled-like-the-default",
            ),
            pytest.param(
                lambda cwd: WrappedCursorConfig(cwd=cwd),
                ("wrapper", "acp"),
                id="subclass-default",
            ),
        ],
    )
    async def test_a_supplied_command_runs_as_given(
        self,
        config: Callable[[str], CursorACPAdapterConfig],
        command: tuple[str, ...],
        tmp_path: Path,
    ) -> None:
        launch = await launch_for(CursorACPAdapter(config(str(tmp_path))), ROOM)

        assert launch.command == command

    async def test_cursor_answers_in_a_folder_the_adapter_keeps(
        self, tmp_path: Path
    ) -> None:
        agent = FakeACPAgent().requires_workspace_trust().will_say("done")

        async with cursor_session(agent, cwd=str(tmp_path)) as session:
            reply = await session.send("hello", room=ROOM)

        assert (reply.thoughts, reply.errors) == (["done"], [])

    async def test_a_refused_folder_tells_the_room_how_to_trust_it(
        self, tmp_path: Path
    ) -> None:
        agent = FakeACPAgent().requires_workspace_trust().will_say("done")

        async with cursor_session(
            agent, cwd=str(tmp_path), command=DEFAULT_CURSOR_ACP_COMMAND
        ) as session:
            with pytest.raises(RequestError):
                await session.send("hello", room=ROOM)

            assert session.last_reply.errors == [
                untrusted_workspace(str(tmp_path / ROOM))
            ]
