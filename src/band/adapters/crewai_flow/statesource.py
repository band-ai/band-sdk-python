"""Where a CrewAI Flow turn reads its orchestration state from."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from band.converters.crewai_flow import CrewAIFlowSessionState
from band.core.exceptions import BandConfigError, BandToolError
from band.core.protocols import AgentToolsProtocol
from band.core.timestamps import assume_utc
from band.core.types import metadata_to_dict

logger = logging.getLogger(__name__)

_DEFAULT_PAGE_SIZE = 100

_DEFAULT_CACHE_SIZE = 32


@runtime_checkable
class CrewAIFlowStateSource(Protocol):
    """Hydrates raw task-event dicts for the converter.

    Implementations decide where the events come from. The default routes
    through ``tools.fetch_room_context`` (REST per turn, with caching). The
    test-only history source reads ``AgentInput.history`` directly and is
    explicitly opt-in.
    """

    async def load_task_events(
        self,
        *,
        room_id: str,
        metadata_namespace: str,
        tools: AgentToolsProtocol,
        history: Any,
    ) -> list[dict[str, Any]]:
        """Return raw task-event dicts ordered ascending by inserted_at."""
        ...


def _metadata_dict(item: dict[str, Any]) -> dict[str, Any]:
    """An item's ``metadata`` field as a plain dict."""
    return metadata_to_dict(item.get("metadata"), exclude_none=True)


class RoomCacheEntry:
    __slots__ = ("events", "latest_inserted_at", "seen_event_ids")

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.latest_inserted_at: datetime | None = None
        self.seen_event_ids: set[str] = set()


class RestCrewAIFlowStateSource:
    """Default state source.

    Calls ``tools.fetch_room_context`` page by page, filters to task events
    that carry the configured metadata namespace, and orders by
    ``(inserted_at, message_id)`` ascending. Maintains an LRU cache keyed by
    ``(room_id, metadata_namespace)``; on cache hit the source scans until the
    tail because the platform endpoint is oldest-first and has no cursor.

    Args:
        page_size: page size for pagination (max 100 per platform contract).
        cache_size: LRU bound for room caches (default 32).
        retry_attempts: number of retries on a REST exception before raising
            ``BandToolError``. Default 1 (one retry beyond the initial
            attempt).
    """

    def __init__(
        self,
        *,
        page_size: int = _DEFAULT_PAGE_SIZE,
        cache_size: int = _DEFAULT_CACHE_SIZE,
        retry_attempts: int = 1,
    ) -> None:
        if page_size < 1 or page_size > 100:
            raise BandConfigError("page_size must be in [1, 100] (platform max is 100)")
        if cache_size < 1:
            raise BandConfigError("cache_size must be >= 1")
        self._page_size = page_size
        self._cache_size = cache_size
        self._retry_attempts = max(0, retry_attempts)
        self._cache: OrderedDict[tuple[str, str], RoomCacheEntry] = OrderedDict()

    async def load_task_events(
        self,
        *,
        room_id: str,
        metadata_namespace: str,
        tools: AgentToolsProtocol,
        history: Any,
    ) -> list[dict[str, Any]]:
        cache_key = (room_id, metadata_namespace)
        entry = self._cache.get(cache_key)
        if entry is None:
            entry = RoomCacheEntry()
            self._cache[cache_key] = entry
            self._evict_if_needed()
            return await self._full_fetch(
                room_id=room_id,
                metadata_namespace=metadata_namespace,
                tools=tools,
                entry=entry,
            )

        # Cache hit: the platform endpoint is oldest-first and has no cursor, so
        # scan pages until the short page and append only events past the cached
        # high-water mark.
        self._cache.move_to_end(cache_key)
        return await self._incremental_fetch(
            room_id=room_id,
            metadata_namespace=metadata_namespace,
            tools=tools,
            entry=entry,
        )

    async def _fetch_page(
        self,
        *,
        room_id: str,
        page: int,
        tools: AgentToolsProtocol,
    ) -> dict[str, Any]:
        attempt = 0
        last_exc: Exception | None = None
        while attempt <= self._retry_attempts:
            try:
                return await tools.fetch_room_context(
                    room_id=room_id, page=page, page_size=self._page_size
                )
            except Exception as exc:  # pragma: no cover - reraise after retries  # noqa: BLE001 -- tool calls may raise any exception type; must surface to the LLM as an error string, not crash the turn
                last_exc = exc
                attempt += 1
                if attempt > self._retry_attempts:
                    break
                await asyncio.sleep(0.1 * attempt)
        raise BandToolError(
            f"fetch_room_context failed for room {room_id}: {last_exc}"
        ) from last_exc

    @staticmethod
    def _is_task_event(item: dict[str, Any], namespace: str) -> bool:
        if item.get("message_type") != "task":
            return False
        return namespace in _metadata_dict(item)

    @staticmethod
    def _coerce_inserted_at(value: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return assume_utc(value)
        if isinstance(value, str):
            try:
                dt = datetime.fromisoformat(value)
            except ValueError:
                return None
            return assume_utc(dt)
        return None

    async def _full_fetch(
        self,
        *,
        room_id: str,
        metadata_namespace: str,
        tools: AgentToolsProtocol,
        entry: RoomCacheEntry,
    ) -> list[dict[str, Any]]:
        page = 1
        collected: list[dict[str, Any]] = []
        while True:
            response = await self._fetch_page(room_id=room_id, page=page, tools=tools)
            data = response.get("data") or []
            if not data:
                break
            for item in data:
                if self._is_task_event(item, metadata_namespace):
                    collected.append(item)
            if len(data) < self._page_size:
                break
            page += 1

        collected.sort(
            key=lambda e: (
                self._coerce_inserted_at(e.get("inserted_at"))
                or datetime.fromtimestamp(0, tz=UTC),
                str(e.get("id") or ""),
            )
        )
        entry.events = list(collected)
        if collected:
            last = collected[-1]
            entry.latest_inserted_at = self._coerce_inserted_at(last.get("inserted_at"))
        entry.seen_event_ids = {self._event_cache_key(e) for e in collected}
        return list(collected)

    async def _incremental_fetch(
        self,
        *,
        room_id: str,
        metadata_namespace: str,
        tools: AgentToolsProtocol,
        entry: RoomCacheEntry,
    ) -> list[dict[str, Any]]:
        new_events: list[dict[str, Any]] = []
        page = 1
        while True:
            response = await self._fetch_page(room_id=room_id, page=page, tools=tools)
            data = response.get("data") or []
            if not data:
                break
            for item in data:
                inserted = self._coerce_inserted_at(item.get("inserted_at"))
                event_key = self._event_cache_key(item)
                if event_key in entry.seen_event_ids:
                    continue
                if (
                    entry.latest_inserted_at is not None
                    and inserted is not None
                    and inserted < entry.latest_inserted_at
                ):
                    continue
                if self._is_task_event(item, metadata_namespace):
                    new_events.append(item)
            if len(data) < self._page_size:
                break
            page += 1

        if new_events:
            entry.events.extend(new_events)
            entry.events.sort(
                key=lambda e: (
                    self._coerce_inserted_at(e.get("inserted_at"))
                    or datetime.fromtimestamp(0, tz=UTC),
                    str(e.get("id") or e.get("message_id") or ""),
                )
            )
            last = entry.events[-1]
            entry.latest_inserted_at = self._coerce_inserted_at(last.get("inserted_at"))
            entry.seen_event_ids.update(self._event_cache_key(e) for e in new_events)
        return list(entry.events)

    def clear_room(self, room_id: str, metadata_namespace: str | None = None) -> None:
        if metadata_namespace is None:
            keys = [key for key in self._cache if key[0] == room_id]
            for key in keys:
                self._cache.pop(key, None)
            return
        self._cache.pop((room_id, metadata_namespace), None)

    def _event_cache_key(self, event: dict[str, Any]) -> str:
        event_id = event.get("id") or event.get("message_id")
        if event_id:
            return f"id:{event_id}"
        inserted = self._coerce_inserted_at(event.get("inserted_at"))
        return (
            "anon:"
            f"{inserted.isoformat() if inserted else ''}:"
            f"{event.get('message_type') or ''}:"
            f"{event.get('content') or ''}:"
            f"{event.get('metadata')!r}"
        )

    def _evict_if_needed(self) -> None:
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)


