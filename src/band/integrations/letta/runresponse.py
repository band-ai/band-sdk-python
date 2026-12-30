"""One Letta run's streamed response, read to its end for as long as it runs.

Letta answers a foreground request from the task that runs the agent. Closing
the response early leaves that task working with nobody watching, while a
response read to its end shows that the task finished.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from band.integrations.letta.config import is_letta_cloud_url

logger = logging.getLogger(__name__)

# The server release whose source and live behaviour show that a cancelled
# run's response ends only after its worker does.
VERIFIED_SERVER_VERSION = "0.16.8"

# The one typed stop reason that says the run was cancelled, not completed.
CANCELLED_STOP_REASON = "cancelled"

# How often the Letta client re-sent a request, on the request it sent last.
RETRY_COUNT_HEADER = "x-stainless-retry-count"
_FIRST_ATTEMPT = "0"

_END = object()


async def ends_responses_with_the_worker(client: Any, base_url: str) -> bool:
    """Whether the server is one whose response end proves its worker ended."""
    if is_letta_cloud_url(base_url):
        return False
    try:
        version = (await client.health()).version
    except Exception as error:  # noqa: BLE001 -- an unknown server is an unverified one
        logger.warning("Could not read the Letta server version: %r", error)
        return False
    if version != VERIFIED_SERVER_VERSION:
        logger.warning(
            "Letta server %s is not verified to end a cancelled run's response "
            "with its worker (verified: %s)",
            version,
            VERIFIED_SERVER_VERSION,
        )
        return False
    return True


class RunResponse:
    """A run's response, read by its own task so a stopped turn cannot cut it off."""

    def __init__(self, open_stream: Callable[[], Awaitable[Any]]) -> None:
        self._open_stream = open_stream
        self._messages: asyncio.Queue[Any] = asyncio.Queue()
        self._reading: asyncio.Task[None] | None = None
        self._run_id: asyncio.Future[str | None] = (
            asyncio.get_running_loop().create_future()
        )
        self._stop_reason: str | None = None
        self._failure: Exception | None = None
        self._first_attempt = False
        self._read_to_end = False
        #: Whether Letta answered the request, so a run may exist.
        self.opened = False

    def start(self) -> None:
        """Send the request and keep reading its answer."""
        self._reading = asyncio.create_task(self._read(), name="letta-run-response")

    async def messages(self) -> AsyncIterator[Any]:
        """Each message as it arrives, then the failure that ended the response."""
        while (message := await self._messages.get()) is not _END:
            yield message
        if self._failure is not None:
            raise self._failure

    async def run_id(self) -> str | None:
        """The run's id, sent in its first frame; ``None`` if none ever came."""
        return await asyncio.shield(self._run_id)

    @property
    def cancelled(self) -> bool:
        """Whether Letta reported the run cancelled rather than completed."""
        return self._stop_reason == CANCELLED_STOP_REASON

    async def why_unproven(self) -> str | None:
        """Read to the end; why that end proves nothing about the run's worker,
        or ``None`` when it shows that the worker finished.

        A completion is typed by the worker as it finishes. A cancellation is
        typed while the worker may still run, so it counts only with the clean
        end behind it. A re-sent request may have left an earlier run behind.
        """
        if self._reading is not None:
            await asyncio.wait({self._reading})
        if self.opened and not self._first_attempt:
            return "the client re-sent the request"
        if self._read_to_end and self._stop_reason is None:
            return "its response ended without a stop reason"
        if self._read_to_end or (self._stop_reason and not self.cancelled):
            return None
        return f"its response was cut off ({type(self._failure).__name__})"

    def close(self) -> None:
        """Stop reading; a run still working goes on unobserved."""
        if self._reading is not None:
            self._reading.cancel()

    async def _read(self) -> None:
        try:
            stream = await self._open_stream()
            self.opened = True
            sent = stream.response.request.headers
            self._first_attempt = sent.get(RETRY_COUNT_HEADER) == _FIRST_ATTEMPT
            try:
                async for message in stream:
                    self._observe(message)
                    self._messages.put_nowait(message)
                self._read_to_end = True
            finally:
                await stream.close()
        except Exception as error:  # noqa: BLE001 -- raised to the turn by ``messages``
            self._failure = error
        finally:
            if not self._run_id.done():
                self._run_id.set_result(None)
            self._messages.put_nowait(_END)

    def _observe(self, message: Any) -> None:
        run_id = getattr(message, "run_id", None)
        if run_id and not self._run_id.done():
            self._run_id.set_result(run_id)
        if (
            self._stop_reason is None
            and getattr(message, "message_type", None) == "stop_reason"
        ):
            self._stop_reason = message.stop_reason
