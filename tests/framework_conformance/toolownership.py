"""What keeps a delayed tool call off the next turn, for each exported adapter.

An adapter names the tests that prove it, or is exempt with a reason. Naming
them needs no optional package, so an adapter left out fails in every lane;
the tests themselves run in the lane that has the adapter's extra.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from pathlib import Path

ACP = "tests/integrations/acp/toolownership"
ACP_TESTS = (
    f"{ACP}/test_delayed_call.py::TestDelayedCall::test_a_call_sent_after_the_stop_is_refused_while_the_successor_works",
    f"{ACP}/test_held_approval.py::TestHeldApproval::test_a_decision_released_after_replacement_grants_only_the_successor",
)
OVERLAPPING = "tests/framework_conformance/test_overlapping_turns.py::TestOverlappingTurns::test_a_turn_resumed_after_another_ran_still_uses_its_own_tools"

OWNERSHIP_TESTS: dict[str, tuple[str, ...]] = {
    "ACPClientAdapter": ACP_TESTS,
    "AntigravityACPAdapter": (
        *ACP_TESTS,
        "tests/adapters/antigravity_acp/test_permission_stopping.py::TestAntigravityPermissionStopping::test_a_callback_is_declined_while_cancellation_is_pending",
    ),
    "CopilotACPAdapter": ACP_TESTS,
    "CursorACPAdapter": (
        *ACP_TESTS,
        "tests/integrations/acp/roomownership/test_cursor_recovered_turn.py::TestCursorRecoveredTurn",
    ),
    "OmpACPAdapter": ACP_TESTS,
    "AgnoAdapter": (OVERLAPPING,),
    "AnthropicAdapter": (OVERLAPPING,),
    "ClaudeSDKAdapter": (
        "tests/integrations/claude_sdk/dedup/test_captured_worker_origin.py::TestCapturedWorkerOrigin::test_tools_replacement_does_not_rebind_an_accepted_worker",
        "tests/adapters/claude_sdk/activity/test_background.py::TestClaudeBackgroundOrigins::test_old_mcp_and_selective_stop_preserve_the_new_foreground",
    ),
    "CodexAdapter": (
        "tests/adapters/codex/test_native_turn_ownership.py::TestNativeTurnOwnership::test_a_late_item_is_not_charged_to_the_next_turn",
        "tests/adapters/codex/test_native_turn_ownership.py::TestNativeTurnOwnership::test_a_running_turn_refuses_requests_from_another_native_turn",
    ),
    "CopilotSDKAdapter": (
        "tests/adapters/copilot_sdk/test_callback_ownership.py::TestCallbackOwnership::test_a_replaced_sessions_handler_cannot_reach_the_next_turn",
    ),
    "CrewAIAdapter": (
        "tests/adapters/crewai/worker/test_native_settlement.py::TestNativeSettlement::test_cancelled_consumer_retains_sdk_and_rejects_late_tools",
    ),
    "CrewAIFlowAdapter": (
        "tests/adapters/crewai/worker/test_flow_admission.py::TestFlowAdmission::test_completed_turn_rejects_both_saved_tool_entry_points",
    ),
    "GeminiAdapter": (OVERLAPPING,),
    "GoogleADKAdapter": (OVERLAPPING,),
    "LangGraphAdapter": (OVERLAPPING,),
    "LettaAdapter": (
        "tests/adapters/letta/unconfirmed/test_final_delivery.py::TestFinalDelivery::test_a_late_call_is_refused_and_the_reply_sent_once",
    ),
    "NooaAdapter": (
        "tests/adapters/nooa/test_turn_ownership.py::TestTurnOwnership::test_work_left_running_by_one_turn_cannot_act_in_the_next",
    ),
    "OmpAdapter": (
        "tests/adapters/omp/test_turn_ownership.py::TestTurnOwnership::test_cancelled_background_turn_cannot_own_next_reply",
    ),
    "OpencodeAdapter": (
        "tests/adapters/opencode/turns/test_callownership.py::TestCallOwnership::test_a_stopped_turns_call_is_refused_and_the_successors_served",
        "tests/adapters/opencode/turns/test_reportownership.py::TestReportOwnership::test_a_late_result_is_not_charged_to_the_next_turn",
    ),
    "ParlantAdapter": (
        "tests/integrations/parlant/activity/test_pluginownership.py::TestPluginBodyOwnership::test_old_engine_context_uses_original_tools_after_session_rebinding",
    ),
    "PydanticAIAdapter": (OVERLAPPING,),
    "SlackAdapter": (
        "tests/integrations/slack/test_progress_authority.py::TestProgressAuthority",
    ),
    "StrandsAdapter": (OVERLAPPING,),
}

#: Adapters that route no local model's tool calls, and why.
EXEMPT: dict[str, str] = {
    "A2AAdapter": "relays to a remote agent, which never receives Band tools",
    "A2AGatewayAdapter": "serves Band peers to outside callers; each request "
    "has its own lifetime",
    "BandACPServerAdapter": "serves an editor's requests; it runs no model",
}

#: The ACP checks a preset may not replace; ``_accept_tool_origin`` is its hook.
MANDATORY_ACP_CHECKS = (
    "_admitted_tools",
    "_install_turn_handlers",
    "_mcp_settings",
    "_owns_route",
    "_prompt_is_live",
    "_serving",
    "_while_prompting",
)


def classification_errors(
    exported: Iterable[str],
    owned: Mapping[str, object] = OWNERSHIP_TESTS,
    exempt: Mapping[str, object] = EXEMPT,
) -> set[str]:
    """Each way the registries fail to classify ``exported`` exactly once."""
    names = set(exported)
    return {
        *(f"{name}: not classified" for name in names - owned.keys() - exempt.keys()),
        *(f"{name}: classified twice" for name in owned.keys() & exempt.keys()),
        *(f"{name}: not exported" for name in (owned.keys() | exempt.keys()) - names),
    }


def replaced_acp_checks(preset: type, base: type) -> set[str]:
    """The mandatory checks ``preset`` does not inherit from ``base``."""
    return {
        name
        for name in MANDATORY_ACP_CHECKS
        if getattr(preset, name) is not getattr(base, name)
    }


def names_a_test(node_id: str, root: Path) -> bool:
    """Whether ``path::Class::test`` names a test that exists under ``root``."""
    path, *names = node_id.split("::")
    if not (root / path).is_file():
        return False
    body: list[ast.stmt] = ast.parse((root / path).read_text(encoding="utf-8")).body
    for name in names:
        found = next(
            (
                item
                for item in body
                if isinstance(
                    item, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
                )
                and item.name == name
            ),
            None,
        )
        if found is None:
            return False
        body = found.body
    return True
