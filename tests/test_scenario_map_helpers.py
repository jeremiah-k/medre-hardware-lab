"""The map-wait payload contract behind the untrusted drop assertion.

`maps.py rows-for-event --wait` prints rows:[] with "waited": true on an
exhausted window — and that alone is NOT absence evidence: the same payload
shape carries a sqlite read error in "error" when the map never became
readable during the poll. Only a clean timeout names the exact reason
("timed out waiting for map row"), which is the string the untrusted
forged-envelope scenario requires before it accepts an empty map. These
tests pin that distinction so a read failure can never satisfy the drop
assertion as a timeout.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAPS = ROOT / "scenarios" / "lib" / "maps.py"
TIMEOUT_REASON = "timed out waiting for map row"


def load_maps():
    spec = importlib.util.spec_from_file_location("scenario_maps", MAPS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def create_map(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE message_map ("
        " id INTEGER PRIMARY KEY, matrix_event_id TEXT,"
        " meshtastic_id TEXT, meshtastic_text TEXT)"
    )
    conn.execute(
        "INSERT INTO message_map (matrix_event_id, meshtastic_id,"
        " meshtastic_text) VALUES ('evt-present', 'pkt-1', 'hello')"
    )
    conn.commit()
    conn.close()


def run_rows_for_event(
    db: Path, event_id: str, wait: float
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(MAPS),
            "rows-for-event",
            str(db),
            event_id,
            "--wait",
            str(wait),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_wait_row_returns_the_matched_rows(tmp_path):
    maps = load_maps()
    db = tmp_path / "map.sqlite"
    create_map(db)
    rows, reason = maps.wait_row(str(db), "matrix_event_id = ?", ("evt-present",), 2.0)
    assert rows is not None and len(rows) == 1
    assert rows[0]["meshtastic_text"] == "hello"
    assert reason == ""


def test_exhausted_wait_prints_the_timeout_reason(tmp_path):
    """A readable map with no matching row: rows are empty, and "error" is
    the exact timeout reason the drop assertion requires."""
    db = tmp_path / "map.sqlite"
    create_map(db)
    result = run_rows_for_event(db, "evt-missing", wait=1.0)
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["rows"] == []
    assert payload["waited"] is True
    assert payload["error"] == TIMEOUT_REASON


def test_unreadable_map_is_distinguishable_from_a_timeout(tmp_path):
    """A map that cannot be opened at all must NOT surface the timeout
    reason: the payload's "error" carries the sqlite failure, so the
    scenario's absence check fails instead of passing on an unchecked map."""
    missing = tmp_path / "no-such-map.sqlite"
    result = run_rows_for_event(missing, "evt-any", wait=1.0)
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["rows"] == []
    assert payload["waited"] is True
    assert payload["error"] != TIMEOUT_REASON
    assert "unable to open database file" in payload["error"]
