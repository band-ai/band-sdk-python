"""Cleanup outlasts a process that refuses access while it is exiting."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import psutil
import pytest

from band.integrations.omp.rpc import OmpProcessError
from band.integrations.omp.rpc.client import PROCESS_EXIT_TIMEOUT_S
from band.integrations.omp.rpc.custody import process_is_alive
from band.integrations.omp.rpc.scope import OmpProcessScope
from tests.integrations.omp.rpc.gate import (
    ProcessGate,
    kill_gate_processes,
    unrelated_gate_child,
)
from tests.integrations.omp.rpc.pidkit import ExitingProcess, UnkillableProcess
from tests.integrations.omp.rpc.processes import owned_rpc_process
from tests.integrations.omp.rpc.spawn import ClientFactory
from tests.integrations.omp.scenarios import PeerScenario

Cleanup = Callable[[asyncio.subprocess.Process, list[psutil.Process]], None]


def close_scope(
    root: asyncio.subprocess.Process, processes: list[psutil.Process]
) -> None:
    scope = OmpProcessScope()
    scope.processes.update(processes)
    scope.close(root, PROCESS_EXIT_TIMEOUT_S)


def close_gate(
    root: asyncio.subprocess.Process, processes: list[psutil.Process]
) -> None:
    kill_gate_processes(processes)


class TestExitingProcesses:
    @pytest.mark.parametrize(
        "kill_is_denied", [False, True], ids=["wait-denied", "kill-denied"]
    )
    @pytest.mark.parametrize(
        "cleanup", [close_scope, close_gate], ids=["scope", "gate"]
    )
    async def test_cleanup_finishes_when_an_exiting_process_refuses_access(
        self,
        client_factory: ClientFactory,
        process_gate: ProcessGate,
        cleanup: Cleanup,
        kill_is_denied: bool,
    ) -> None:
        client = await client_factory(PeerScenario.STANDARD_TURN)
        root = owned_rpc_process(client)
        await client.close()
        async with unrelated_gate_child(process_gate) as child:
            exiting = ExitingProcess(child.process.pid, kill_is_denied=kill_is_denied)

            await asyncio.to_thread(cleanup, root, [exiting])

            assert not await asyncio.to_thread(process_is_alive, child.process)

    async def test_a_process_that_denies_the_kill_and_lives_is_reported(
        self, client_factory: ClientFactory, process_gate: ProcessGate
    ) -> None:
        client = await client_factory(PeerScenario.STANDARD_TURN)
        root = owned_rpc_process(client)
        await client.close()
        scope = OmpProcessScope()
        async with unrelated_gate_child(process_gate) as child:
            scope.processes.add(UnkillableProcess(child.process.pid))

            with pytest.raises(OmpProcessError, match="survived cleanup"):
                await asyncio.to_thread(scope.close, root, 0)

            assert await asyncio.to_thread(process_is_alive, child.process)
