"""Offline negative-observation checks for the normal attachment scenario."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scenarios/scenario-normal-attachments.sh"


@pytest.mark.parametrize(
    "payload,expected",
    [
        ('{"matches": []}', "0"),
        ('{"matches":[{},{}]}', "2"),
        ('{"matches":null}', None),
        ('{"error":"unavailable"}', None),
        ('{"matches":["not an event"]}', None),
        ("not json", None),
    ],
)
def test_scan_match_count_requires_valid_observation(payload, expected):
    # Source only the small pure helper; do not bring up the rig.
    helper = SCRIPT.read_text().split("scan_match_count() {", 1)[1].split("\n}", 1)[0]
    result = subprocess.run(
        [
            "bash",
            "-c",
            'tools_exec() { "$@"; }\nscan_match_count() {'
            + helper
            + '\n}\nscan_match_count "$1"',
            "bash",
            payload,
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected


@pytest.mark.parametrize(
    "overrides,valid",
    [
        ({}, True),
        ({"ciphertext": {"key": {"ciphertext": "x"}}}, False),
        ({"session_id": None}, False),
        ({"session_id": 3}, False),
        ({"ciphertext": ""}, False),
        ({"msgtype": None}, False),
        ({"body": "plaintext"}, False),
        ({"url": "mxc://server/id"}, False),
        ({"algorithm": "m.olm.v1.curve25519-aes-sha2"}, False),
    ],
)
def test_megolm_fields_require_actual_outer_event_shape(overrides, valid):
    import json

    content = {
        "algorithm": "m.megolm.v1.aes-sha2",
        "session_id": "session",
        "ciphertext": "ciphertext",
        **overrides,
    }
    helper = SCRIPT.read_text().split("megolm_fields() {", 1)[1].split("\n}", 1)[0]
    result = subprocess.run(
        [
            "bash",
            "-c",
            'tools_exec() { "$@"; }\nmegolm_fields() {'
            + helper
            + '\n}\nmegolm_fields "$1"',
            "bash",
            json.dumps({"event": {"content": content}}),
        ],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert (result.returncode == 0) == valid
