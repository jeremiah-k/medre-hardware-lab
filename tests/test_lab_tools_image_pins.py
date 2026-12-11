"""The lab-tools image pins a vodozemac release its python base can load.

vodozemac publishes one wheel set per CPython ABI: 0.9.0.post2 stops at
cp314, and cp315 wheels first appear in 0.10.0. The tools image runs the
pinned python:3.15 base, so the exact pin must stay at or above that
release or the build fails to resolve the wheel and every lane that
provisions or smokes through lab-tools is unbuildable.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

VODOZEMAC_WHEEL_FLOOR = (0, 10)  # first release publishing cp315 wheels


def test_the_lab_tools_vodozemac_pin_ships_cpython_315_wheels():
    text = (ROOT / "lab/tools/Dockerfile").read_text(encoding="utf-8")
    match = re.search(r'"vodozemac==([^"]+)"', text)
    assert match, "lab/tools pins vodozemac exactly so channel setup matches CI"
    major, minor = (int(part) for part in match.group(1).split(".")[:2])
    assert (
        major,
        minor,
    ) >= VODOZEMAC_WHEEL_FLOOR, (
        "the pinned python:3.15 base needs a vodozemac release with cp315 wheels"
    )
