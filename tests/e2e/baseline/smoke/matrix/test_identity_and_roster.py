"""Matrix scenarios: room roster reads — tool-driven and passive-injection.

Two complementary probes:

* ``test_reports_identity_and_roster`` — the agent must use platform tools
  (``band_get_participants`` / ``band_lookup_peers``) to report who is in the
  room and who is invitable. Every expected value is *self-sourced* so assertions
  can't drift (agent name, in-room peer name, out-of-room name from its lookup
  result). Concurrent runs may add other valid invitable peers. The platform
  lists peers by name across everything the owner's account reaches, so the
  agent is sent to the first page listing a test agent rather than to page one.
* ``test_reports_peer_description_from_passive_roster`` — the agent must answer
  from the always-injected participants list alone (no roster tools), including
  the requested peer's exact description beside an in-room decoy.

Three *separate* tolerant assertions over one scoped reply collection in the
tool-driven smoke (an any-of over all three would green on just one). The room
UUID and the user's display name stay out under the floors-only policy.
"""

from __future__ import annotations

import asyncio
import logging
import re

import pytest

from band.client.rest import DEFAULT_REQUEST_OPTIONS, AsyncRestClient
from tests.e2e.baseline.agents import per_adapter
from tests.e2e.baseline.flaky import flaky_model
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.sample_agents import (
    PASSIVE_ROSTER_REPORTING_PROMPT,
    ROSTER_LOOKUP_MAX_PAGES,
    ROSTER_LOOKUP_PAGE_SIZE,
    TOOL_AGENT,
    passive_roster_description_probe,
    roster_probe,
)
from tests.e2e.baseline.smoke.samples.sample_tools import EXECUTION_REPORTING
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.observations.tool_calls import RosterTool
from tests.e2e.baseline.toolkit.observations.tool_results import ToolResults
from tests.e2e.baseline.toolkit.provisioning import (
    NAME_PREFIX,
    ProvisionedAgent,
    ResourceManager,
    agent_rest_client,
)
from tests.e2e.baseline.toolkit.user_ops import UserOps

logger = logging.getLogger(__name__)


def lookup_peer_names(results: ToolResults) -> set[str]:
    """Test-agent names present in actual lookup output, independent of encoding."""
    name_pattern = re.compile(
        rf"[\"']name[\"']\s*:\s*[\"']({re.escape(NAME_PREFIX)}[0-9a-f]+-[a-zA-Z0-9_-]+)[\"']"
    )
    return {name for result in results for name in name_pattern.findall(result.output)}


async def first_page_listing_a_test_agent(
    *, client: AsyncRestClient, room_id: str
) -> int:
    """Return the first page of the agent's own room-scoped peer lookup with a test agent.

    Test agents share a name prefix, so they sort as one block. Other live runs
    grow and shrink it during the turn, but only peers outside it move its start.
    """
    for page in range(1, ROSTER_LOOKUP_MAX_PAGES + 1):
        response = await client.agent_api_peers.list_agent_peers(
            page=page,
            page_size=ROSTER_LOOKUP_PAGE_SIZE,
            not_in_chat=room_id,
            request_options=DEFAULT_REQUEST_OPTIONS,
        )
        if any(peer.name.startswith(NAME_PREFIX) for peer in response.data):
            logger.info("Peer lookup page %s is the first listing a test agent", page)
            return page
        if not response.data:
            raise AssertionError(
                f"the listing of peers the agent can invite to room {room_id} "
                f"ended at page {page} without a test agent"
            )
    raise AssertionError(
        f"no test agent in the first {ROSTER_LOOKUP_MAX_PAGES} pages of peers the "
        f"agent can invite to room {room_id}; the walk stopped at its page cap"
    )


