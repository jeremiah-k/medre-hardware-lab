"""Contracts for the scenario evidence lifecycle.

A recorded case is written once, a case may not take the name of an
evidence file, a run is bound to the scenarios it executed, two runs
never share one evidence directory, and the carry-forward history is
updated without losing an entry.

These tests are offline: no runner, no Docker, no network.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_scenario_evidence():
    """The scenario evidence module, loaded from its file."""
    path = ROOT / "lab" / "scenario_evidence.py"
    spec = importlib.util.spec_from_file_location("lab_scenario_evidence", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def evidence(tmp_path):
    """The evidence module and a fresh evidence directory."""
    module = load_scenario_evidence()
    directory = tmp_path / "evidence"
    directory.mkdir()
    return module, directory


def test_a_recorded_case_is_never_replaced(evidence):
    """A re-run must not turn a recorded FAIL into a PASS."""
    module, directory = evidence
    module.record_case(directory, "demo", "FAIL", "demo.log")
    with pytest.raises(ValueError, match="already recorded"):
        module.record_case(directory, "demo", "PASS", "demo.log")
    payload = json.loads((directory / "demo.json").read_text(encoding="utf-8"))
    assert payload["pass"] is False


@pytest.mark.parametrize(
    "name",
    ("source-selection", "summary", "selection-carry-forward", "scenario-run-complete"),
)
def test_a_case_may_not_take_an_evidence_file_name(evidence, name):
    """The case file and the evidence file would be the same file."""
    module, directory = evidence
    with pytest.raises(ValueError, match="reserved"):
        module.record_case(directory, name, "PASS", "demo.log")


def test_an_evidence_directory_is_claimed_exclusively(evidence):
    """Two runs never share one fresh evidence directory."""
    module, directory = evidence
    module.claim_run(directory)
    with pytest.raises(ValueError, match="already claimed"):
        module.claim_run(directory)


def test_a_changed_scenario_invalidates_the_stamp(tmp_path):
    """A scenario that changes while the run is in flight is detected."""
    module = load_scenario_evidence()
    lab = tmp_path / "lab"
    (lab / "scenarios").mkdir(parents=True)
    (lab / "lab").mkdir()
    (lab / "lab" / "run-scenarios.sh").write_text(
        "#!/usr/bin/env bash\n", encoding="utf-8"
    )
    scenario = lab / "scenarios" / "scenario-demo.sh"
    scenario.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    directory = tmp_path / "evidence"
    directory.mkdir()
    module.write_scenario_stamp(directory, lab)
    module.verify_scenario_stamp(directory, lab)
    scenario.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="changed during the run"):
        module.verify_scenario_stamp(directory, lab)


def test_completion_refuses_a_changed_source_lock(evidence, tmp_path, monkeypatch):
    module, directory = evidence
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "sources.lock.json").write_text("changed lock")
    (directory / module.case_summary.SCOPE_NAME).write_text(
        json.dumps({"lock_sha256": "old-lock"})
    )
    monkeypatch.setattr(module, "verify_scenario_stamp", lambda *_: None)
    module.record_case(directory, "demo", "PASS", "demo.log")
    with pytest.raises(ValueError, match="source lock changed"):
        module.complete(directory, ["demo"], lab)
    assert not (directory / module.case_summary.SCENARIO_COMPLETE_NAME).exists()


def test_the_carry_forward_history_is_appended(evidence):
    """One entry is added to the recorded history."""
    module, directory = evidence
    module.publish_carry_forward(directory, {"verified_at": "now"})
    module.publish_carry_forward(directory, {"verified_at": "later"})
    history = json.loads(
        (directory / "selection-carry-forward.json").read_text(encoding="utf-8")
    )
    assert [entry["verified_at"] for entry in history] == ["now", "later"]


def test_a_failed_publication_keeps_the_existing_history(evidence, monkeypatch):
    """A publication that fails leaves the recorded history untouched."""
    module, directory = evidence
    module.publish_carry_forward(directory, {"verified_at": "now"})

    def failing_replace(*args, **kwargs):
        raise OSError("the publication failed")

    monkeypatch.setattr(module.os, "replace", failing_replace)
    with pytest.raises(OSError):
        module.publish_carry_forward(directory, {"verified_at": "later"})
    history = json.loads(
        (directory / "selection-carry-forward.json").read_text(encoding="utf-8")
    )
    assert [entry["verified_at"] for entry in history] == ["now"]
