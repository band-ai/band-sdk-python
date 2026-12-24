"""Band SDK exception hierarchy."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from band_sdk_core import AgentFailure

RECOVERY_HISTORY_UNAVAILABLE = "Room history is unavailable for session recovery"


class BandError(Exception):
    """Base for all SDK exceptions."""


class BandConfigError(BandError):
    """Configuration, setup or lifecycle misuse. Actionable by developer.

    Use ``with_suggestion`` to attach a "did you mean?" hint when the
    user likely typoed a known parameter or capability name.
    """

    @classmethod
    def with_suggestion(
        cls,
        message: str,
        bad_name: str,
        valid_names: Iterable[str],
        *,
        max_distance: int = 2,
    ) -> BandConfigError:
        """Build an error message with a typo suggestion if one is close enough.

        Args:
            message: Base error message.
            bad_name: The unknown / misspelled name the user supplied.
            valid_names: Known-good names to compare against.
            max_distance: Maximum Levenshtein distance to consider a match
                (default 2 — catches single-char typos and small swaps).
        """
        suggestion = _closest_match(bad_name, valid_names, max_distance=max_distance)
        if suggestion is not None:
            return cls(f"{message} Did you mean {suggestion!r}?")
        return cls(message)


class AgentAlreadyRunningError(BandConfigError):
    """A second instance of this agent id was refused, by the host lock
    (``AgentConfig.single_instance``) or the platform
    (``AgentConfig.conflict_policy``)."""


class BandConnectionError(BandError):
    """Transport failures (WebSocket, REST). Actionable by ops."""


class BandToolError(BandError):
    """Tool execution failures. Actionable by adapter/LLM."""


class MessagePostKind(StrEnum):
    """A chat-message post or delivery-receipt failure.

    ``unconfirmed_recipient`` is an HTTP 2xx whose recipient has no handle:
    the message was delivered, but its receipt could not be parsed.
    ``mentioned_participant_not_in_room`` is the platform's own refusal token
    for a mention that is not in the room.
    """

    UNCONFIRMED_RECIPIENT = "unconfirmed_recipient"
    MENTION_NOT_IN_ROOM = "mentioned_participant_not_in_room"
    DELIVERY_UNKNOWN = "delivery_unknown"


class MessagePostError(BandToolError):
    """A classified chat-message post failure.

    ``kind`` is the stable token logs and tool results carry. ``detail`` is
    the short header-free origin. A caller that rebuilds the error from its
    message string leaves both unset.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: MessagePostKind | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail

    @classmethod
    def classified(cls, kind: MessagePostKind, detail: str) -> MessagePostError:
        return cls(f"{kind}: {detail}", kind=kind, detail=detail)


class MessageDeliveryUnknownError(MessagePostError):
    """An outbound message may already be stored under this intent."""

    def __init__(
        self, *, idempotency_key: str | None = None, cause: Exception | None = None
    ) -> None:
        detail = "Band may already have stored the message. Keep this operation unresolved and do not resend it automatically."
        super().__init__(
            f"{MessagePostKind.DELIVERY_UNKNOWN}: {detail}",
            kind=MessagePostKind.DELIVERY_UNKNOWN,
            detail=detail,
        )
        self.idempotency_key = idempotency_key
        self.cause = cause


@dataclass(frozen=True, slots=True)
class MessageReceiptRecipient:
    """A recipient named by a confirmed message acknowledgement."""

    id: str
    name: str | None
    handle: str | None


class MessageDeliveryConfirmedError(MessagePostError):
    """Band stored the message, but a recipient has no handle for Fern."""

    def __init__(
        self,
        *,
        message_id: str,
        status_code: int,
        recipients: tuple[MessageReceiptRecipient, ...],
        receipt_headers: Mapping[str, str],
    ) -> None:
        missing = ", ".join(
            f"id={recipient.id}"
            + (f" name={recipient.name}" if recipient.name is not None else "")
            for recipient in recipients
            if recipient.handle is None
        )
        kind = MessagePostKind.UNCONFIRMED_RECIPIENT
        detail = f"message {message_id} was delivered; do not resend; {missing}"
        super().__init__(f"{kind}: {detail}", kind=kind, detail=detail)
        self.message_id = message_id
        self.status_code = status_code
        self.recipients = recipients
        self.receipt_headers = dict(receipt_headers)


