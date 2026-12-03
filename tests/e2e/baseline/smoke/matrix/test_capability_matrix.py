"""Grid tests for adapters that expose memory, contacts, or files capabilities.

Every cell comes from a capability filter, never a hard-coded adapter list:
``supports={Capability.MEMORY}`` selects the memory-capable adapters and
``without={Capability.MEMORY}`` the exact complement, so flipping an adapter's
``supports`` in the registry re-balances these tests automatically. Under
fail-never-skip a cell whose backend or key is absent ERRORs with that reason
(e.g. ``GOOGLE_API_KEY`` for gemini) — the honest "not wired up" signal, not a
regression.
"""

from __future__ import annotations

import random
from collections.abc import Awaitable, Callable

import pytest

from band.core.memory_types import MemoryListScope
from band.core.task_types import TaskAssignmentStatus
from band.core.types import Capability
from tests.e2e.baseline.agents import Adapter, per_adapter
from tests.e2e.baseline.flaky import flaky_infra, flaky_model
from tests.e2e.baseline.scorecard import env_gated_skip
from tests.e2e.baseline.settings import BaselineSettings
from tests.e2e.baseline.smoke.samples.sample_agents import (
    CONTACTS_AGENT,
    FILES_AGENT,
    IMAGE_COLORS,
    MEMORY_AGENT,
    TASK_AGENT,
    file_round_trip_instruction,
    image_round_trip_instruction,
    list_contacts_instruction,
    recall_memory_instruction,
    retrieve_memory_instruction,
    solid_color_png,
    store_memory_instruction,
    task_lifecycle_instruction,
    task_read_instruction,
    unique_marker,
)
from tests.e2e.baseline.timeouts import slow_turn_budget
from tests.e2e.baseline.toolkit.capture import CaptureFactory
from tests.e2e.baseline.toolkit.judge import Verdict, format_transcript
from tests.e2e.baseline.toolkit.observations import ContactTool, FileTool, MemoryTool
from tests.e2e.baseline.toolkit.provisioning import (
    AdapterCell,
    ProvisionedAgent,
    ResourceManager,
)
from tests.e2e.baseline.toolkit.user_ops import UserOps

JudgeFn = Callable[..., Awaitable[Verdict]]
REHYDRATION_BUDGET = slow_turn_budget(BaselineSettings().e2e_timeout, barriers=2)

# The file/image cells need a deployment with ``ff_file_transfer`` on; without
# it ``Capability.FILES`` is pruned before a file tool ever reaches the model,
# so they cannot pass. Skips rather than fails (the ``GITHUB_TOKEN`` hosted-auth
# smoke's rationale): on SaaS the flag is off by design, not misconfiguration,
# and no key can turn it on -- this is optional extra coverage over the matrix.
# ``env_gated_skip`` (not a plain ``skipif``) so the scorecard gate reports these
# cells ``na`` rather than "missing" -- on GitHub CI this condition is permanent,
# never a crashed/incomplete lane, so it must never redden the release gate.
requires_file_transfer = env_gated_skip(
    not BaselineSettings().deployment.file_transfer,
    reason="E2E_FILE_TRANSFER is not true (ff_file_transfer is on-prem-only)",
)


# Cursor reports bare success and Antigravity reports labels instead of tool output.
OPAQUE_TOOL_OUTPUT_ADAPTERS = frozenset({Adapter.CURSOR_ACP, Adapter.ANTIGRAVITY_ACP})


