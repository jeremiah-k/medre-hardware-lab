#!/usr/bin/env python3
"""Bind the compose scenario suite's evidence to its source selection.

WHY THIS EXISTS
---------------
The openHop qualification drivers stamp every evidence directory with a
source-selection record (lab/openhop_selection.py): content digests over
the pinned checkouts and the lab's own tree, so a recorded pass carries
forward exactly when the content it was measured against is still the
content on offer. The compose scenario suite (lab/run-scenarios.sh) had
no such binding: its verdicts landed in logs tied to nothing.

A suite run now writes the SAME stamp machinery into a per-run evidence
directory (default ``evidence/scenarios/<ts>``, or ``--evidence-dir``):

* ``source-selection.json`` -- the stamp, written BEFORE any scenario
  runs; the run refuses to start when the stamp cannot be established
  (dirty lab tree, or an evidence directory whose content moved);
* ``scenario-sources.stamp`` -- the digests of the scenario scripts the
  run is bound to. A scenario that changes while the run is in flight
  invalidates the stamp: the run cannot be completed, so the recorded
  pass never describes content that was not the content on offer;
* ``<scenario>.json`` -- one case file per EXECUTED scenario (PASS or
  FAIL). Skipped scenarios are not qualification evidence
  (lab/README.md) and write no case file. A case file is written ONCE:
  a second record for the same case is refused, so a re-run cannot
  replace a FAIL with a PASS;
* ``summary.json`` -- the aggregate, built with the shared aggregator
  (lab/tools/openhop_case_summary.py) and embedding the stamp.

Carrying a recorded pass forward is the shared verifier, unchanged:

  python3 lab/tools/openhop_case_summary.py --verify-selection <dir> \
      --profile scenarios

It regenerates the summary from the case files, appends an entry to
``selection-carry-forward.json``, and refuses on any content change. No
digest logic lives here: this module only drives the shared machinery
for the scenario profile. (It deliberately sits OUTSIDE lab/tools/: the
lab-tools image bakes that directory, and a fence helper is not an
image ingredient.)
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "tools"))
import openhop_case_summary as case_summary  # noqa: E402

# The stamp profile this suite records; the verifier takes it via
# --profile and the openHop case-name tables stay keyed on theirs.
PROFILE = "scenarios"
LABEL = "compose-scenarios"

# The digests of the bound scenario scripts. The name is deliberately not
# a ".json" file: the aggregator reads every ".json" in the evidence
# directory as a case file.
SCENARIO_STAMP_NAME = "scenario-sources.stamp"
# The claim that makes an evidence directory belong to ONE run.
RUN_CLAIM_NAME = "scenario-run-claim"
# The lock that serializes the carry-forward history updates.
CARRY_FORWARD_LOCK_NAME = ".selection-carry-forward.lock"

# The evidence files the directory reserves for itself. A case may not
# take one of their names: the case file and the evidence file would be
# the same file.
RESERVED_CASE_NAMES = frozenset(
    Path(name).stem
    for name in (
        case_summary.SCOPE_NAME,
        case_summary.SUMMARY_NAME,
        case_summary.CARRY_FORWARD_NAME,
        case_summary.SCENARIO_COMPLETE_NAME,
    )
)


def scenario_digests(lab_root: Path) -> dict[str, str]:
    """The digest of every scenario script the runner can execute."""
    directory = Path(lab_root) / "scenarios"
    digests: dict[str, str] = {}
    if not directory.is_dir():
        return digests
    for path in sorted(directory.glob("scenario-*.sh")):
        digests[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def claim_run(evidence_dir: Path) -> Path:
    """Take exclusive possession of a fresh evidence directory.

    Two runners that start at the same time must not share a directory:
    the claim is created exclusively, so exactly one of them proceeds.
    """
    claim = Path(evidence_dir) / RUN_CLAIM_NAME
    try:
        handle = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise ValueError(
            f"another scenario run already claimed {evidence_dir}; "
            "use a fresh evidence directory"
        ) from exc
    os.close(handle)
    return claim


def write_scenario_stamp(evidence_dir: Path, lab_root: Path) -> Path:
    """Record the digests of the scenarios this run is bound to."""
    path = Path(evidence_dir) / SCENARIO_STAMP_NAME
    payload = {
        "scenarios": scenario_digests(lab_root),
        "runner": hashlib.sha256(
            (Path(lab_root) / "lab" / "run-scenarios.sh").read_bytes()
        ).hexdigest(),
    }
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    path.chmod(0o600)
    return path


def verify_scenario_stamp(evidence_dir: Path, lab_root: Path) -> None:
    """Refuse a run whose bound scenarios changed while it was running."""
    path = Path(evidence_dir) / SCENARIO_STAMP_NAME
    if not path.is_file():
        raise ValueError(
            f"{path} is missing; the run is not bound to the scenarios it executed"
        )
    recorded = json.loads(path.read_text(encoding="utf-8"))
    current = scenario_digests(lab_root)
    if recorded.get("scenarios") != current:
        changed = sorted(
            name
            for name in set(recorded.get("scenarios", {})) | set(current)
            if recorded.get("scenarios", {}).get(name) != current.get(name)
        )
        raise ValueError(
            "the bound scenarios changed during the run: " + ", ".join(changed)
        )
    runner = Path(lab_root) / "lab" / "run-scenarios.sh"
    digest = hashlib.sha256(runner.read_bytes()).hexdigest()
    if recorded.get("runner") != digest:
        raise ValueError("the scenario runner changed during the run")


def bind(evidence_dir: Path, lab_root: Path) -> Path:
    """Stamp a fresh evidence directory with the current selection."""
    evidence_dir = Path(evidence_dir)
    evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(evidence_dir.iterdir()):
        raise ValueError("scenario evidence requires a fresh directory")
    claim = claim_run(evidence_dir)
    try:
        case_summary.bind_source_selection(
            evidence_dir, lab_root, PROFILE, allow_reuse=False
        )
        write_scenario_stamp(evidence_dir, lab_root)
    except BaseException:
        # A run that never started claims nothing: the directory stays
        # free for a later attempt.
        claim.unlink(missing_ok=True)
        raise
    return evidence_dir / case_summary.SCOPE_NAME


def record_case(evidence_dir: Path, name: str, verdict: str, log: str) -> Path | None:
    """Write one case file for an executed scenario.

    A PASS or FAIL scenario becomes a case file named after the case
    (the aggregator requires the identity); SKIP and DEFERRED verdicts
    write nothing -- they did not measure anything.

    A case file is written once. A second record for the same case is
    refused: a re-run in the same evidence directory must never replace
    a recorded FAIL with a PASS.
    """
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise ValueError("invalid scenario name")
    if name in RESERVED_CASE_NAMES:
        raise ValueError(f"the scenario name {name!r} is reserved for an evidence file")
    if verdict in ("SKIP", "DEFERRED"):
        return None
    if verdict not in ("PASS", "FAIL"):
        raise ValueError(
            f"scenario verdict {verdict!r} is not PASS, FAIL, SKIP or DEFERRED"
        )
    path = Path(evidence_dir) / f"{name}.json"
    payload = {
        "case": name,
        "pass": verdict == "PASS",
        "log": log,
    }
    if verdict == "FAIL":
        payload["reason"] = "scenario failed; see the log for its assertions"
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
    except FileExistsError as exc:
        raise ValueError(
            f"the case {name!r} is already recorded in {evidence_dir}; "
            "a case file is written once"
        ) from exc
    return path


def complete(
    evidence_dir: Path, passed: list[str], lab_root: Path | None = None
) -> Path:
    """Seal the executed pass set only after the runner finishes successfully."""
    if lab_root is not None:
        verify_scenario_stamp(evidence_dir, lab_root)
        stamp = json.loads(
            (evidence_dir / case_summary.SCOPE_NAME).read_text(encoding="utf-8")
        )
        lock_digest = hashlib.sha256(
            (lab_root / "sources.lock.json").read_bytes()
        ).hexdigest()
        if stamp.get("lock_sha256") != lock_digest:
            raise ValueError("the source lock changed during the scenario run")
        case_summary.bind_source_selection(evidence_dir, lab_root, PROFILE)
    cases = case_summary.collect_cases(evidence_dir)
    passed = sorted(set(passed))
    if not passed or sorted(passed) != sorted(case["case"] for case in cases):
        raise ValueError("completed pass set differs from recorded cases")
    if any(case["status"] != "PASS" for case in cases):
        raise ValueError("cannot complete a failed scenario run")
    path = evidence_dir / case_summary.SCENARIO_COMPLETE_NAME
    with path.open("x", encoding="utf-8") as stream:
        json.dump({"passed": sorted(passed)}, stream)
        stream.write("\n")
    return path


def write_summary(evidence_dir: Path) -> Path:
    """Build the run's summary from its case files and write it."""
    built = case_summary.build_summary(evidence_dir, label=LABEL, profile=PROFILE)
    return case_summary.write_summary(evidence_dir, built)


