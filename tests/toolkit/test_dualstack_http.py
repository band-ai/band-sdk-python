"""Check loopback allocation when one address family already owns a port."""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Awaitable, Callable

import httpx
import pytest

from tests.toolkit.dualstack import IPV4, IPV6, dualstack_http


class TestDualstackHTTP:
    async def test_releases_the_partial_pair_and_tries_another_port(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        start_server = asyncio.start_server
        ipv6_servers: list[asyncio.Server] = []

        async def collide_once(
            handler: Callable[
                [asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]
            ],
            host: str,
            port: int,
        ) -> asyncio.Server:
            # Pin the kernel's otherwise nondeterministic second-bind collision.
            if host == "127.0.0.1" and len(ipv6_servers) == 1:
                raise OSError(errno.EADDRINUSE, "Address already in use")
            server = await start_server(handler, host, port)
            if host == "::1":
                ipv6_servers.append(server)
            return server

        monkeypatch.setattr(asyncio, "start_server", collide_once)
        async with (
            dualstack_http(ipv4=IPV4.encode(), ipv6=IPV6.encode()) as loopback,
            httpx.AsyncClient(trust_env=False) as client,
        ):
            assert len(ipv6_servers) >= 2
            *abandoned, live = ipv6_servers
            assert all(not server.sockets for server in abandoned)
            assert live.sockets
            assert (await client.get(f"http://127.0.0.1:{loopback.port}")).text == IPV4
            assert (await client.get(f"http://[::1]:{loopback.port}")).text == IPV6

        assert not live.sockets
