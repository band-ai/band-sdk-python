"""The two ways an ACP agent asks for approval, driven the same way."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from acp.schema import (
    ElicitationFormSessionMode,
    ElicitationSchema,
    ElicitationStringPropertySchema,
    ToolCallUpdate,
)

from band.adapters.omp_acp import OmpACPAdapter, OmpACPAdapterConfig
from band.integrations.acp.client_adapter import (
    ACPClientAdapter,
    ACPClientAdapterConfig,
    ACPPermissionRequest,
)
from band.integrations.acp.permissions import select_allow_option_id
from band.integrations.omp import OMP_FORM_APPROVE, OMP_FORM_DENY
from tests.integrations.acp.acp_toolkit import AcpSession
from tests.integrations.acp.acp_toolkit.agent import Gate, allow_or_reject
from tests.integrations.acp.toolownership.kit import PromptedTurn

DENIED = None


@dataclass
class HeldDecisions:
    """A permission resolver whose decisions each wait at their own gate."""

    decide: Callable[[object], str | None] = select_allow_option_id
    gates: list[Gate] = field(default_factory=lambda: [Gate(), Gate()])
    asked: list[str] = field(default_factory=list)

    async def __call__(self, request: ACPPermissionRequest) -> str | None:
        gate = self.gates[len(self.asked)]
        self.asked.append(request.session_id)
        await gate.hold()
        return self.decide(request.options)


@dataclass(frozen=True)
class ApprovalRoute:
    """How one kind of agent asks for approval, and whether it was granted."""

    build: Callable[..., ACPClientAdapter]
    ask: Callable[[AcpSession, PromptedTurn], Any]
    granted: Callable[[Any], bool]


def _permission_adapter(
    resolver: HeldDecisions, settings: Mapping[str, Any]
) -> ACPClientAdapter:
    return ACPClientAdapter(
        ACPClientAdapterConfig(command="fake-agent", **settings),
        resolve_permission=resolver,
    )


async def _ask_permission(acp: AcpSession, turn: PromptedTurn) -> Any:
    return await acp.agent.ask_permission(
        turn.session_id,
        ToolCallUpdate(tool_call_id="tc-1", title="Edit"),
        allow_or_reject(),
    )


def _omp_adapter(
    resolver: HeldDecisions, settings: Mapping[str, Any]
) -> ACPClientAdapter:
    return OmpACPAdapter(OmpACPAdapterConfig(**settings), resolve_permission=resolver)


async def _ask_form(acp: AcpSession, turn: PromptedTurn) -> Any:
    return await acp.agent.elicit(
        turn.session_id,
        "Allow the edit?",
        ElicitationFormSessionMode(
            session_id=turn.session_id,
            requested_schema=ElicitationSchema(
                type="object",
                properties={
                    "value": ElicitationStringPropertySchema(
                        type="string", enum=[OMP_FORM_APPROVE, OMP_FORM_DENY]
                    )
                },
                required=["value"],
            ),
        ),
    )


APPROVAL_ROUTES = {
    "permission": ApprovalRoute(
        build=_permission_adapter,
        ask=_ask_permission,
        granted=lambda response: response.outcome.outcome == "selected",
    ),
    "omp-form": ApprovalRoute(
        build=_omp_adapter,
        ask=_ask_form,
        granted=lambda response: response.action == "accept",
    ),
}
