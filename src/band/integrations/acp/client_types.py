"""Types and compatibility aliases for outbound ACP client integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from uuid import uuid4

from acp.exceptions import RequestError

from band.core.protocols import AgentToolsProtocol
from band.core.retention import RetainedRoom
from band.integrations.acp.client_runtime import ACPRuntime
from band.integrations.acp.collecting import ACPCollectingClient
from band.integrations.acp.sessioninit import SessionSetupObserver
from band.runtime.sessionresume import OwedUpdates, SessionSeed

# An agent's refusal of a prompt while its session runs another one.
SESSION_BUSY_CODE = -32003
SESSION_BUSY_REASON = "session_busy"


def session_busy_error(message: str = "Session is busy") -> RequestError:
    """The ``session_busy`` refusal an agent answers a concurrent prompt with."""
    return RequestError(SESSION_BUSY_CODE, message, {"reason": SESSION_BUSY_REASON})


def is_session_busy(error: RequestError) -> bool:
    return (
        error.code == SESSION_BUSY_CODE
        and isinstance(error.data, dict)
        and error.data.get("reason") == SESSION_BUSY_REASON
    )


@dataclass
class ACPClientSessionState:
    """Persisted room-to-session resume candidates for the ACP client adapter.

    A session ID is owned by the remote ACP agent, so the adapter must validate it
    with ACP ``session/load`` after reconnecting before it can be used for a prompt.

    ``replay_messages`` carries the room's text transcript as ``[sender]: content``
    lines, the fallback context when no persisted session can be restored.
    """

    room_to_session: dict[str, str] = field(default_factory=dict)
    replay_messages: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ToolOrigin:
    """Which prompt a Band tool call is served for, captured once as it starts.

    ``prompt_id`` is local and opaque. It names the prompt the call's route is
    bound to; it does not prove which prompt the agent sent the call from.
    """

    room_id: str
    generation: int
    session_id: str
    prompt_id: str


@dataclass(frozen=True)
class PromptBinding:
    """The prompt a route serves, with the tools its calls run on."""

    origin: ToolOrigin
    turn: ACPTurn
    tools: AgentToolsProtocol


@dataclass(eq=False)
class ToolRoute:
    """One session setup's opaque Band MCP endpoint.

    A route lists tools from the start, but serves calls only while a prompt
    is bound to it.
    """

    key: str = field(default_factory=lambda: uuid4().hex, repr=False)
    binding: PromptBinding | None = field(default=None, repr=False)


@dataclass
class RoomSession:
    """A room's ACP session and the Band MCP route and URL it dials, ``None``
    when it dials none.

    ``live`` is whether the session is loaded on the room's current process;
    the identity outlives that process until the room is disposed.
    """

    session_id: str
    band_url: str | None
    route: ToolRoute | None = None
    seed: SessionSeed = field(default_factory=SessionSeed)
    live: bool = True


@dataclass(eq=False)
class ACPRoom:
    """One room's ACP residency, composed with the ``RetainedRoom`` that owns
    its transitions.

    ``runtime`` is the room's process and connection, held until their closure
    is confirmed. ``session`` is the native identity, held across a physical
    release until final disposal, as are ``updates``. ``reservation`` serializes
    the room's prompts from session setup through their actual end.
    ``session_closes`` are best-effort closes of retired sessions, which finish
    before the process is released.
    ``session_setup`` is the shared, room-owned initializer; its lease keeps
    cancellation settlement ahead of process closure. ``new_session_request``
    identifies the task while it awaits the native creation response.
    ``abandoned_setup`` is
    the initializer its last waiter left: a callback can clear its task's
    cancellation with ``uncancel()``, so abandonment is recorded here, not
    read back from the task. ``session_waiters`` counts prompts running or
    queued on the room's reservation. ``retired_sessions`` are ids the room
    must not restore, even from a history that still names them;
    ``unrecorded_retirement`` is the one the room's history may still name.
    """

    room_id: str
    workspace: str
    retained: RetainedRoom = field(init=False)
    runtime: ACPRuntime | None = None
    session: RoomSession | None = None
    updates: OwedUpdates = field(default_factory=OwedUpdates)
    retired_sessions: set[str] = field(default_factory=set)
    unrecorded_retirement: str | None = None
    reservation: asyncio.Lock = field(default_factory=asyncio.Lock)
    session_closes: set[asyncio.Task[None]] = field(default_factory=set)
    session_setup: asyncio.Task[str] | None = None
    new_session_request: asyncio.Task[object] | None = None
    setup_observer: SessionSetupObserver | None = None
    abandoned_setup: asyncio.Task[str] | None = None
    session_waiters: int = 0

    @property
    def generation(self) -> int:
        """The residency the room's current process belongs to."""
        return self.retained.generation

    @property
    def live_record(self) -> RoomSession | None:
        """The room's session while it is loaded on the current process."""
        session = self.session
        if session is None or not session.live or self.runtime is None:
            return None
        return session

    @property
    def live_session(self) -> tuple[str, ACPRuntime] | None:
        """The live session's id and the process it is loaded on, if any."""
        session, runtime = self.live_record, self.runtime
        if session is None or runtime is None:
            return None
        return session.session_id, runtime

    @property
    def awaits_session(self) -> bool:
        """Check whether the next prompt will configure a fresh session."""
        setup = self.session_setup
        return (
            self.runtime is not None
            and self.session is None
            and (setup is None or setup.done())
        )


@dataclass(eq=False)
class ACPTurn:
    """One room's in-flight prompt, and what its stop needs.

    ``generation`` is the residency the prompt started on, captured before any
    await so a stop bound to this turn never reaches a successor's process.
    Whether an answered prompt confirms the stop is adapter-specific
    (``PROMPT_ANSWER_CONFIRMS_STOP``); ``session/cancel`` alone is only a
    notification. ``cancelled`` is set by either side's cancellation.
    """

    runtime: ACPRuntime
    session_id: str
    room: ACPRoom
    generation: int
    cancelled: bool = False
    cancel_attempted: bool = False
    prompt_ended: bool = False
    prompt_answered: bool = False
    stop_resolved: bool = False


class BandACPClient(ACPCollectingClient):
    """Compatibility alias for ``ACPCollectingClient``.

    Existing tests and e2e helpers still construct ``BandACPClient``
    directly. Keep this alias stable while bridge adapters choose the
    runtime-specific profile explicitly.
    """
