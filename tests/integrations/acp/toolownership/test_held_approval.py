"""An approval decided after its turn stopped grants nothing and says nothing."""

from __future__ import annotations

import pytest

from tests.integrations.acp.acp_toolkit import (
    DEFAULT_ROOM,
    FakeACPAgent,
    started_acp_adapter,
)
from tests.integrations.acp.toolownership.approvals import (
    APPROVAL_ROUTES,
    ApprovalRoute,
    HeldDecisions,
)
from tests.integrations.acp.toolownership.kit import (
    HeldPrompts,
    prompted,
    stop_confirmed,
)
from tests.toolkit.tasks import background

pytestmark = pytest.mark.timeout(60)


@pytest.fixture(params=list(APPROVAL_ROUTES.values()), ids=list(APPROVAL_ROUTES))
def route(request: pytest.FixtureRequest) -> ApprovalRoute:
    return request.param


@pytest.mark.parametrize("inject", [True, False], ids=["injected", "not-injected"])
class TestHeldApproval:
    async def test_a_decision_released_after_replacement_grants_only_the_successor(
        self, route: ApprovalRoute, inject: bool
    ) -> None:
        agent = FakeACPAgent()
        prompts, decisions = HeldPrompts(agent), HeldDecisions()
        adapter = route.build(decisions, {"inject_band_tools": inject})
        async with (
            started_acp_adapter(adapter, agent) as acp,
            prompted(acp, prompts, "first") as first,
            background(route.ask(acp, first)) as stale,
        ):
            await decisions.gates[0].received.wait()
            await stop_confirmed(acp, first)
            async with prompted(acp, prompts, "second") as second:
                decisions.gates[0].release.set()
                decisions.gates[1].release.set()
                late, current = await stale, await route.ask(acp, second)
                await second.finish()

        assert (route.granted(late), route.granted(current)) == (False, True)
        assert first.tools.reply.permissions == []

    async def test_a_request_made_while_the_stop_is_pending_reaches_no_human(
        self, route: ApprovalRoute, inject: bool
    ) -> None:
        agent = FakeACPAgent()
        prompts, decisions = HeldPrompts(agent), HeldDecisions()
        adapter = route.build(decisions, {"inject_band_tools": inject})
        async with (
            started_acp_adapter(adapter, agent) as acp,
            prompted(acp, prompts, "first") as first,
        ):
            adapter.backend_turns.cancel(DEFAULT_ROOM)
            late = await route.ask(acp, first)
            await first.finish()

        assert not route.granted(late)
        assert decisions.asked == []

    async def test_a_refusal_decided_after_the_stop_posts_no_notice(
        self, route: ApprovalRoute, inject: bool
    ) -> None:
        agent = FakeACPAgent()
        prompts = HeldPrompts(agent)
        decisions = HeldDecisions(decide=lambda options: None)
        adapter = route.build(decisions, {"inject_band_tools": inject})
        async with (
            started_acp_adapter(adapter, agent) as acp,
            prompted(acp, prompts, "first") as first,
            background(route.ask(acp, first)) as stale,
        ):
            await decisions.gates[0].received.wait()
            adapter.backend_turns.cancel(DEFAULT_ROOM)
            decisions.gates[0].release.set()
            late = await stale
            await first.finish()

        assert not route.granted(late)
        assert first.tools.reply.permissions == []

    async def test_a_refusal_decided_in_time_is_narrated_once(
        self, route: ApprovalRoute, inject: bool
    ) -> None:
        agent = FakeACPAgent()
        prompts = HeldPrompts(agent)
        decisions = HeldDecisions(decide=lambda options: None)
        decisions.gates[0].release.set()
        adapter = route.build(decisions, {"inject_band_tools": inject})
        async with (
            started_acp_adapter(adapter, agent) as acp,
            prompted(acp, prompts, "first") as first,
        ):
            answer = await route.ask(acp, first)
            await first.finish()

        assert not route.granted(answer)
        assert len(first.tools.reply.permissions) == 1
