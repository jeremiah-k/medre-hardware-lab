"""Offline contract checks for the maps.py plugin-data --contains row filter."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAPS = ROOT / "scenarios/lib/maps.py"

DEVICE_ID = "!aaaa1111"  # relay device row: telemetry history, never the seed
SEED_ID = "!bbbb2222"  # the node the scenario seeds from
SEED_TIME = 1797806069
CONTAINS = f'"time": {SEED_TIME}'
MISSING = '"time": 1700000000'


def make_plugin_data_db(tmp_path: Path) -> str:
    """Ephemeral plugin_data table shaped like mmrelay's, with two rows.

    The device row's data never carries the seed substring; only the seed
    row does. This is the retained-volume shape the scenario must survive.
    """
    path = tmp_path / "meshtastic.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE plugin_data (plugin_name TEXT, meshtastic_id TEXT, data TEXT,"
        " PRIMARY KEY (plugin_name, meshtastic_id))"
    )
    conn.executemany(
        "INSERT INTO plugin_data (plugin_name, meshtastic_id, data) VALUES (?, ?, ?)",
        (
            (
                "telemetry",
                DEVICE_ID,
                json.dumps([{"time": 1797776223, "batteryLevel": 101}]),
            ),
            (
                "telemetry",
                SEED_ID,
                json.dumps([{"time": SEED_TIME, "batteryLevel": 84}]),
            ),
        ),
    )
    conn.commit()
    conn.close()
    return str(path)


def run_maps(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(MAPS), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_contains_returns_only_matching_rows(tmp_path):
    db = make_plugin_data_db(tmp_path)

    waited = run_maps(
        "plugin-data", db, "telemetry", "--wait", "5", "--contains", CONTAINS
    )
    assert waited.returncode == 0
    assert [row["meshtastic_id"] for row in json.loads(waited.stdout)["rows"]] == [
        SEED_ID
    ]

    immediate = run_maps("plugin-data", db, "telemetry", "--contains", CONTAINS)
    assert immediate.returncode == 0
    assert [row["meshtastic_id"] for row in json.loads(immediate.stdout)["rows"]] == [
        SEED_ID
    ]


def test_contains_no_match_fails_loudly(tmp_path):
    db = make_plugin_data_db(tmp_path)

    expired = run_maps(
        "plugin-data", db, "telemetry", "--wait", "2.5", "--contains", MISSING
    )
    assert expired.returncode == 1
    payload = json.loads(expired.stdout)
    assert payload["rows"] == []
    assert MISSING in payload["error"]
    assert "within 2.5s" in payload["error"]

    immediate = run_maps("plugin-data", db, "telemetry", "--contains", MISSING)
    assert immediate.returncode == 1
    payload = json.loads(immediate.stdout)
    assert payload["rows"] == []
    assert MISSING in payload["error"]


def test_without_contains_all_rows_are_returned(tmp_path):
    db = make_plugin_data_db(tmp_path)

    result = run_maps("plugin-data", db, "telemetry")
    assert result.returncode == 0
    rows = json.loads(result.stdout)["rows"]
    assert {row["meshtastic_id"] for row in rows} == {DEVICE_ID, SEED_ID}
