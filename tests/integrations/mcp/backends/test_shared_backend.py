"""TestSharedBandMCPBackend"""

from __future__ import annotations

import asyncio
from http import HTTPStatus

import httpx
import pytest

from band.integrations.mcp import (
    BandMCPBackendStoppedError,
    BandMCPTransport,
    SharedBandMCPBackend,
)
from tests.integrations.mcp.backends.kit import ONE_TOOL, one_tool_settings
from tests.mcpbackends import FakeBandMCPBackend, backends_created_by
from tests.mcpclient import crash_backend, served_tool_names


class TestSharedBandMCPBackend:
    async def test_concurrent_first_uses_start_one_backend(self) -> None:
        """The start suspends, so the second use arrives while it is running."""

        async def suspending_start() -> FakeBandMCPBackend:
            await asyncio.sleep(0)
            return FakeBandMCPBackend()

        with backends_created_by(then=suspending_start) as starts:
            async with SharedBandMCPBackend(one_tool_settings) as owner:
                first, second = await asyncio.gather(owner.ensure(), owner.ensure())

        assert first is second
        assert len(starts.requested) == 1

    async def test_a_crashed_backend_is_replaced_by_a_live_one(self) -> None:
        async with SharedBandMCPBackend(one_tool_settings) as owner:
            await owner.ensure()
            crashed = await crash_backend(owner)

            replacement = await owner.ensure()

            url = replacement.endpoint(BandMCPTransport.HTTP)
            assert replacement is not crashed
            assert crashed.endpoint(BandMCPTransport.HTTP) != url
            # The replacement still accepts the headers its consumers hold.
            assert await served_tool_names(url, headers=crashed.headers) == {
                ONE_TOOL.name
            }

    async def test_each_owner_mints_its_own_token(self) -> None:
        """One adapter's headers must not open another adapter's server."""
        async with (
            SharedBandMCPBackend(one_tool_settings) as first,
            SharedBandMCPBackend(one_tool_settings) as second,
            httpx.AsyncClient() as http,
        ):
            first_backend, second_backend = await first.ensure(), await second.ensure()

            response = await http.post(
                second_backend.endpoint(BandMCPTransport.HTTP),
                headers=first_backend.headers,
            )

        assert response.status_code == HTTPStatus.UNAUTHORIZED

    async def test_a_replacement_avoids_the_dead_servers_port(self) -> None:
        with backends_created_by() as starts:
            async with SharedBandMCPBackend(one_tool_settings) as owner:
                dead = await owner.ensure()
                dead.is_running = False

                await owner.ensure()

        assert starts.avoided == [None, dead.local_server.port]
        assert dead.stop_calls == 1

    async def test_a_failed_start_holds_nothing_and_the_next_use_retries(self) -> None:
        with backends_created_by(OSError("no free port")):
            async with SharedBandMCPBackend(one_tool_settings) as owner:
                with pytest.raises(OSError):
                    await owner.ensure()

                assert owner.current is None
                assert await owner.ensure() is owner.current

    async def test_a_failed_replacement_keeps_the_dead_backend_for_the_next_use(
        self,
    ) -> None:
        dead = FakeBandMCPBackend()
        with backends_created_by(dead, OSError("no free port")) as starts:
            async with SharedBandMCPBackend(one_tool_settings) as owner:
                await owner.ensure()
                dead.is_running = False

                with pytest.raises(OSError):
                    await owner.ensure()
                assert owner.current is dead

                assert await owner.ensure() is not dead

        assert starts.avoided[1:] == [dead.local_server.port] * 2

    async def test_a_final_close_refuses_every_use_until_reopened(self) -> None:
        with backends_created_by():
            owner = SharedBandMCPBackend(one_tool_settings)
            async with owner:
                await owner.ensure()
            with pytest.raises(BandMCPBackendStoppedError):
                await owner.ensure()

            await owner.close(final=False)
            with pytest.raises(BandMCPBackendStoppedError):
                await owner.ensure()

            await owner.reopen()
            assert await owner.ensure() is owner.current
            await owner.close(final=True)

    async def test_a_non_final_close_lets_the_next_use_start_afresh(self) -> None:
        with backends_created_by() as starts:
            async with SharedBandMCPBackend(one_tool_settings) as owner:
                closed = await owner.ensure()
                await owner.close(final=False)

                fresh = await owner.ensure()

        assert fresh is not closed
        assert closed.stop_calls == 1
        assert len(starts.requested) == 2

    async def test_a_close_behind_an_in_flight_start_stops_what_it_started(
        self,
    ) -> None:
        """The start holds the lock; the final close waits for it, then stops
        the backend it produced, and a use queued after the close is refused."""
        started = FakeBandMCPBackend()
        release_start = asyncio.Event()

        async def slow_start() -> FakeBandMCPBackend:
            await release_start.wait()
            return started

        with backends_created_by(then=slow_start):
            owner = SharedBandMCPBackend(one_tool_settings)
            first_use = asyncio.create_task(owner.ensure())
            await asyncio.sleep(0)
            shutdown = asyncio.create_task(owner.close(final=True))
            late_use = asyncio.create_task(owner.ensure())
            await asyncio.sleep(0)
            release_start.set()

            first, _, late = await asyncio.gather(
                first_use, shutdown, late_use, return_exceptions=True
            )

        assert first is started
        assert started.stop_calls == 1
        assert isinstance(late, RuntimeError)

    async def test_a_slow_stop_never_holds_up_the_next_use(self) -> None:
        stop_started, stop_release = asyncio.Event(), asyncio.Event()
        stopping = FakeBandMCPBackend(
            stop_started=stop_started, stop_release=stop_release
        )
        with backends_created_by(stopping):
            async with SharedBandMCPBackend(one_tool_settings) as owner:
                await owner.ensure()
                shutdown = asyncio.create_task(owner.close(final=False))
                await stop_started.wait()

                replacement = await asyncio.wait_for(owner.ensure(), timeout=1)

                stop_release.set()
                await shutdown

        assert replacement is not stopping
