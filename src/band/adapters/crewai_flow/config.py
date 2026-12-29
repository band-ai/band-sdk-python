"""CrewAI Flow adapter configuration."""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum
from typing import Annotated

from pydantic import (
    Field,
    StrictBool,
    StrictInt,
    field_validator,
)

from band.converters.crewai_flow import (
    CrewAIFlowJoinPolicy,
    CrewAIFlowTextOnlyBehavior,
)
from band.core.adapterconfig import BaseAdapterConfig


class CrewAIFlowTaggedPeerPolicy(StrEnum):
    """Whether peers @-tagged in the request must be delegated to before the
    flow may post a final answer."""

    REQUIRE_DELEGATION_BEFORE_FINAL = "require_delegation_before_final"
    OFF = "off"


class CrewAIFlowAdapterConfig(BaseAdapterConfig):
    """Orchestration policy for :class:`CrewAIFlowAdapter`.

    Attributes:
        join_policy: When a parallel delegation round counts as answered.
        metadata_namespace: Task-event metadata key holding this adapter's
            state; ``None`` derives ``crewai_flow:<agent_id>`` at start-up.
        max_delegation_rounds: Delegation rounds a run may take, 1 to 20.
        max_run_age: How long an unfinished run stays resumable.
        text_only_behavior: What happens when the flow returns bare text
            instead of a decision.
        tagged_peer_policy: Whether tagged peers must be delegated to before
            a final answer.
        sequential_chains: Upstream peer -> downstream peer; once the
            upstream peer replies, synthesis waits until the downstream peer
            has been delegated to.
        accept_agent_initiated: Whether messages from other agents may start
            a new run.
    """

    join_policy: CrewAIFlowJoinPolicy = CrewAIFlowJoinPolicy.ALL
    metadata_namespace: Annotated[str, Field(min_length=1)] | None = None
    max_delegation_rounds: Annotated[StrictInt, Field(ge=1, le=20)] = 4
    max_run_age: timedelta = timedelta(days=7)
    text_only_behavior: CrewAIFlowTextOnlyBehavior = (
        CrewAIFlowTextOnlyBehavior.ERROR_EVENT
    )
    tagged_peer_policy: CrewAIFlowTaggedPeerPolicy = (
        CrewAIFlowTaggedPeerPolicy.REQUIRE_DELEGATION_BEFORE_FINAL
    )
    sequential_chains: dict[str, str] = Field(default_factory=dict)
    accept_agent_initiated: StrictBool = False

    @field_validator("max_run_age")
    @classmethod
    def _check_max_run_age_positive(cls, value: timedelta) -> timedelta:
        if value <= timedelta(0):
            raise ValueError("max_run_age must be positive")
        return value
