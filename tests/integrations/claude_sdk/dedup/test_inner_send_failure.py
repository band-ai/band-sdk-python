"""InnerSendFailure behavior."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from band.core.exceptions import (
    MessageDeliveryUnknownError,
    MessagePostError,
    MessagePostKind,
)
from band.integrations.claude_sdk.dedup_tools import (
    DedupingAgentTools,
)
from tests.integrations.claude_sdk.dedup.kit import _make_inner


class TestInnerSendFailure:
    """Only a definitive failure permits an immediate repeat of a tool send."""

    @pytest.mark.asyncio
    async def test_lost_acknowledgement_stays_unknown_on_redelivery(self) -> None:
        key = "c43e2c2c-f9f4-4bc5-adf2-078b2ce5d343"
        inner = _make_inner()
        inner.send_message.side_effect = MessageDeliveryUnknownError(
            idempotency_key=key, cause=TimeoutError()
        )
        wrapper = DedupingAgentTools(inner)
        with pytest.raises(MessageDeliveryUnknownError):
            await wrapper.send_message("hi", ["alice"])
        with pytest.raises(MessageDeliveryUnknownError) as recovered:
            await wrapper.send_message("hi", ["alice"])
        assert recovered.value.idempotency_key == key
        assert recovered.value.cause is None
        assert inner.send_message.await_count == 1

    @pytest.mark.asyncio
    async def test_recipient_parse_failure_cannot_repeat_a_stored_message(self) -> None:
        error = MessagePostError.classified(
            MessagePostKind.UNCONFIRMED_RECIPIENT, "message already stored"
        )
        inner = _make_inner()
        inner.send_message.side_effect = error
        wrapper = DedupingAgentTools(inner)
        for _ in range(2):
            with pytest.raises(MessagePostError) as caught:
                await wrapper.send_message("hi", ["alice"])
            assert caught.value.kind == MessagePostKind.UNCONFIRMED_RECIPIENT
            assert caught.value.detail == "message already stored"
        assert inner.send_message.await_count == 1

    @pytest.mark.asyncio
    async def test_inner_exception_propagates(self):
        inner = _make_inner()
        inner.send_message = AsyncMock(side_effect=RuntimeError("boom"))
        wrapper = DedupingAgentTools(inner)

        with pytest.raises(RuntimeError, match="boom"):
            await wrapper.send_message("hi", ["alice"])

    @pytest.mark.asyncio
    async def test_inner_failure_does_not_poison_cache(self):
        """A retry after a transient failure must reach the inner tools.

        If the wrapper kept a cache entry for the failed call, a follow-up
        retry would dedup against nothing useful and return a stale or
        bogus value.  A known refusal permits a later deliberate send.
        """
        inner = _make_inner()
        calls: list[int] = [0]

        async def flaky(content, mentions=None):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("transient")
            return {"id": "msg-recovered"}

        inner.send_message = AsyncMock(side_effect=flaky)
        wrapper = DedupingAgentTools(inner)

        with pytest.raises(RuntimeError):
            await wrapper.send_message("hi", ["alice"])

        result = await wrapper.send_message("hi", ["alice"])
        assert result == {"id": "msg-recovered"}
        assert calls[0] == 2

    @pytest.mark.asyncio
    async def test_recovered_call_then_dedupes_subsequent_duplicate(self):
        """After the recovery POST succeeds, the wrapper resumes deduping
        subsequent duplicates against the recovered result."""
        inner = _make_inner()
        calls: list[int] = [0]

        async def flaky(content, mentions=None):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("transient")
            return {"id": "msg-recovered"}

        inner.send_message = AsyncMock(side_effect=flaky)
        wrapper = DedupingAgentTools(inner)

        with pytest.raises(RuntimeError):
            await wrapper.send_message("hi", ["alice"])
        await wrapper.send_message("hi", ["alice"])  # recovery POST
        await wrapper.send_message("hi", ["alice"])  # dedup hit

        assert calls[0] == 2