# Adapters with a verified real image-vision-passthrough fix -- keep this in
# sync with IMAGE_PASSTHROUGH_SUPPORTED_FRAMEWORK_IDS in
# tests/framework_conformance/test_adapter_conformance.py (that's the unit-level
# source of truth; this list exists only because @per_adapter selects from the
# separate tests.baseline.adapter.Adapter enum, a different registry). Differs
# from that set by: -crewai_flow (its E2E builder is a hardcoded echo flow with
# no Band tool loop, so there's no tool call for this to drive), +copilot_acp,
# +cursor_acp, +omp_acp, and +letta (the ACP bridges wrap/share the same MCP
# engine as opencode, so the unit-level set excludes them as having no probe
# of their own, but the E2E matrix gives each a real live cell). parlant isn't in Adapter at
# all -- confirmed unsupportable, no matrix cell either way.
# test_image_passthrough_adapters_matches_unit_level_set below asserts this
# relationship instead of leaving it to this comment alone.
IMAGE_PASSTHROUGH_ADAPTERS = (
    Adapter.CLAUDE_SDK,
    Adapter.ANTHROPIC,
    Adapter.OPENCODE,
    Adapter.GEMINI,
    Adapter.LANGGRAPH,
    Adapter.AGNO,
    Adapter.STRANDS,
    Adapter.NOOA,
    Adapter.COPILOT_SDK,
    Adapter.COPILOT_ACP,
    Adapter.CURSOR_ACP,
    Adapter.OMP_ACP,
    Adapter.OMP,
    Adapter.CODEX,
    Adapter.PYDANTIC_AI,
    Adapter.CREWAI,
    Adapter.LETTA,
)


# The cross-check against IMAGE_PASSTHROUGH_SUPPORTED_FRAMEWORK_IDS lives in
# tests/framework_conformance/test_adapter_conformance.py, not here: every
# test in this package is gated on E2E_TESTS_ENABLED (see
# tests/e2e/baseline/conftest.py), which would skip a pure offline
# list-equality check right along with the live ones.


