"""Host-selected eager task factories (Python 3.12+)."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

requires_eager_tasks = pytest.mark.skipif(
    sys.version_info < (3, 12), reason="eager task factories need Python 3.12"
)


@contextmanager
def eager_tasks() -> Iterator[None]:
    """Run new tasks' first step inside ``create_task``, as a host may choose."""
    loop = asyncio.get_running_loop()
    previous = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        yield
    finally:
        loop.set_task_factory(previous)
