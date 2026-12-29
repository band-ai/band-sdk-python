"""Request native stop after a successful tool acknowledgement."""

from __future__ import annotations

from band.integrations.omp.rpc import OmpRpcClient
from band.integrations.omp.wire import OmpHostToolCall, OmpToolResult
from tests.integrations.omp.peers.acknowledgements import ADMIT_STOP_SIBLING
from tests.integrations.omp.rpc.events import EventRecorder


class StoppingObserver(EventRecorder):
    def __init__(self) -> None:
        super().__init__()
        self.client: OmpRpcClient | None = None
        self.admit_sibling = False
        self.sibling_admitted = False
        self.tool_call_ids: list[str] = []

    async def on_tool(self, call: OmpHostToolCall) -> OmpToolResult:
        assert self.client is not None
        self.tool_call_ids.append(call.id)
        self.client.stop_after_tool(call.id)
        if self.admit_sibling:
            await self.client.request(ADMIT_STOP_SIBLING)
            self.sibling_admitted = True
        return OmpToolResult(content=[])
