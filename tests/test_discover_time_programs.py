"""Safety tests for the read-only time-program discovery script."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "discover_time_programs",
    Path(__file__).resolve().parents[1] / "scripts" / "discover_time_programs.py",
)
dtp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(dtp)


def test_builds_only_get_frames():
    assert dtp.build_get_vg(0x02, 0x00, 0x2533, 0x02, 1) == "010200253302000100"


def test_rejects_non_get_and_foreign_modules():
    with pytest.raises(RuntimeError):
        dtp.assert_read_only("030200253302000102")
    with pytest.raises(ValueError):
        dtp.build_get_vg(0x07, 0x00, 0x2533, 0x02, 1)


def test_parse_range_and_response():
    assert dtp.parse_range("0x10-0x12,0x20") == [0x10, 0x11, 0x12, 0x20]
    r = dtp.parse_resp("02020025340200020168")
    assert r["cm"] == 2 and r["va"] == "0168"
    assert "min=06:00" in dtp.interpretations("0168")

