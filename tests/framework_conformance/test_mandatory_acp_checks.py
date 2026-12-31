"""No ACP preset replaces the checks that keep tool calls with their turn."""

from __future__ import annotations

import pytest

from tests.framework_conformance.outcomeprobes import band_adapters
from tests.framework_conformance.toolownership import (
    MANDATORY_ACP_CHECKS,
    replaced_acp_checks,
)


class TestMandatoryACPChecks:
    def test_every_preset_inherits_them_and_they_are_final(self) -> None:
        pytest.importorskip("acp")
        adapters = band_adapters()
        base = adapters["ACPClientAdapter"]
        presets = [cls for cls in adapters.values() if issubclass(cls, base)]

        assert {cls.__name__: replaced_acp_checks(cls, base) for cls in presets} == {
            cls.__name__: set() for cls in presets
        }
        assert all(
            getattr(getattr(base, name), "__final__", False)
            for name in MANDATORY_ACP_CHECKS
        )

    @pytest.mark.parametrize("name", MANDATORY_ACP_CHECKS)
    def test_a_preset_replacing_one_is_noticed(self, name: str) -> None:
        pytest.importorskip("acp")
        base = band_adapters()["ACPClientAdapter"]
        preset = type("Preset", (base,), {name: lambda self, *args: True})

        assert replaced_acp_checks(preset, base) == {name}
