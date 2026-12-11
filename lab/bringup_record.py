#!/usr/bin/env python3
"""Maintain the per-lane bring-up record (lab/state/BRINGUP.json).

``lab/up.sh`` calls this at the end of every bring-up that leaves a rig
UP, next to the last-bringup choices record. Normal runs must leave the
checkout clean, so the record lives in gitignored lab state and keeps
ONE entry per topology lane: when that lane last came up, with which
flags, at which source and image pins, on which host. Entries persist
across lane switches -- bringing one lane up never erases another
lane's last execution -- and every value is something the bring-up
already verified and printed; nothing generated (tokens, room ids,
manifests) is recorded. The committed twin ``lab/BRINGUP.json`` stays
an empty schema fixture, so the format stays reviewable without naming
any host.

The serialization is stable by construction: one lane key per topology,
sorted keys, two-space indent, trailing newline.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from last_bringup import TOPOLOGIES  # noqa: E402

RECORD_RELPATH = Path("lab/state/BRINGUP.json")
SCHEMA = 1
PIN_KEY_RE = re.compile(r"[a-z][a-z0-9_]*")


def lock_sha256(lab_root: Path) -> str:
    return hashlib.sha256(
        (Path(lab_root) / "sources.lock.json").read_bytes()
    ).hexdigest()


def read_record(lab_root: Path) -> dict:
    """The local record, or an empty one when no lane has recorded yet."""
    path = Path(lab_root) / RECORD_RELPATH
    if not path.is_file():
        return {"lanes": {}, "schema": SCHEMA}
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("schema") != SCHEMA or not isinstance(record.get("lanes"), dict):
        raise ValueError(f"{path} is not a schema {SCHEMA} bring-up record")
    return record


def parse_pins(pins: list[str]) -> dict[str, str]:
    """Validated KEY=VALUE pairs; keys are snake_case and unique."""
    parsed: dict[str, str] = {}
    for pin in pins:
        key, sep, value = pin.partition("=")
        if not sep or not value:
            raise ValueError(f"a pin must be KEY=VALUE, got {pin!r}")
        if not PIN_KEY_RE.fullmatch(key):
            raise ValueError(f"pin key {key!r} must be snake_case")
        if key in parsed:
            raise ValueError(f"duplicate pin {key!r}")
        parsed[key] = value
    return parsed


def write_record(
    lab_root: Path,
    topology: str,
    flags: list[str],
    pins: list[str],
    recorded_at: str | None = None,
    *,
    expected_lock_sha256: str | None = None,
    host: str | None = None,
) -> dict:
    """Serialize the lane update against other bring-up record writers."""
    if topology not in TOPOLOGIES:
        raise ValueError(
            f"topology {topology!r} must be one of: {', '.join(TOPOLOGIES)}"
        )
    if not (Path(lab_root) / "sources.lock.json").is_file():
        raise ValueError("sources.lock.json is missing; the record describes no rig")
    target = Path(lab_root) / RECORD_RELPATH
    target.parent.mkdir(parents=True, exist_ok=True)
    # Never lock the JSON inode: os.replace publishes a different inode.
    # This lock serializes record publication, not topology operations.
    with target.with_suffix(".lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        digest = lock_sha256(lab_root)
        if expected_lock_sha256 is not None and digest != expected_lock_sha256:
            raise ValueError("source lock changed during bring-up")
        entry = {
            "flags": list(flags),
            "host": host or socket.gethostname(),
            "pins": parse_pins(pins),
            "recorded_at": recorded_at
            or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sources_lock_sha256": digest,
        }
        record = read_record(lab_root)
        record["lanes"][topology] = entry
        fd, name = tempfile.mkstemp(dir=target.parent, prefix=".BRINGUP-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(record, stream, indent=2, sort_keys=True)
                stream.write("\n")
            if lock_sha256(lab_root) != digest:
                raise ValueError("source lock changed while recording bring-up")
            os.replace(name, target)
        finally:
            Path(name).unlink(missing_ok=True)
        return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", required=True, choices=TOPOLOGIES)
    parser.add_argument(
        "--flag",
        action="append",
        default=[],
        help="a flag the bring-up ran with (repeatable, in order)",
    )
    parser.add_argument(
        "--pin",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="a pin the rig ran on (repeatable; KEY is snake_case)",
    )
    parser.add_argument(
        "--lab-root", type=Path, default=Path(__file__).resolve().parent.parent
    )
    parser.add_argument("--expected-lock-sha256")
    args = parser.parse_args(argv)
    record = write_record(
        args.lab_root,
        args.topology,
        args.flag,
        args.pin,
        expected_lock_sha256=args.expected_lock_sha256,
    )
    print(json.dumps(record["lanes"][args.topology], sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
