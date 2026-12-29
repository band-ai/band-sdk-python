"""What a running CrewAI Flow can see and call: the room, its tools, its peers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from band.adapters.crewai_flow.sideeffects import SideEffectExecutor
from band.adapters.crewai_flow.subcrew import CrewAIFlowSubCrewReporter
from band.converters.crewai_flow import (
    CrewAIFlowParticipantSnapshot,
    CrewAIFlowSessionState,
)
from band.core.protocols import AgentToolsProtocol
from band.core.types import (
    AdapterFeatures,
    Capability,
)
from band.integrations.crewai.turn import ToolTurn
from band.runtime.custom_tools import (
    CustomToolDef,
    custom_tools_to_schemas,
    execute_custom_tool,
)

current_flow_runtime: ContextVar[CrewAIFlowRuntimeTools | None] = ContextVar(
    "band_crewai_flow_runtime", default=None
)


def get_current_flow_runtime() -> CrewAIFlowRuntimeTools | None:
    """Return the active Flow runtime, or None outside a kickoff_async call."""
    return current_flow_runtime.get()


class CrewAIFlowCustomTools:
    """Runtime access to adapter-registered custom tools."""

    def __init__(
        self,
        *,
        custom_tools: Mapping[str, CustomToolDef],
        tools: AgentToolsProtocol,
        features: AdapterFeatures,
        tool_turn: ToolTurn | None = None,
    ) -> None:
        from band.integrations.crewai import (  # noqa: PLC0415 -- crewai extra, absent from the standard dev venv
            EmitToolCallsReporter,
        )

        self._custom_tools = custom_tools
        self._tools = tools
        self._reporter = EmitToolCallsReporter(features)
        self._tool_turn = tool_turn

    def __dir__(self) -> list[str]:
        return sorted({*super().__dir__(), *self._custom_tools})

    def __getattr__(self, name: str) -> Callable[..., Awaitable[Any]]:
        if name not in self._custom_tools:
            raise AttributeError(name)

        async def _call(**arguments: Any) -> Any:
            return await self.call_tool(name, arguments)

        return _call

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._custom_tools))

    @property
    def anthropic_schemas(self) -> list[dict[str, Any]]:
        return custom_tools_to_schemas(
            [tool for _, tool in sorted(self._custom_tools.items())],
            "anthropic",
        )

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        if arguments is not None and kwargs:
            raise ValueError("pass either arguments or keyword arguments, not both")
        tool = self._custom_tools.get(name)
        if tool is None:
            raise ValueError(f"Unknown custom tool: {name}")
        input_data = dict(arguments or kwargs)

        async def invoke() -> Any:
            return await self._execute_tool(name, tool, input_data)

        if self._tool_turn is None:
            return await invoke()
        return await self._tool_turn.run_tool(invoke)

    async def _execute_tool(
        self, name: str, tool: CustomToolDef, input_data: dict[str, Any]
    ) -> Any:
        await self._report_call(name, input_data)
        try:
            result = await execute_custom_tool(
                tool=tool, arguments=input_data, tools=self._tools
            )
        except Exception as exc:
            await self._report_result(name, str(exc), is_error=True)
            raise
        await self._report_result(name, result)
        return result

    async def _report_call(self, tool_name: str, input_data: dict[str, Any]) -> None:
        await self._reporter.report_call(self._tools, tool_name, input_data)

    async def _report_result(
        self,
        tool_name: str,
        result: Any,
        *,
        is_error: bool = False,
    ) -> None:
        await self._reporter.report_result(
            self._tools,
            tool_name,
            result,
            is_error=is_error,
        )


class CrewAIFlowRuntimeTools:
    """Read-only Flow runtime surface.

    Flow code that needs to delegate, synthesize, fail, or wait expresses
    that through the Flow's terminal return value. ``ensure_participant`` is
    the narrow write surface for routing prerequisites; ``create_crewai_tools``
    remains the escape hatch for sub-Crews, and those tools route through the
    adapter-owned ``SideEffectExecutor`` so reserve-send-confirm semantics apply
    uniformly.
    """

    def __init__(
        self,
        *,
        room_id: str,
        agent_name: str,
        agent_description: str,
        participants: list[CrewAIFlowParticipantSnapshot],
        tools: AgentToolsProtocol,
        executor: SideEffectExecutor,
        run_id: str,
        state: CrewAIFlowSessionState,
        features: AdapterFeatures,
        custom_tools: Mapping[str, CustomToolDef],
        fallback_loop: asyncio.AbstractEventLoop | None,
        tool_turn: ToolTurn | None = None,
    ) -> None:
        self._room_id = room_id
        self._agent_name = agent_name
        self._agent_description = agent_description
        self._participants = participants
        self._tools = tools
        self._executor = executor
        self._run_id = run_id
        self._state = state
        self._features = features
        self._custom_tool_defs = dict(custom_tools)
        self._custom_tools = CrewAIFlowCustomTools(
            custom_tools=self._custom_tool_defs,
            tools=tools,
            features=features,
            tool_turn=tool_turn,
        )
        self._fallback_loop = fallback_loop
        self._tool_turn = tool_turn

    @property
    def room_id(self) -> str:
        return self._room_id

    @property
    def agent_name(self) -> str:
        return self._agent_name

    @property
    def agent_description(self) -> str:
        return self._agent_description

    @property
    def participants(self) -> list[CrewAIFlowParticipantSnapshot]:
        return list(self._participants)

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def tools(self) -> CrewAIFlowCustomTools:
        return self._custom_tools

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        return await self._custom_tools.call_tool(name, arguments, **kwargs)

    async def lookup_peers(self, page: int = 1, page_size: int = 50) -> Any:
        return await self._tools.lookup_peers(page=page, page_size=page_size)

    async def get_participants(self) -> Any:
        result = await self._tools.get_participants()
        self._refresh_participant_snapshot()
        return result

    async def ensure_participant(
        self, participant_id: str, role: str = "member"
    ) -> CrewAIFlowParticipantSnapshot:
        """Ensure a peer UUID is in the room and visible to same-turn delegation."""
        if not isinstance(participant_id, str) or not participant_id.strip():
            raise ValueError("participant_id must be a non-empty UUID string")
        try:
            participant_uuid = str(UUID(participant_id.strip()))
        except ValueError as exc:
            raise ValueError("participant_id must be a valid UUID") from exc
        if not isinstance(role, str) or not role.strip():
            raise ValueError("role must be a non-empty string")

        await self._tools.add_participant(participant_uuid, role.strip())
        self._refresh_participant_snapshot()
        participant = self._find_participant_by_id(participant_uuid)
        if participant is None:
            await self._tools.get_participants()
            self._refresh_participant_snapshot()
            participant = self._find_participant_by_id(participant_uuid)
        if participant is None:
            raise ValueError(
                f"Participant '{participant_uuid}' was added but is not visible in the room"
            )
        return participant

    def _refresh_participant_snapshot(self) -> None:
        participants_attr = getattr(self._tools, "participants", None)
        raw = participants_attr() if callable(participants_attr) else participants_attr
        if not isinstance(raw, list):
            return

        refreshed: list[CrewAIFlowParticipantSnapshot] = []
        for p in raw:
            if not isinstance(p, dict):
                continue
            participant_id = str(p.get("id") or "")
            handle = p.get("handle") or p.get("name") or ""
            if not participant_id:
                continue
            normalized = (handle or "").strip().lower().lstrip("@")
            if "/" in normalized:
                normalized = normalized.rsplit("/", 1)[-1]
            refreshed.append(
                CrewAIFlowParticipantSnapshot(
                    participant_id=participant_id,
                    handle=handle or None,
                    normalized_key=normalized,
                )
            )

        self._participants[:] = refreshed

    def _find_participant_by_id(
        self, participant_id: str
    ) -> CrewAIFlowParticipantSnapshot | None:
        for participant in self._participants:
            if participant.participant_id == participant_id:
                return participant
        return None

    def create_crewai_tools(
        self,
        *,
        capabilities: frozenset[Capability] | None = None,
        custom_tools: list[Any] | None = None,
    ) -> list[Any]:
        """Returns CrewAI BaseTool instances bound to the active executor.

        Use inside a ``@listen`` method when spawning a sub-Crew that needs
        to call platform tools. The returned tools enforce the adapter's
        reserve-send-confirm sequence for visible writes.
        """
        from band.integrations.crewai.tools import (  # noqa: PLC0415 -- crewai extra, absent from the standard dev venv
            CrewAIToolContext,
            build_band_crewai_tools,
        )

        caps = capabilities if capabilities is not None else self._features.capabilities
        features = AdapterFeatures(
            capabilities=caps,
            emit=self._features.emit,
            include_tools=self._features.include_tools,
            exclude_tools=self._features.exclude_tools,
            include_categories=self._features.include_categories,
        )
        ctx = CrewAIToolContext(
            room_id=self._room_id, tools=self._tools, tool_turn=self._tool_turn
        )
        reporter = CrewAIFlowSubCrewReporter(
            executor=self._executor,
            run_id=self._run_id,
            state=self._state,
        )

        def _get_context() -> CrewAIToolContext:
            return ctx

        effective_custom_tools = (
            custom_tools
            if custom_tools is not None
            else list(self._custom_tool_defs.values())
        )
        return build_band_crewai_tools(
            get_context=_get_context,
            reporter=reporter,
            features=features,
            custom_tools=effective_custom_tools,
            fallback_loop=self._fallback_loop,
        )