class HistoryCrewAIFlowStateSource:
    """Reads task events from ``AgentInput.history`` directly.

    The default preprocessor only hydrates history on bootstrap turns, so this
    source is intentionally opt-in for tests and deployments that never need
    post-bootstrap reconstruction. Use ``RestCrewAIFlowStateSource`` for normal
    room lifecycles.
    """

    def __init__(self, *, acknowledge_test_only: bool = False) -> None:
        if acknowledge_test_only is not True:
            raise BandConfigError(
                "HistoryCrewAIFlowStateSource is for tests and bootstrap-only "
                "deployments. Pass acknowledge_test_only=True to construct it. "
                "For production, use RestCrewAIFlowStateSource."
            )
        self._warned_empty = False

    async def load_task_events(
        self,
        *,
        room_id: str,
        metadata_namespace: str,
        tools: AgentToolsProtocol,
        history: Any,
    ) -> list[dict[str, Any]]:
        if isinstance(history, CrewAIFlowSessionState):
            return [
                {
                    "id": f"history:{run_id}",
                    "message_type": "task",
                    "inserted_at": datetime.now(UTC).isoformat(),
                    "metadata": {
                        metadata_namespace: run.model_dump(
                            mode="json", exclude_none=True
                        )
                    },
                }
                for run_id, run in history.runs.items()
            ]

        events: list[dict[str, Any]] = []
        raw = self._extract_history(history)
        if not raw and not self._warned_empty:
            logger.warning(
                "HistoryCrewAIFlowStateSource: AgentInput.history is empty on "
                "a non-bootstrap turn. State will be lost. If you see this in "
                "production, switch to RestCrewAIFlowStateSource."
            )
            self._warned_empty = True
        for item in raw:
            if not isinstance(item, dict):
                continue
            if item.get("message_type") != "task":
                continue
            if metadata_namespace in _metadata_dict(item):
                events.append(item)
        return events

    @staticmethod
    def _extract_history(history: Any) -> list[dict[str, Any]]:
        if history is None:
            return []
        if isinstance(history, list):
            return history
        for attr in ("raw", "messages", "items"):
            value = getattr(history, attr, None)
            if isinstance(value, list):
                return value
        return []
