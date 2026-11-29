"""Pin that the bridge proof's verdict is the CHECKER's verdict.

The Phase 3B proof has two verdicts: the probe's own exit status and
the shell proof's assertion pass/fail.  They must not be two
implementations of the same rules, so both come from
``openhop_bridge_check``: the probe calls ``check_measurements`` to
decide its own exit status, and the shell proof calls ``check_proof``.

These tests drive the shell proof's OWN checking block - the python
program the script runs on the probe's JSON - with a fake probe result,
so the block that writes the verdict and the failures file is the one
under test.  A duplicate delivery must be gated by it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROOF_SCRIPT = ROOT / "lab" / "openhop-bridge" / "bridge_proof.sh"

NONCE_1 = "openhop-bridge-mc2mesh-1111"
NONCE_2 = "openhop-bridge-mesh2mc-2222"
PREFIX = "MEDRE-RADIO-a: "


def proof_block() -> str:
    """The python program the shell proof runs on the probe's JSON."""
    source = PROOF_SCRIPT.read_text(encoding="utf-8")
    marker = 'python3 - "${PROOF_JSON}" "${EVIDENCE_DIR}" "${PROBE_RC}" <<\'PY\'\n'
    start = source.index(marker) + len(marker)
    end = source.index("\nPY\n", start)
    return source[start:end]


def fake_proof(**overrides) -> dict:
    """A passing probe result; a test breaks exactly one thing at a time."""
    proof = {
        "case": "openhop-bridge-phase3b",
        "pass": True,
        "reason": "both bridge directions delivered the exact nonce once each",
        "direction_mc_to_mesh": {
            "nonce": NONCE_1,
            "observer_arrivals": [
                {"text": NONCE_1, "received_at": "t1", "channel_index": 0}
            ],
            "arrival_count": 1,
            "distinct_arrival_count": 1,
            "duplicate_client_events": 0,
            "echo_at_b": [],
        },
        "direction_mesh_to_mc": {
            "nonce": NONCE_2,
            "expected_text": PREFIX + NONCE_2,
            "mc_peer_arrivals": [
                {"text": PREFIX + NONCE_2, "received_at": "t2", "channel_idx": 0}
            ],
            "arrival_count": 1,
            "distinct_arrival_count": 1,
            "duplicate_client_events": 0,
        },
    }
    proof.update(overrides)
    return proof


def run_block(tmp_path: Path, proof: dict, probe_rc: int = 0) -> dict:
    """Run the shell proof's checking block over a fake probe result."""
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    proof_path = evidence_dir / "bridge-proof.json"
    proof_path.write_text(json.dumps(proof), encoding="utf-8")
    block = tmp_path / "proof_block.py"
    block.write_text(proof_block(), encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(block), str(proof_path), str(evidence_dir), str(probe_rc)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    failures_path = evidence_dir / "failures.txt"
    failures = (
        failures_path.read_text(encoding="utf-8").splitlines()
        if failures_path.exists()
        else []
    )
    verdict_path = evidence_dir / "verdict.json"
    verdict = (
        json.loads(verdict_path.read_text(encoding="utf-8"))
        if verdict_path.exists()
        else {}
    )
    return {
        "returncode": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "failures": failures,
        "verdict": verdict,
        "evidence_dir": evidence_dir,
    }


def test_a_clean_probe_result_produces_no_failures(tmp_path):
    result = run_block(tmp_path, fake_proof())
    assert result["failures"] == [], result["failures"]
    assert result["verdict"]["failures"] == []
    assert result["returncode"] == 0


def test_a_duplicate_delivery_is_gated_by_the_checker(tmp_path):
    """The duplicate must fail the proof, not merely be reported."""
    proof = fake_proof()
    d1 = proof["direction_mc_to_mesh"]
    d1["observer_arrivals"].append({"text": NONCE_1, "received_at": "t1b"})
    d1["arrival_count"] = 2
    d1["duplicate_client_events"] = 1

    result = run_block(tmp_path, proof)
    assert result["failures"], "a duplicate delivery must fail the proof"
    assert any("duplicate client event" in failure for failure in result["failures"])
    assert any("2 arrivals" in failure for failure in result["failures"])
    assert result["verdict"]["pass"] is False
    assert result["verdict"]["complete"] is False


def test_a_failed_probe_is_gated_too(tmp_path):
    proof = fake_proof(**{"pass": False, "reason": "the nonce was never delivered"})
    result = run_block(tmp_path, proof)
    assert any("did not pass" in failure for failure in result["failures"])


def test_the_probe_uses_the_same_checker_for_its_own_verdict():
    """One implementation of the rules, not two.

    The probe decides its own exit status with the checker, so a run
    the checker rejects cannot report success to the proof.
    """
    source = (ROOT / "lab" / "tools" / "openhop_bridge_probe.py").read_text(
        encoding="utf-8"
    )
    assert "from openhop_bridge_check import check_measurements" in source
    assert "failures = check_measurements(evidence)" in source
    assert 'evidence["pass"] = not failures' in source


def test_the_checker_is_mounted_beside_the_probe():
    """The probe imports the checker, so the container must carry it."""
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "./lab/tools/openhop_bridge_check.py" in compose
    assert "/opt/openhop-bridge/openhop_bridge_check.py" in compose


def test_the_proof_script_calls_the_shared_checker():
    proof = PROOF_SCRIPT.read_text(encoding="utf-8")
    assert "from openhop_bridge_check import check_proof" in proof
    assert "failures = check_proof(proof)" in proof