class InvalidToolArgumentsError(BandError, ValueError):
    """A tool call's arguments failed its input model. Actionable by the LLM,
    which reads the message and retries; a ``ValueError`` for callers that
    already catch one."""


class InputNotAccepted(BandError):
    """This attempt provably started no provider execution.

    Transport failures, timeouts and uncertain acceptance do not qualify.
    The host retains the input without reporting a failed turn.
    """

    def __init__(self, *args: object, ready: asyncio.Future[Any] | None = None) -> None:
        super().__init__(*args)
        self.ready = ready


class RoomClosingError(InputNotAccepted, RuntimeError):
    """A closing room, or a stopping residency owner, refused work before it
    started. Actionable by the host as ``InputNotAccepted``; distinct from a
    cleanup failure, which the same calls raise as other errors."""


class ProviderRunError(BandError):
    """A provider or framework returned a failed run as data instead of raising.
    Actionable by the adapter: raise it inside the turn so the turn is reported
    failed.

    ``code`` is coarse and safe to post; ``detail`` is provider text, which can
    echo the prompt, so it belongs only in logs.
    """

    def __init__(self, code: str, detail: str | None = None) -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code

    @classmethod
    def session_lost(cls) -> ProviderRunError:
        """Signal a provider session failure after its callbacks were revoked."""
        return cls("session_lost")


class ToolRoundsExceededError(BandError, RuntimeError):
    """A turn's model kept requesting tools past its adapter's
    ``max_tool_rounds``. Actionable by the adapter: report it, then raise it so
    the turn is marked failed."""

    def __init__(
        self, max_rounds: int, room_id: str, tool_sequence: Sequence[Sequence[str]]
    ) -> None:
        self.max_rounds = max_rounds
        self.room_id = room_id
        self.tool_sequence = [list(names) for names in tool_sequence]
        super().__init__(
            f"Exceeded max tool rounds ({max_rounds}) in room {room_id}; "
            f"tool sequence: {self.tool_sequence}"
        )


class RoomExecutionStoppedError(BandError):
    """The platform refused a claim, acknowledgement, or post while stopped.

    The refusal describes that request, not the room's current execution state.
    """

    def __init__(self, room_id: str) -> None:
        super().__init__(f"Room {room_id}: platform execution was stopped")
        self.room_id = room_id


class CleanupIncompleteError(BandError):
    """Owned work or resources outlived a cleanup attempt. Actionable by the
    host: the owner keeps them and retries settlement on the next stop."""


def _levenshtein(a: str, b: str) -> int:
    """Iterative Levenshtein distance. Pure Python, no dependencies."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)

    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i] + [0] * len(b)
        for j, cb in enumerate(b, start=1):
            insert = current[j - 1] + 1
            delete = previous[j] + 1
            substitute = previous[j - 1] + (0 if ca == cb else 1)
            current[j] = min(insert, delete, substitute)
        previous = current
    return previous[-1]


def _closest_match(
    needle: str,
    haystack: Iterable[str],
    *,
    max_distance: int = 2,
) -> str | None:
    """Return the closest name from haystack within max_distance, or None."""
    needle_lower = needle.lower()
    best: tuple[int, str] | None = None
    for candidate in haystack:
        distance = _levenshtein(needle_lower, candidate.lower())
        if distance > max_distance:
            continue
        if best is None or distance < best[0]:
            best = (distance, candidate)
    return best[1] if best is not None else None


class TerminalProviderFailure(BandError):
    """Carry a room-safe terminal report to the runtime after effect revocation."""

    def __init__(self, failure: AgentFailure) -> None:
        super().__init__(failure.message)
        self.failure = failure


class ProviderUnavailableError(TerminalProviderFailure):
    """The room's provider scope cannot accept model input until recovered.

    Delivery treats this as a terminal, non-retrying failure: queued and new
    input finishes without invoking the provider, and a later reopen cannot
    erase that decision for those originals.
    """


HOST_CONTROL_ERRORS: tuple[type[BandError], ...] = (
    InputNotAccepted,
    RoomExecutionStoppedError,
    CleanupIncompleteError,
    TerminalProviderFailure,
)
"""Host control raised through a tool call: never reported as a tool failure."""
