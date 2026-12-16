"""Participant field-set projection for the passive roster, and shared
error logging for band_sdk_core.ParticipantRoster's failure surfaces."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any, Protocol, TypeGuard, TypeVar

from band.client.rest import ChatParticipant
from band.core.exceptions import BandToolError
from band.logging_config import core_issues, trace_context_extra

# Fields retained for the always-injected passive roster (and the WS/REST cache
# that feeds it). One definition so every cache path projects the same shape.
_PARTICIPANT_FIELDS = ("id", "name", "type", "handle", "description")

NO_ONE_ELSE_ERROR = "No one else is in this room."
BOTH_AUDIENCES_ERROR = "Give mentions or everyone, not both."
UNKNOWN_SENDER_ERROR = "Can't address everyone because this agent's own ID is unknown."


class HasId(Protocol):
    @property
    def id(self) -> str: ...


P = TypeVar("P", bound=HasId)


def refuse_mixed_audience(
    named: Sequence[object] | str | None,
    everyone: bool,
    *,
    message: str = BOTH_AUDIENCES_ERROR,
) -> None:
    """Validate the Boolean flag and refuse a simultaneous named audience."""
    if type(everyone) is not bool:
        raise BandToolError("everyone must be a boolean")
    if everyone and named:
        raise BandToolError(message)


def everyone_except(
    roster: Sequence[P],
    excluded_ids: Collection[str | None],
    *,
    sender_id: str | None,
    unknown_sender_message: str = UNKNOWN_SENDER_ERROR,
) -> list[P]:
    """Return every other participant in roster order after verifying identities."""
    if (
        not sender_id
        or not sender_id.strip()
        or any(not identity or not identity.strip() for identity in excluded_ids)
    ):
        raise BandToolError(unknown_sender_message)
    ids = {row.id for row in roster}
    if (
        sender_id not in ids
        or len(ids) != len(roster)
        or any(not identity.strip() for identity in ids)
    ):
        raise ValueError("Couldn't verify room participants. Try again.")
    excluded = {*excluded_ids, sender_id}
    audience = [row for row in roster if row.id not in excluded]
    if not audience:
        raise BandToolError(NO_ONE_ELSE_ERROR)
    return audience


def participant_snapshot(participant: Mapping[str, Any]) -> dict[str, Any]:
    """Project a participant mapping to the passive-roster field set.

    Callers pass a plain dict — REST models are ``model_dump()``-ed at the
    call site, same as WebSocket event payloads. Used independently of
    ``ExecutionContext``'s core-backed roster by ``AgentTools``/
    ``OneShotInvoker``, which keep their own participant cache.
    """
    return {name: participant.get(name) for name in _PARTICIPANT_FIELDS}


def is_room_identity(value: object) -> TypeGuard[str]:
    """Accept an opaque room ID only if it is nonempty and contains no whitespace."""
    return (
        isinstance(value, str) and bool(value) and not any(ch.isspace() for ch in value)
    )


def require_roster(rows: Sequence[P] | None) -> list[P]:
    """Require a nonempty roster with distinct, nonempty identities."""
    if not rows:
        raise ValueError("Participant snapshot is missing or empty")
    ids = [getattr(row, "id", None) for row in rows]
    if any(not is_room_identity(identity) for identity in ids):
        raise ValueError("Participant snapshot contains an empty identity")
    if len(set(ids)) != len(ids):
        raise ValueError("Participant snapshot contains duplicate identities")
    return list(rows)


def validate_participants_snapshot(
    participants: list[ChatParticipant] | None,
) -> list[ChatParticipant]:
    """Require an authoritative roster with distinct, nonempty identities."""
    return require_roster(
        [ChatParticipant.model_validate(p) for p in participants or []]
    )


def log_roster_error(
    logger_: logging.Logger, *, room_id: str, action: str, err: Exception
) -> None:
    """Log a ``ParticipantRoster`` failure with ``.issues``/``.trace_context``
    as distinct fields rather than flattened into ``str(err)``. Callers keep
    the previous roster state rather than propagating.
    """
    logger_.warning(
        "Failed to %s for room %s: %s",
        action,
        room_id,
        err,
        extra={"issues": core_issues(err), **trace_context_extra(err)},
    )


def log_roster_call(
    logger_: logging.Logger, *, call: Callable[[Any], Any], arg: Any, room_id: str
) -> None:
    """Call a single ``ParticipantRoster`` mutator, logging and suppressing a
    validation failure. ``action`` in the log line is ``call``'s own
    qualified name rather than a hand-written paraphrase, so it can't drift
    from what actually ran.
    """
    try:
        call(arg)
    except (ValueError, TypeError) as err:
        log_roster_error(logger_, room_id=room_id, action=call.__qualname__, err=err)
