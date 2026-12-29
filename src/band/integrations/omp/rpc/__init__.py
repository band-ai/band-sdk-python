"""Persistent subprocess transport for OMP's native JSONL RPC protocol."""

from __future__ import annotations

from band.integrations.omp.rpc.client import OmpRpcClient
from band.integrations.omp.rpc.errors import (
    OmpCompletionTimeout,
    OmpProcessError,
    OmpPromptError,
    OmpProtocolError,
    OmpRpcError,
)

__all__ = [
    "OmpCompletionTimeout",
    "OmpProcessError",
    "OmpPromptError",
    "OmpProtocolError",
    "OmpRpcClient",
    "OmpRpcError",
]