class TestIdentityAndRoster:
    @per_adapter(runs_tool_loop=True, **TOOL_AGENT, **EXECUTION_REPORTING)
    @flaky_model("small-model wording of names is non-deterministic")
    @pytest.mark.timeout(extra=120)  # a turn with two platform-tool reads
    @pytest.mark.asyncio(loop_scope="session")
    async def test_reports_identity_and_roster(
        self,
        agent: ProvisionedAgent,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
        baseline_settings: BaselineSettings,
    ) -> None:
        """The agent names itself, a room member, and an invitable out-of-room peer."""
        member, _invitable = await asyncio.gather(
            resource_manager.provision_agent("member"),
            resource_manager.provision_agent("invitable"),
        )
        room_id = await resource_manager.provision_room(
            title=f"e2e-identity-roster-{agent.adapter_id}",
            participants=[agent.id, member.id],
        )

        # Any test agent on the page is a valid lookup-backed answer; ``invitable``
        # guarantees there is at least one.
        lookup_page = await first_page_listing_a_test_agent(
            client=agent_rest_client(agent, baseline_settings), room_id=room_id
        )

        async with reply_capture(room_id) as capture:
            mark = capture.messages.snapshot()
            mid = await user_ops.send_message(
                room_id,
                roster_probe(lookup_page=lookup_page),
                mention_id=agent.id,
                mention_name=agent.name,
            )
            try:
                replies = await capture.wait_for_reply(mid, agent.id, since=mark)
            except TimeoutError as exc:
                calls, results = await asyncio.gather(
                    capture.tool_calls(sender_id=agent.id),
                    capture.tool_results(sender_id=agent.id),
                )
                raise TimeoutError(
                    f"{exc}; tool calls: {[call.name for call in calls]}; "
                    f"tool results: {[(result.name, result.is_error) for result in results]}"
                ) from exc
            await capture.wait_for_processed(mid, agent.id)
            calls = await capture.tool_calls(sender_id=agent.id)
            lookup_results = (await capture.tool_results(sender_id=agent.id)).named(
                RosterTool.LOOKUP_PEERS
            )

        calls.assert_fired(RosterTool.GET_PARTICIPANTS)
        calls.assert_fired(
            RosterTool.LOOKUP_PEERS, with_args={"page_size": ROSTER_LOOKUP_PAGE_SIZE}
        )
        lookup_results.assert_succeeded(RosterTool.LOOKUP_PEERS)
        offered_names = lookup_peer_names(lookup_results) - {agent.name, member.name}
        assert offered_names, (
            f"agent lookup returned no out-of-room test-agent names from page {lookup_page}; "
            f"lookup calls: {[call.args for call in calls.named(RosterTool.LOOKUP_PEERS)]}"
        )

        # Each self-sourced value asserted separately over the same replies — an any-of
        # over all three would pass on just one.
        replies.assert_contains_any([agent.name])  # identity (only the SDK knows it)
        replies.assert_contains_any([member.name])  # roster (via band_get_participants)
        replies.assert_contains_any(offered_names)  # invitable (via band_lookup_peers)

    @per_adapter(
        runs_tool_loop=True,
        prompt=PASSIVE_ROSTER_REPORTING_PROMPT,
        **EXECUTION_REPORTING,
    )
    @flaky_model("models may paraphrase descriptions or use roster tools")
    @pytest.mark.timeout(extra=120)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_reports_peer_description_from_passive_roster(
        self,
        agent: ProvisionedAgent,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """Report the named peer's exact description with a decoy in the roster."""
        role, decoy = await asyncio.gather(
            resource_manager.provision_agent(
                "role",
                description="Catalogs meteorites recovered from Antarctic glaciers",
            ),
            resource_manager.provision_agent(
                "decoy",
                description="Restores antique clocks with damaged brass gears",
            ),
        )
        room_id = await resource_manager.provision_room(
            title=f"e2e-passive-roster-desc-{agent.adapter_id}",
            participants=[agent.id, role.id, decoy.id],
        )

        async with reply_capture(room_id) as capture:
            mark = capture.messages.snapshot()
            mid = await user_ops.send_message(
                room_id,
                passive_roster_description_probe(role.name),
                mention_id=agent.id,
                mention_name=agent.name,
            )
            replies = await capture.wait_for_reply(mid, agent.id, since=mark)
            # Fresh single-turn room — unscoped is correct. turn_boundary() is a
            # *next*-turn since; using it here would exclude this turn's tool calls.
            calls = await capture.tool_calls(sender_id=agent.id)

        # Tools first: if the model cheated via roster tools, fail for that reason
        # before the description floor (otherwise a missing description masks it).
        assert not calls.fired(RosterTool.GET_PARTICIPANTS), (
            "band_get_participants fired — description must come from the passive roster, "
            f"not a tool; calls={[c.name for c in calls]}"
        )
        assert not calls.fired(RosterTool.LOOKUP_PEERS), (
            "band_lookup_peers fired — description must come from the passive roster, "
            f"not a tool; calls={[c.name for c in calls]}"
        )
        assert any(
            role.name in reply.content and role.description in reply.content
            for reply in replies
        ), (
            f"expected {role.name!r} with its exact description {role.description!r}; "
            f"got {[reply.content for reply in replies]}"
        )
        replies.assert_contains_none([decoy.name, decoy.description])
