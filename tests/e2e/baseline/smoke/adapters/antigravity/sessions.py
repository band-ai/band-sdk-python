"""Check private Antigravity session directories."""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from pathlib import Path


def assert_private_homes(homes: Sequence[Path]) -> None:
    """Check distinct native directories and the host's private-mode contract."""
    from band.adapters.antigravity_acp import (  # noqa: PLC0415 -- optional acp extra
        PRIVATE_HOME_MODE,
    )

    assert len({home.resolve() for home in homes}) == len(homes)
    for home in homes:
        assert home.is_dir()
        assert home.resolve() == home
        # Windows directory modes do not represent ACL privacy.
        if os.name != "nt":
            assert stat.S_IMODE(home.stat().st_mode) == PRIVATE_HOME_MODE
