"""A Band tool call delayed past its turn's stop never reaches the next turn."""

from __future__ import annotations

import pytest

from band.integrations.mcp import BandMCPTransport
from tests.integrations.acp.acp_toolkit import (
    TranscriptTools,
    acp_adapter,
    fake_agent_config,
)
from tests.integrations.acp.acp_toolkit.agent import Gate
from tests.integrations.acp.toolownership.kit import (
    HeldPrompts,
    agent_on,
    band_server,
    prompted,
    send_message,
    stop_confirmed,
    texts,
)
from tests.mcpclient import advertised_session
from tests.toolkit.tasks import background

pytestmark = pytest.mark.timeout(60)


class HeldSend(TranscriptTools):
    """Room tools whose message post waits at ``sending``."""

    def __init__(self) -> None:
        super().__init__()
        self.sending = Gate()

    async def send_message(self, *args: object, **kwargs: object) -> object:
        await self.sending.hold()
        return await super().send_message(*args, **kwargs)


@pytest.mark.parametrize("transport", list(BandMCPTransport))
class TestDelayedCall:
    async def test_a_call_sent_after_the_stop_is_refused_while_the_successor_works(
        self, transport: BandMCPTransport
    ) -> None:
        agent = agent_on(transport)
        prompts = HeldPrompts(agent)
        async with (
            acp_adapter(agent, fake_agent_config(inject_band_tools=True)) as acp,
            prompted(acp, prompts, "first") as first,
            advertised_session(band_server(agent, first.session_id)) as late,
        ):
            await stop_confirmed(acp, first)
            async with (
                prompted(acp, prompts, "second") as second,
                advertised_session(band_server(agent, second.session_id)) as current,
            ):
                refused = await send_message(late, "late")
                served = await send_message(current, "current")
                await second.finish()

        assert (refused.isError, served.isError) == (True, False)
        assert texts([first, second]) == [[], ["current"]]

    async def test_a_call_held_at_the_lookup_is_refused_after_the_stop(
        self, transport: BandMCPTransport, lookup_gate: Gate
    ) -> None:
        agent = agent_on(transport)
        prompts = HeldPrompts(agent)
        async with (
            acp_adapter(agent, fake_agent_config(inject_band_tools=True)) as acp,
            prompted(acp, prompts, "first") as first,
            advertised_session(band_server(agent, first.session_id)) as late,
            background(send_message(late, "late")) as calling,
        ):
            await lookup_gate.received.wait()
            await stop_confirmed(acp, first)
            async with (
                prompted(acp, prompts, "second") as second,
                advertised_session(band_server(agent, second.session_id)) as current,
            ):
                lookup_gate.release.set()
                refused = await calling
                served = await send_message(current, "current")
                await second.finish()

        assert (refused.isError, served.isError) == (True, False)
        assert texts([first, second]) == [[], ["current"]]

    async def test_an_admitted_call_finishes_once_under_its_original_turn(
        self, transport: BandMCPTransport
    ) -> None:
        agent = agent_on(transport)
        prompts = HeldPrompts(agent)
        held = HeldSend()
        async with (
            acp_adapter(agent, fake_agent_config(inject_band_tools=True)) as acp,
            prompted(acp, prompts, "first", tools=held) as first,
            advertised_session(band_server(agent, first.session_id)) as admitted,
            background(send_message(admitted, "admitted")) as calling,
        ):
            await held.sending.received.wait()
            await stop_confirmed(acp, first)
            async with (
                prompted(acp, prompts, "second") as second,
                advertised_session(band_server(agent, second.session_id)) as current,
            ):
                held.sending.release.set()
                finished = await calling
                served = await send_message(current, "current")
                await second.finish()

        assert (finished.isError, served.isError) == (False, False)
        assert texts([first, second]) == [["admitted"], ["current"]]
        assert (first.tools.turn.replied, second.tools.turn.replied) == (True, True)