def publish_carry_forward(evidence_dir: Path, entry: dict) -> Path:
    """Append one entry to the carry-forward history, serialized and safely.

    The history is shared state: two verifiers that append at the same
    time would lose one of the entries. The update is therefore taken
    under an exclusive lock, and it is published atomically: a failure
    leaves the existing history exactly as it was.
    """
    evidence_dir = Path(evidence_dir)
    lock_path = evidence_dir / CARRY_FORWARD_LOCK_NAME
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        history: list[dict] = []
        carry = evidence_dir / case_summary.CARRY_FORWARD_NAME
        if carry.exists():
            try:
                recorded = json.loads(carry.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise ValueError(
                    f"{carry} is not readable JSON; the history is left untouched"
                ) from exc
            if not isinstance(recorded, list):
                raise ValueError(
                    f"{carry} does not hold a history list; it is left untouched"
                )
            history = list(recorded)
        history.append(entry)
        payload = json.dumps(history, indent=2, sort_keys=True) + "\n"
        descriptor, name = tempfile.mkstemp(
            dir=evidence_dir, prefix=".selection-carry-forward-"
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, carry)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise
    return carry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    lab_root = Path(__file__).resolve().parent.parent
    parser.add_argument("--lab-root", type=Path, default=lab_root)
    parser.add_argument(
        "--bind",
        type=Path,
        metavar="EVIDENCE_DIR",
        help="stamp this fresh directory before any scenario runs",
    )
    parser.add_argument(
        "--record-case",
        nargs=4,
        type=str,
        metavar=("EVIDENCE_DIR", "NAME", "VERDICT", "LOG"),
        help="record one scenario verdict as a case file",
    )
    parser.add_argument(
        "--write-summary",
        type=Path,
        metavar="EVIDENCE_DIR",
        help="build and write the run's summary from its case files",
    )
    parser.add_argument(
        "--verify-scenarios",
        type=Path,
        metavar="EVIDENCE_DIR",
        help="refuse a run whose bound scenarios changed while it was running",
    )
    parser.add_argument("--complete", nargs="+", metavar="VALUE")
    parser.add_argument(
        "--append-carry-forward",
        nargs=2,
        metavar=("EVIDENCE_DIR", "ENTRY_JSON"),
        help="append one entry to the carry-forward history, serialized",
    )
    args = parser.parse_args(argv)
    if args.bind is not None:
        print(bind(args.bind, args.lab_root))
        return 0
    if args.record_case is not None:
        evidence_dir, name, verdict, log = args.record_case
        path = record_case(Path(evidence_dir), name, verdict, log)
        print(path if path is not None else f"{verdict} {name}: no case file")
        return 0
    if args.complete is not None:
        print(complete(Path(args.complete[0]), args.complete[1:], args.lab_root))
        return 0
    if args.write_summary is not None:
        print(write_summary(args.write_summary))
        return 0
    if args.verify_scenarios is not None:
        verify_scenario_stamp(args.verify_scenarios, args.lab_root)
        print(f"{args.verify_scenarios}: the bound scenarios are unchanged")
        return 0
    if args.append_carry_forward is not None:
        evidence_dir, raw = args.append_carry_forward
        entry = json.loads(raw)
        if not isinstance(entry, dict):
            raise ValueError("the carry-forward entry must be a JSON object")
        print(publish_carry_forward(Path(evidence_dir), entry))
        return 0
    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
