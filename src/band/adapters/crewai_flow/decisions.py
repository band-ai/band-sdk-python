"""The decisions a CrewAI Flow may return for a turn."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from band.converters.crewai_flow import CrewAIFlowError

_DECISION_FORBID = ConfigDict(extra="forbid")


class DelegateItem(BaseModel):
    model_config = _DECISION_FORBID

    delegation_id: str
    target: str
    content: str
    mentions: list[str]


class DirectResponseDecision(BaseModel):
    model_config = _DECISION_FORBID

    decision: Literal["direct_response"]
    content: str
    mentions: list[str] = Field(default_factory=list)


class DelegateDecision(BaseModel):
    model_config = _DECISION_FORBID

    decision: Literal["delegate"]
    delegations: list[DelegateItem] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_unique_delegation_ids(self) -> DelegateDecision:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for item in self.delegations:
            if item.delegation_id in seen:
                duplicates.add(item.delegation_id)
            seen.add(item.delegation_id)
        if duplicates:
            duplicate_list = ", ".join(sorted(duplicates))
            raise ValueError(f"duplicate delegation_id values: {duplicate_list}")
        return self


class WaitingDecision(BaseModel):
    model_config = _DECISION_FORBID

    decision: Literal["waiting"]
    reason: str


class SynthesizeDecision(BaseModel):
    model_config = _DECISION_FORBID

    decision: Literal["synthesize"]
    content: str
    mentions: list[str] = Field(default_factory=list)


class FailedDecision(BaseModel):
    model_config = _DECISION_FORBID

    decision: Literal["failed"]
    error: CrewAIFlowError


FlowDecision = (
    DirectResponseDecision
    | DelegateDecision
    | WaitingDecision
    | SynthesizeDecision
    | FailedDecision
)


def validate_decision(raw: Any) -> FlowDecision:
    if not isinstance(raw, dict):
        raise ValueError("decision payload must be a dict")
    kind = raw.get("decision")
    if not isinstance(kind, str):
        raise ValueError(f"unknown decision kind: {kind!r}")
    model_map: dict[str, type[BaseModel]] = {
        "direct_response": DirectResponseDecision,
        "delegate": DelegateDecision,
        "waiting": WaitingDecision,
        "synthesize": SynthesizeDecision,
        "failed": FailedDecision,
    }
    model = model_map.get(kind)
    if model is None:
        raise ValueError(f"unknown decision kind: {kind!r}")
    return model.model_validate(raw)  # type: ignore[return-value]
