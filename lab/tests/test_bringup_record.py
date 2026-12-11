"""Tests for the per-lane bring-up record and its up.sh wiring.

The record (lab/state/BRINGUP.json) keeps one entry per topology lane
naming when that lane last came up, with which flags, at which pins, on
which host. It is gitignored lab state, so a normal bring-up leaves the
checkout clean; the committed lab/BRINGUP.json is its schema fixture.
Entries persist across lane switches, the serialization stays stable
(sorted keys, two-space indent, trailing newline), and up.sh updates it
on the same exit paths that record the last-bringup state.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from medre_lab import presets

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bringup_record = _load("bringup_record", ROOT / "lab/bringup_record.py")
last_bringup = _load("last_bringup", ROOT / "lab/last_bringup.py")

UP_SH = (ROOT / "lab" / "up.sh").read_text(encoding="utf-8")
SEED = json.loads((ROOT / "lab/BRINGUP.json").read_text(encoding="utf-8"))


def write_lock(tmp_path: Path) -> None:
    (tmp_path / "sources.lock.json").write_text("{}\n", encoding="utf-8")


def lock_digest(tmp_path: Path) -> str:
    return hashlib.sha256((tmp_path / "sources.lock.json").read_bytes()).hexdigest()


def test_the_seed_record_is_an_empty_schema_index():
    assert SEED == {"lanes": {}, "schema": bringup_record.SCHEMA}


def test_topology_vocabulary_stays_in_step():
    assert bringup_record.TOPOLOGIES == last_bringup.TOPOLOGIES
    assert bringup_record.TOPOLOGIES == presets.TOPOLOGIES


def test_an_entry_names_when_flags_pins_and_host(tmp_path: Path):
    write_lock(tmp_path)
    record = bringup_record.write_record(
        tmp_path,
        "base",
        ["--skip-build"],
        ["mmrelay_head=" + "a" * 40, "medre_core=" + "b" * 40],
        recorded_at="2026-12-10T00:00:00Z",
        host="lab-host",
    )
    assert record["lanes"]["base"] == {
        "flags": ["--skip-build"],
        "host": "lab-host",
        "pins": {"medre_core": "b" * 40, "mmrelay_head": "a" * 40},
        "recorded_at": "2026-12-10T00:00:00Z",
        "sources_lock_sha256": lock_digest(tmp_path),
    }


def test_lanes_persist_across_switches_and_updates_replace_one_lane(tmp_path: Path):
    write_lock(tmp_path)
    bringup_record.write_record(
        tmp_path, "base", [], ["mmrelay_head=a"], recorded_at="2026-12-01T00:00:00Z"
    )
    bringup_record.write_record(
        tmp_path,
        "openhop",
        ["--openhop"],
        ["openhop_core=b"],
        recorded_at="2026-12-02T00:00:00Z",
    )
    on_disk = json.loads(
        (tmp_path / "lab/state/BRINGUP.json").read_text(encoding="utf-8")
    )
    assert on_disk["lanes"]["base"]["recorded_at"] == "2026-12-01T00:00:00Z"
    bringup_record.write_record(
        tmp_path, "openhop", [], ["openhop_core=c"], recorded_at="2026-12-03T00:00:00Z"
    )
    on_disk = json.loads(
        (tmp_path / "lab/state/BRINGUP.json").read_text(encoding="utf-8")
    )
    assert on_disk["lanes"]["base"]["recorded_at"] == "2026-12-01T00:00:00Z"
    assert on_disk["lanes"]["openhop"]["pins"] == {"openhop_core": "c"}


def test_the_file_stays_diff_friendly(tmp_path: Path):
    write_lock(tmp_path)
    bringup_record.write_record(tmp_path, "base", [], ["mmrelay_head=a"], host="h")
    text = (tmp_path / "lab/state/BRINGUP.json").read_text(encoding="utf-8")
    assert text == json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"


def test_a_lock_mismatch_or_missing_lock_refuses_the_record(tmp_path: Path):
    write_lock(tmp_path)
    with pytest.raises(ValueError, match="source lock changed"):
        bringup_record.write_record(
            tmp_path, "base", [], [], expected_lock_sha256="0" * 64
        )
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="sources.lock.json is missing"):
        bringup_record.write_record(empty, "base", [], [])


def test_pins_are_validated(tmp_path: Path):
    write_lock(tmp_path)
    with pytest.raises(ValueError, match="KEY=VALUE"):
        bringup_record.write_record(tmp_path, "base", [], ["novalue"])
    with pytest.raises(ValueError, match="KEY=VALUE"):
        bringup_record.write_record(tmp_path, "base", [], ["mmrelay_branch="])
    with pytest.raises(ValueError, match="snake_case"):
        bringup_record.write_record(tmp_path, "base", [], ["Upper=x"])
    with pytest.raises(ValueError, match="duplicate"):
        bringup_record.write_record(tmp_path, "base", [], ["a_pin=1", "a_pin=2"])


def test_the_record_is_written_through_the_command_line(tmp_path: Path):
    """The recorder is driven the way the shell drives it."""
    write_lock(tmp_path)
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "lab/bringup_record.py"),
            "--topology",
            "websocket",
            "--flag=--skip-build",
            "--pin=ws_node_firmware=2.8.3",
            "--lab-root",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    entry = json.loads(
        (tmp_path / "lab/state/BRINGUP.json").read_text(encoding="utf-8")
    )
    assert entry["lanes"]["websocket"]["flags"] == ["--skip-build"]
    assert entry["lanes"]["websocket"]["pins"] == {"ws_node_firmware": "2.8.3"}
    assert json.loads(result.stdout) == entry["lanes"]["websocket"]


def test_up_sh_writes_the_lane_record_after_the_state_record():
    """The lane record rides the existing recorder, after the state one."""
    assert "python3 lab/last_bringup.py" in UP_SH
    lane_call = UP_SH.index("python3 lab/bringup_record.py")
    assert lane_call > UP_SH.index("python3 lab/last_bringup.py")
    assert lane_call < UP_SH.index('log "Interop lab is UP"')
    # The write target is the gitignored state path; the tracked fixture is
    # never written by a bring-up.
    assert "could not record lab/state/BRINGUP.json" in UP_SH
    assert ">lab/BRINGUP.json" not in UP_SH
    assert "record lab/BRINGUP.json" not in UP_SH


def test_up_sh_records_the_mmrelay_branch_only_when_the_checkout_has_one():
    """A fetched sources checkout is detached at its pin: git --show-current
    is empty there, and the record refuses an empty pin value, so the
    wiring must not pass one. The head pin carries the revision either
    way, and a checkout without a HEAD cannot be recorded at all.
    """
    branch_gate = UP_SH.index("if [[ -n ${BRANCH} ]]; then")
    branch_pin = UP_SH.index('"--pin=mmrelay_branch=${BRANCH}"')
    assert branch_pin > branch_gate
    bare = UP_SH.replace('"--pin=mmrelay_branch=${BRANCH}"', "")
    assert '"--pin=mmrelay_branch="' not in bare
    assert "cannot name what the rig ran on" in UP_SH


def test_the_record_paths_split_between_fixture_and_state():
    ignored = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", "lab/state/BRINGUP.json"],
        check=False,
    ).returncode
    assert ignored == 0, "per-run records must land in gitignored lab/state/"
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "-q", "lab/BRINGUP.json"],
        check=False,
    ).returncode
    assert tracked == 1, "the schema fixture must stay committable"


def test_a_simulated_bring_up_leaves_the_checkout_clean(tmp_path: Path):
    """Writing the record never dirties the tree, even with the fixture committed."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("lab/state/\n", encoding="utf-8")
    (tmp_path / "sources.lock.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "lab").mkdir()
    (tmp_path / "lab" / "BRINGUP.json").write_text(
        (ROOT / "lab/BRINGUP.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.email=t@example.test",
            "-c",
            "user.name=t",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "lab/bringup_record.py"),
            "--topology",
            "base",
            "--pin=mmrelay_head=" + "a" * 40,
            "--lab-root",
            str(tmp_path),
        ],
        check=True,
        capture_output=True,
    )
    assert (tmp_path / "lab/state/BRINGUP.json").is_file()
    status = subprocess.run(
        ["git", "-C", str(tmp_path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert status.stdout == ""


def test_the_failure_handler_feeds_the_container_list_to_the_filter():
    """started_by_this_run reads the running project containers from stdin.
    A bare command substitution lets it read the script's stdin instead,
    which is empty under a non-interactive bring-up, so the handler would
    release nothing: a failed bring-up strands every container it
    started. The listing is also a docker probe like any other: it sits
    behind the docker phase (pre-docker refusals never consult docker)
    and tolerates the daemon failing under the caller's set -e.
    """
    piped = re.search(
        r'names="\$\(docker ps .+?\|\s*started_by_this_run \|\| true\s*\)"',
        UP_SH,
        re.S,
    )
    assert piped, "the handler pipes the running container list into the filter"
    assert "com.docker.compose.project=" in piped.group(0)
    bare = UP_SH.replace(piped.group(0), "")
    assert "$(started_by_this_run)" not in bare
    gate = UP_SH.index("if ((PRE_DOCKER_PHASE)); then")
    assert UP_SH.index(piped.group(0)) > gate


# Each child slows its own read of the record. An unlocked
# read-modify-write then loses a lane on every run instead of only when
# process startups happen to interleave.
SLOW_WRITER = """
import sys
import time

sys.path.insert(0, sys.argv[1])
import bringup_record

real_read = bringup_record.read_record


def slow_read(lab_root):
    record = real_read(lab_root)
    time.sleep(0.3)
    return record


bringup_record.read_record = slow_read
sys.exit(
    bringup_record.main(["--lab-root", sys.argv[2], "--topology", sys.argv[3]])
)
"""


def test_concurrent_lane_publications_keep_every_entry(tmp_path: Path):
    write_lock(tmp_path)
    children = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                SLOW_WRITER,
                str(ROOT / "lab"),
                str(tmp_path),
                lane,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for lane in bringup_record.TOPOLOGIES
    ]
    try:
        for child in children:
            _, stderr = child.communicate(timeout=15)
            assert child.returncode == 0, stderr
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate()
    assert set(bringup_record.read_record(tmp_path)["lanes"]) == set(
        bringup_record.TOPOLOGIES
    )
