"""CrewAI Flow adapter — message-scoped orchestration for Band rooms.

Experimental in v1. Use ``CrewAIAdapter`` for normal CrewAI agent turns; this
adapter exists for room routers that need parallel join, sequential
composition, tagged-peer enforcement, and explicit waiting turns without
relying on the model to track pending state from chat history.

Every inbound message creates one local Flow execution. Orchestration state
is stored in Band task events and reconstructed via
``CrewAIFlowStateSource`` on every turn. The adapter is deterministic on a
single worker through reserve-send-confirm side effects with bounded retry,
and fails closed on ambiguous state.
"""

from __future__ import annotations

from band.adapters.crewai_flow.adapter import AmbiguousReply as AmbiguousReply
from band.adapters.crewai_flow.adapter import CrewAIFlowAdapter as CrewAIFlowAdapter
from band.adapters.crewai_flow.adapter import RoomLockEntry as RoomLockEntry
from band.adapters.crewai_flow.config import (
    CrewAIFlowAdapterConfig as CrewAIFlowAdapterConfig,
)
from band.adapters.crewai_flow.config import (
    CrewAIFlowTaggedPeerPolicy as CrewAIFlowTaggedPeerPolicy,
)
from band.adapters.crewai_flow.decisions import DelegateDecision as DelegateDecision
from band.adapters.crewai_flow.decisions import DelegateItem as DelegateItem
from band.adapters.crewai_flow.decisions import (
    DirectResponseDecision as DirectResponseDecision,
)
from band.adapters.crewai_flow.decisions import FailedDecision as FailedDecision
from band.adapters.crewai_flow.decisions import FlowDecision as FlowDecision
from band.adapters.crewai_flow.decisions import SynthesizeDecision as SynthesizeDecision
from band.adapters.crewai_flow.decisions import WaitingDecision as WaitingDecision
from band.adapters.crewai_flow.runtimetools import (
    CrewAIFlowCustomTools as CrewAIFlowCustomTools,
)
from band.adapters.crewai_flow.runtimetools import (
    CrewAIFlowRuntimeTools as CrewAIFlowRuntimeTools,
)
from band.adapters.crewai_flow.runtimetools import (
    get_current_flow_runtime as get_current_flow_runtime,
)
from band.adapters.crewai_flow.sideeffects import (
    SideEffectExecutor as SideEffectExecutor,
)
from band.adapters.crewai_flow.statesource import (
    CrewAIFlowStateSource as CrewAIFlowStateSource,
)
from band.adapters.crewai_flow.statesource import (
    HistoryCrewAIFlowStateSource as HistoryCrewAIFlowStateSource,
)
from band.adapters.crewai_flow.statesource import (
    RestCrewAIFlowStateSource as RestCrewAIFlowStateSource,
)
from band.adapters.crewai_flow.statesource import RoomCacheEntry as RoomCacheEntry
from band.adapters.crewai_flow.subcrew import (
    CrewAIFlowSubCrewReporter as CrewAIFlowSubCrewReporter,
)
from band.converters.crewai_flow import CrewAIFlowSessionState as CrewAIFlowSessionState
from band.converters.crewai_flow import (
    CrewAIFlowStateConverter as CrewAIFlowStateConverter,
)

__all__ = [
    "AmbiguousReply",
    "CrewAIFlowAdapter",
    "CrewAIFlowAdapterConfig",
    "CrewAIFlowCustomTools",
    "CrewAIFlowRuntimeTools",
    "CrewAIFlowSessionState",
    "CrewAIFlowStateConverter",
    "CrewAIFlowStateSource",
    "CrewAIFlowSubCrewReporter",
    "CrewAIFlowTaggedPeerPolicy",
    "DelegateDecision",
    "DelegateItem",
    "DirectResponseDecision",
    "FailedDecision",
    "FlowDecision",
    "HistoryCrewAIFlowStateSource",
    "RestCrewAIFlowStateSource",
    "RoomCacheEntry",
    "RoomLockEntry",
    "SideEffectExecutor",
    "SynthesizeDecision",
    "WaitingDecision",
    "get_current_flow_runtime",
]