class TestCapabilityMatrix:
    @per_adapter(supports={Capability.MEMORY}, **MEMORY_AGENT)
    @flaky_infra("retry a transient live-turn timeout; assertion failures fail loud")
    @pytest.mark.asyncio(loop_scope="session")
    async def test_store_memory_across_memory_adapters(
        self,
        agent: ProvisionedAgent,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """Store an agent-scoped memory through each memory-capable adapter."""
        marker = unique_marker("xmem")
        room_id = await resource_manager.provision_room(
            title=f"e2e-cap-memory-{agent.adapter_id}", participants=[agent.id]
        )
        async with reply_capture(room_id) as capture:
            mid = await user_ops.send_message(
                room_id,
                store_memory_instruction(marker),
                mention_id=agent.id,
                mention_name=agent.name,
            )
            await capture.wait_for_processed(mid, agent.id)
            mem = await capture.memory(
                agent, scope=MemoryListScope.AGENT, content_query=marker
            )

        mem.stored.assert_stored(content=marker)

    @per_adapter(supports={Capability.MEMORY}, **MEMORY_AGENT)
    @flaky_infra("only transient failures")
    @pytest.mark.timeout(extra=120)  # store -> list -> get is a multi-tool turn
    @pytest.mark.asyncio(loop_scope="session")
    async def test_recall_memory_across_memory_adapters(
        self,
        agent: ProvisionedAgent,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """Store, list, and fetch a memory through each memory-capable adapter.

        The fetch-by-id hop is what proves a real read-back: a list alone would also
        pass on a mis-wired read that returns nothing.
        """
        marker = unique_marker("rmem")
        room_id = await resource_manager.provision_room(
            title=f"e2e-cap-recall-{agent.adapter_id}", participants=[agent.id]
        )
        async with reply_capture(room_id) as capture:
            mid = await user_ops.send_message(
                room_id,
                recall_memory_instruction(marker),
                mention_id=agent.id,
                mention_name=agent.name,
            )
            await capture.wait_for_processed(mid, agent.id)
            mem = await capture.memory(
                agent, scope=MemoryListScope.AGENT, content_query=marker
            )

        mem.stored.assert_stored(content=marker)
        mem.calls.assert_list_called()
        mem.calls.assert_get_called()

    @per_adapter(
        supports={Capability.MEMORY},
        **MEMORY_AGENT,
    )
    @flaky_infra("only transient failures")
    @pytest.mark.timeout(extra=REHYDRATION_BUDGET.extra_s)
    @pytest.mark.asyncio(loop_scope="session")
    async def test_memory_survives_adapter_rehydration(
        self,
        cell: AdapterCell,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """A fresh adapter under one identity retrieves a memory from its prior run."""
        marker = unique_marker("rehydratemem")
        identity = await cell.provision(label=f"memory-rejoin-{cell.adapter_id}")
        room_id = await resource_manager.provision_room(
            title=f"e2e-cap-memory-rejoin-{cell.adapter_id}", participants=[identity.id]
        )

        async with cell.run_as(identity), reply_capture(room_id) as capture:
            mid = await user_ops.send_message(
                room_id,
                store_memory_instruction(marker),
                mention_id=identity.id,
                mention_name=identity.name,
            )
            await capture.wait_for_processed(
                mid, identity.id, deadline_s=REHYDRATION_BUDGET.deadline_s
            )
            stored_turn = await capture.memory(identity, scope=MemoryListScope.AGENT)
            store_results = await capture.tool_results(
                sender_id=identity.id, include_memory=True
            )

        store_contents = [
            call.args.get("content")
            for call in stored_turn.calls
            if call.name == MemoryTool.STORE.value
        ]
        assert any(
            isinstance(content, str) and marker in content for content in store_contents
        ), f"store tool input lost the exact marker {marker!r}: {store_contents}"
        store_results.assert_succeeded(MemoryTool.STORE.value)
        persisted_contents = [record.content for record in stored_turn.stored]
        assert any(marker in content for content in persisted_contents), (
            f"persisted memory lost the exact marker {marker!r}: {persisted_contents}; "
            f"store results: {[result.output for result in store_results.named(MemoryTool.STORE.value)]}"
        )

        retrieval_room_id = await resource_manager.provision_room(
            title=f"e2e-cap-memory-retrieve-{cell.adapter_id}",
            participants=[identity.id],
        )
        async with cell.run_as(identity), reply_capture(retrieval_room_id) as capture:
            mid = await user_ops.send_message(
                retrieval_room_id,
                retrieve_memory_instruction(marker),
                mention_id=identity.id,
                mention_name=identity.name,
            )
            replies = await capture.wait_for_reply(
                mid, identity.id, deadline_s=REHYDRATION_BUDGET.deadline_s
            )
            mem = await capture.memory(
                identity,
                scope=MemoryListScope.AGENT,
                content_query=marker,
            )
            results = await capture.tool_results(
                sender_id=identity.id, include_memory=True
            )

        # Assert the *effect* of the rehydrated recall, not how an adapter narrated it:
        # the marker coming back in the reply is what proves the fresh run reached the
        # prior run's memory. Requiring a specific ``content_query`` argument in the
        # narrated tool call instead made this hostage to per-adapter narration timing
        # (opencode reports a tool call once, on the first frame it sees, which for a
        # PENDING frame carries no arguments yet) and to whether the model chose to
        # filter server-side rather than list and read.
        replies.assert_contains_exact(marker)
        mem.calls.assert_list_called()
        mem.calls.assert_get_called()
        mem.stored.assert_stored(content=marker)
        # The checks above prove the tools fired and a matching record exists in the
        # store independently -- neither proves band_get_memory's own tool_result
        # actually carried it back during this turn. Assert that directly, where the
        # runtime reports tool output at all.
        reported = None if cell.adapter_id in OPAQUE_TOOL_OUTPUT_ADAPTERS else marker
        results.assert_succeeded(MemoryTool.GET.value, output_contains=reported)

    @per_adapter(supports={Capability.CONTACTS}, **CONTACTS_AGENT)
    @flaky_infra("retry a transient live-turn timeout; assertion failures fail loud")
    @pytest.mark.asyncio(loop_scope="session")
    async def test_list_contacts_across_contacts_adapters(
        self,
        agent: ProvisionedAgent,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """Every contacts-capable adapter can list contacts through the platform."""
        room_id = await resource_manager.provision_room(
            title=f"e2e-cap-contacts-{agent.adapter_id}", participants=[agent.id]
        )
        async with reply_capture(room_id) as capture:
            mid = await user_ops.send_message(
                room_id,
                list_contacts_instruction(),
                mention_id=agent.id,
                mention_name=agent.name,
            )
            await capture.wait_for_processed(mid, agent.id)
            calls = await capture.tool_calls(sender_id=agent.id)

        calls.assert_fired(ContactTool.LIST.value)

    @per_adapter(supports={Capability.TASKS}, **TASK_AGENT)
    @flaky_model(
        "six sequential tool calls across two turns is a lot to hold to exactly;"
        " a capable model (esp. a smaller/free one) occasionally drops one"
    )
    @pytest.mark.asyncio(loop_scope="session")
    async def test_task_lifecycle_across_task_adapters(
        self,
        agent: ProvisionedAgent,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """Every task-capable adapter can drive the full task-board tool set: create,
        claim, complete, then list/get/get-history/get-board."""
        marker = unique_marker("xtask")
        room_id = await resource_manager.provision_room(
            title=f"e2e-cap-tasks-{agent.adapter_id}", participants=[agent.id]
        )
        async with reply_capture(room_id) as capture:
            create_mid = await user_ops.send_message(
                room_id,
                task_lifecycle_instruction(marker),
                mention_id=agent.id,
                mention_name=agent.name,
            )
            await capture.wait_for_processed(create_mid, agent.id)

            read_mid = await user_ops.send_message(
                room_id,
                task_read_instruction(),
                mention_id=agent.id,
                mention_name=agent.name,
            )
            await capture.wait_for_processed(read_mid, agent.id)
            calls = await capture.task_calls(sender_id=agent.id)

        calls.assert_create_called(subject=marker)
        calls.assert_update_called(status=TaskAssignmentStatus.IN_PROGRESS.value)
        calls.assert_update_called(status=TaskAssignmentStatus.COMPLETED.value)
        calls.assert_list_called()
        calls.assert_get_called()
        calls.assert_get_history_called()
        calls.assert_get_board_called()

    @per_adapter(supports={Capability.FILES}, **FILES_AGENT)
    @requires_file_transfer
    @flaky_infra("retry a transient live-turn timeout; assertion failures fail loud")
    @pytest.mark.timeout(extra=120)  # upload -> list -> read is a multi-tool turn
    @pytest.mark.asyncio(loop_scope="session")
    async def test_file_round_trip_across_files_adapters(
        self,
        agent: ProvisionedAgent,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """Each files-capable adapter can send, discover, and read a room file."""
        marker = unique_marker("file")
        room_id = await resource_manager.provision_room(
            title=f"e2e-cap-files-{agent.adapter_id}", participants=[agent.id]
        )
        async with reply_capture(room_id) as capture:
            mid = await user_ops.send_message(
                room_id,
                file_round_trip_instruction(marker),
                mention_id=agent.id,
                mention_name=agent.name,
            )
            replies = await capture.wait_for_reply(mid, agent.id)
            calls = await capture.tool_calls(sender_id=agent.id)
            results = await capture.tool_results(sender_id=agent.id)

        calls.assert_fired(FileTool.SEND.value)
        calls.assert_fired(FileTool.LIST.value)
        calls.assert_fired(FileTool.READ.value)
        results.assert_succeeded(FileTool.SEND.value)
        results.assert_succeeded(FileTool.LIST.value)
        results.assert_succeeded(FileTool.READ.value, output_contains=marker)
        replies.assert_contains_any([marker])

    @per_adapter(*IMAGE_PASSTHROUGH_ADAPTERS, **FILES_AGENT)
    @requires_file_transfer
    @flaky_infra("retry a transient live-turn timeout; assertion failures fail loud")
    @pytest.mark.timeout(extra=120)  # upload -> list -> read -> vision reply
    @pytest.mark.asyncio(loop_scope="session")
    async def test_image_vision_passthrough_across_adapters(
        self,
        agent: ProvisionedAgent,
        resource_manager: ResourceManager,
        reply_capture: CaptureFactory,
        judge: JudgeFn,
    ) -> None:
        """Each adapter with a verified image-passthrough fix can actually SEE an
        image a peer shared in the room, not just degrade it to descriptive text.

        The platform's file-upload endpoint is agent-scoped (no user-side upload),
        so a peer agent -- not UserOps -- plays "someone already shared a file
        here": PeerActor.send_file uploads a solid-color PNG built by
        solid_color_png() (pure stdlib, no Pillow dependency) and mentions the
        agent under test. The color is randomized per run and judged against
        ground truth, so a model can't pass by reflexively guessing a common
        default without actually looking at the pixels.
        """
        color = random.choice(sorted(IMAGE_COLORS))
        image = solid_color_png(color)

        bystander = await resource_manager.provision_agent(
            f"image-sender-{agent.adapter_id}"
        )
        room_id = await resource_manager.provision_room(
            title=f"e2e-cap-image-{agent.adapter_id}",
            participants=[agent.id, bystander.id],
        )
        async with reply_capture(room_id) as capture:
            mid = await resource_manager.peer(bystander).send_file(
                room_id,
                image,
                filename="swatch.png",
                content_type="image/png",
                caption=image_round_trip_instruction(),
                mention_id=agent.id,
                mention_name=agent.name,
            )
            replies = await capture.wait_for_reply(mid, agent.id)
            calls = await capture.tool_calls(sender_id=agent.id)
            results = await capture.tool_results(sender_id=agent.id)

        calls.assert_fired(FileTool.LIST.value)
        calls.assert_fired(FileTool.READ.value)
        results.assert_succeeded(FileTool.LIST.value)
        results.assert_succeeded(FileTool.READ.value)

        verdict = await judge(
            criteria=(
                f"An agent was shown an image whose single dominant color is "
                f"{color} (RGB {IMAGE_COLORS[color]}). It was asked to identify "
                "that color in one word and reply with just it. Pass if the "
                "reply names that exact color or an unambiguous close synonym "
                "(e.g. 'crimson' for red, 'violet' for purple). Fail if the "
                "reply names a clearly different color, describes the image as "
                "unreadable or inaccessible, or otherwise shows it did not "
                "actually see the image content."
            ),
            transcript=replies,
        )
        assert verdict.passed, f"{verdict.reasoning}\n{format_transcript(replies)}"

    @per_adapter(without={Capability.MEMORY})
    @flaky_infra("retry a transient live-turn timeout; assertion failures fail loud")
    @pytest.mark.asyncio(loop_scope="session")
    async def test_reply_across_non_memory_adapters(
        self,
        agent: ProvisionedAgent,
        resource_manager: ResourceManager,
        user_ops: UserOps,
        reply_capture: CaptureFactory,
    ) -> None:
        """The complement — adapters that do not advertise memory — still handle a turn.

        Same filter mechanism, inverted: ``without={Capability.MEMORY}`` yields exactly
        the adapters the memory test does not, with no overlap and no hard-coded ids.
        """
        room_id = await resource_manager.provision_room(
            title=f"e2e-cap-nomemory-{agent.adapter_id}", participants=[agent.id]
        )
        async with reply_capture(room_id) as capture:
            trigger = await user_ops.send_message(
                room_id,
                "Please reply with a short greeting.",
                mention_id=agent.id,
                mention_name=agent.name,
            )
            replies = await capture.wait_for_reply(trigger, agent.id)

        replies.assert_present(what=f"a reply from {agent.adapter_id}")
