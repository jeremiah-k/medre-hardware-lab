"""Offline tests for the ordering cases' evidence contracts.

Two contracts are pinned here, both as pure functions so a wrong
conclusion is a test failure rather than a wrong line in an evidence
file:

* a case that exits after traffic was accepted drains that traffic (or
  quarantines and reports it), so the accepted workload cannot pollute
  a later case's accounting;
* the o3 contention proof names the ACTUAL rejected write of THIS run
  and records the lock holder child's exit status, so a lock that ended
  early cannot satisfy the memory-only premise.

No Docker call is made: every helper here is a pure decision, and the
driver wiring is checked through the case records the offline rig
produces.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "tools" / "openhop_ordering_matrix.py"
)
spec = importlib.util.spec_from_file_location("openhop_ordering_matrix", MODULE_PATH)
assert spec and spec.loader
ordering = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ordering)


def marker(block: str, index: int, unique: str = "aa") -> str:
    return f"p4{block}-{index}-{unique}"


# ---------------------------------------------------------------------------
# The drain contract: which exits need a drain, and what the record has
# to contain.
# ---------------------------------------------------------------------------


def test_an_exit_after_accepted_traffic_requires_a_drain():
    requirement = ordering.exit_drain_requirement("timing_invalid", 5)
    assert requirement["drain_required"] is True
    assert requirement["accepted_count"] == 5
    assert requirement["reason"] is not None
    assert "timing_invalid" in requirement["reason"]


def test_an_exit_with_no_accepted_traffic_requires_no_drain():
    requirement = ordering.exit_drain_requirement("timing_invalid", 0)
    assert requirement["drain_required"] is False
    assert requirement["reason"] is None


def test_an_exit_with_an_unknown_count_is_treated_as_no_traffic():
    requirement = ordering.exit_drain_requirement("timing_invalid", None)
    assert requirement["drain_required"] is False


def test_an_unlisted_exit_path_still_demands_the_drain():
    requirement = ordering.exit_drain_requirement("some_new_exit", 3)
    assert requirement["drain_required"] is True
    assert "not known to drain" in requirement["reason"]


def test_a_drain_that_delivered_everything_closes_the_exit():
    accepted = [marker("o1a", i) for i in range(3)]
    evidence = ordering.build_drain_evidence("timing_invalid", accepted, accepted, [])
    assert ordering.drain_evidence_failure(evidence) is None
    assert evidence["quarantined"] is False
    assert evidence["remaining_after_drain"] == []


def test_a_leftover_is_quarantined_by_being_named():
    accepted = [marker("o1a", i) for i in range(3)]
    delivered = accepted[:2]
    evidence = ordering.build_drain_evidence(
        "timing_invalid", accepted, delivered, accepted[2:]
    )
    assert ordering.drain_evidence_failure(evidence) is None
    assert evidence["quarantined"] is True
    assert evidence["remaining_after_drain"] == accepted[2:]


def test_an_unquarantined_leftover_fails_the_exit():
    accepted = [marker("o1a", i) for i in range(3)]
    evidence = ordering.build_drain_evidence(
        "timing_invalid", accepted, accepted[:2], accepted[2:], quarantined=False
    )
    failure = ordering.drain_evidence_failure(evidence)
    assert failure is not None
    assert "not quarantined" in failure


def test_a_marker_that_was_neither_delivered_nor_reported_fails_the_exit():
    accepted = [marker("o1a", i) for i in range(3)]
    evidence = ordering.build_drain_evidence("timing_invalid", accepted, accepted[:1], [])
    failure = ordering.drain_evidence_failure(evidence)
    assert failure is not None
    assert "neither drained" in failure


def test_missing_drain_evidence_fails_the_exit():
    failure = ordering.drain_evidence_failure(None)
    assert failure is not None
    assert "no drain evidence" in failure


def test_incomplete_drain_evidence_fails_the_exit():
    evidence = ordering.build_drain_evidence("timing_invalid", [], [], [])
    del evidence["quarantined"]
    failure = ordering.drain_evidence_failure(evidence)
    assert failure is not None
    assert "missing quarantined" in failure


# ---------------------------------------------------------------------------
# The contention contract: the rejected write must be THIS run's, and
# the lock holder's exit status must be known.
# ---------------------------------------------------------------------------


def test_a_rejection_naming_this_runs_marker_is_attributed_to_this_run():
    own = marker("o3", 0, "aa")
    line = f"repeater - ERROR - Failed to push companion message: {own}: locked"
    attribution = ordering.rejection_attribution([line], {own}, {own})
    assert attribution["attributed"] is True
    assert attribution["attribution_basis"] == "marker_in_rejection_line"
    assert attribution["marker_attributed_markers"] == [own]


def test_a_rejection_of_another_runs_message_is_not_attributed():
    foreign = marker("o3", 0, "bb")
    own = marker("o3", 0, "aa")
    line = f"repeater - ERROR - Failed to push companion message: {foreign}: locked"
    attribution = ordering.rejection_attribution([line], {own}, {own})
    assert attribution["attributed"] is False
    assert attribution["foreign_markers"] == [foreign]


def test_no_rejection_at_all_is_not_attributed():
    own = marker("o3", 0, "aa")
    attribution = ordering.rejection_attribution([], {own}, {own})
    assert attribution["attributed"] is False
    assert attribution["rejections"] == 0


def test_an_in_flight_write_refused_inside_the_lock_window_is_attributed():
    # The store refuses EVERY write while it holds the lock, so a run
    # whose writes were in flight in that window had them refused there.
    own = marker("o3", 0, "aa")
    lines = [
        "repeater - ERROR - Failed to push companion message: database is locked",
        "repeater - ERROR - Failed to push companion message: database is locked",
    ]
    attribution = ordering.rejection_attribution(lines, {own}, {own})
    assert attribution["attributed"] is True
    assert attribution["attribution_basis"] == "run_scoped_window"
    assert attribution["in_flight_markers"] == [own]


def test_a_refusal_with_nothing_in_flight_is_not_attributed():
    own = marker("o3", 0, "aa")
    lines = [
        "repeater - ERROR - Failed to push companion message: database is locked"
    ]
    attribution = ordering.rejection_attribution(lines, {own}, set())
    assert attribution["attributed"] is False


def test_the_contention_premise_fails_without_an_attributable_rejection():
    own = marker("o3", 0, "aa")
    attribution = ordering.rejection_attribution([], {own}, {own})
    reason = ordering.contention_premise_failure(attribution, 8)
    assert reason is not None
    assert "never exercised" in reason


def test_the_contention_premise_fails_when_nothing_was_accepted():
    own = marker("o3", 0, "aa")
    attribution = ordering.rejection_attribution([], {own}, {own})
    reason = ordering.contention_premise_failure(attribution, 0)
    assert reason is not None
    assert "accepted no message" in reason


def test_the_contention_premise_holds_with_an_attributable_rejection():
    own = marker("o3", 0, "aa")
    lines = [
        "repeater - ERROR - Failed to push companion message: database is locked"
    ]
    attribution = ordering.rejection_attribution(lines, {own}, {own})
    assert ordering.contention_premise_failure(attribution, 8) is None


def test_a_lock_that_ended_early_fails_the_case():
    reason = ordering.lock_child_failure(False, 0)
    assert reason is not None
    assert "had already exited" in reason


def test_an_unobserved_lock_exit_status_fails_the_case():
    reason = ordering.lock_child_failure(True, None)
    assert reason is not None
    assert "exit status" in reason


def test_a_lock_that_exited_badly_fails_the_case():
    reason = ordering.lock_child_failure(True, 9)
    assert reason is not None
    assert "status 9" in reason


def test_a_lock_that_stayed_alive_and_exited_cleanly_is_accepted():
    assert ordering.lock_child_failure(True, 0) is None


# ---------------------------------------------------------------------------
# The rejected persist attempts inside the lock window: only a
# lock-related refusal counts, and only inside the window.
# ---------------------------------------------------------------------------


def test_only_lock_related_refusals_inside_the_window_are_counted():
    log = "\n".join(
        [
            "2026-11-28T09:00:05.000000000Z repeater - ERROR - Failed to push "
            "companion message: database is locked",
            "2026-11-28T09:00:06.000000000Z repeater - ERROR - Failed to push "
            "companion message: attempt to write a readonly database",
            "2026-11-28T08:59:00.000000000Z repeater - ERROR - Failed to push "
            "companion message: database is locked",
            "2026-11-28T09:00:07.000000000Z repeater - INFO - unrelated line",
        ]
    )
    start = 1795856400.0
    end = 1795856430.0
    lines = ordering.persist_rejection_lines(log, start, end)
    assert len(lines) == 1
    assert "database is locked" in lines[0]
    assert "readonly" not in lines[0]


# ---------------------------------------------------------------------------
# The driver wiring: the o3 case records the contention evidence and
# the lock child's exit status, and an early exit drains the traffic
# it accepted.  The rig is stubbed, so no Docker call is made.
# ---------------------------------------------------------------------------


class _FakeLock:
    def __init__(self, *, alive: bool = True, exit_status: int = 0) -> None:
        self.alive = alive
        self.exit_status = exit_status
        self.wait_timeout: int | None = None
        self.stdin = _Stdin()

    def poll(self) -> int | None:
        return None if self.alive else 0

    def wait(self, timeout: int | None = None) -> int:
        self.wait_timeout = timeout
        self.alive = False
        return self.exit_status

    def kill(self) -> None:
        self.alive = False


class _Stdin:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


# The epoch second the stubbed lock window is pinned to, so a fixture
# log line can be placed inside it.
LOCK_WINDOW_START = 1795856400.0


def _stub_o3_rig(monkeypatch, *, lock: _FakeLock, rejection_log: str):
    """Stub every rig touchpoint case_o3 uses."""
    markers = [marker("o3", i, f"{i:02x}") for i in range(2)]

    def fake_start_medre(self):
        return None

    def fake_preconditions(self, note):
        return {"note": note, "medre_stopped": False, "companion_a_client_free": True}

    def fake_peer_send(self, count, prefix, settle=3.0):
        return {
            "accepted_count": count,
            "nonces": [f"{prefix}-{index}-{index:02x}" for index in range(count)],
        }

    def fake_markers_from_store(self, needle, only=None):
        return [m for m in markers if only is None or m in only]

    def fake_repeater_queue(self, needle):
        return [], {"companion_message_rowid_watermark": 41}

    def fake_repeater_log(self):
        return ""

    def fake_hold_exclusive_lock(seconds, release_on_close=False):
        return lock

    monkeypatch.setattr(
        ordering.OrderingMatrix, "preconditions", fake_preconditions
    )
    monkeypatch.setattr(ordering.OrderingMatrix, "peer_send", fake_peer_send)
    monkeypatch.setattr(
        ordering.OrderingMatrix, "markers_from_store", fake_markers_from_store
    )
    monkeypatch.setattr(ordering.OrderingMatrix, "repeater_queue", fake_repeater_queue)
    monkeypatch.setattr(ordering.OrderingMatrix, "repeater_log", fake_repeater_log)
    monkeypatch.setattr(ordering.OrderingMatrix, "start_medre", fake_start_medre)
    monkeypatch.setattr(
        ordering.backlog, "container_running", lambda name: True
    )
    monkeypatch.setattr(
        ordering.backlog, "hold_exclusive_lock", fake_hold_exclusive_lock
    )
    monkeypatch.setattr(
        ordering.backlog,
        "container_logs",
        lambda name, timestamps=False: rejection_log,
    )
    # Pin the clock so the stubbed lock window and the fixture log
    # lines share one timeline: the lock starts at the window start and
    # is released at the window end.
    stamps = iter([LOCK_WINDOW_START, LOCK_WINDOW_START + 30.0])

    def fake_time() -> float:
        return next(stamps, LOCK_WINDOW_START + 30.0)

    monkeypatch.setattr(ordering.time, "time", fake_time)
    monkeypatch.setattr(ordering.time, "sleep", lambda seconds: None)
    return markers


def test_case_o3_records_the_attributed_rejection_and_the_lock_exit_status(
    tmp_path, monkeypatch
):
    own = marker("o3", 0, "00")
    log = (
        "2026-11-28T09:00:05.000000000Z repeater - ERROR - Failed to push "
        f"companion message: {own}: database is locked"
    )
    lock = _FakeLock()
    _stub_o3_rig(monkeypatch, lock=lock, rejection_log=log)
    matrix = ordering.OrderingMatrix(tmp_path / "ev-o3", "openhop-bridge")
    matrix.case_o3()
    record = json.loads(
        (tmp_path / "ev-o3" / "o3-store-locked-memory-served.json").read_text()
    )
    assert record["contention_evidence"]["attributed"] is True
    assert record["contention_evidence"]["marker_attributed_markers"] == [own]
    assert record["lock_child"]["alive_when_workload_accepted"] is True
    assert record["lock_child"]["exit_status_after_release"] == 0


def test_case_o3_fails_when_the_lock_child_ended_before_the_workload(
    tmp_path, monkeypatch
):
    lock = _FakeLock(alive=False)
    _stub_o3_rig(monkeypatch, lock=lock, rejection_log="")
    matrix = ordering.OrderingMatrix(tmp_path / "ev-o3-early", "openhop-bridge")
    matrix.case_o3()
    record = json.loads(
        (tmp_path / "ev-o3-early" / "o3-store-locked-memory-served.json").read_text()
    )
    assert record["pass"] is False
    assert record["lock_child"]["alive_when_workload_accepted"] is False
    assert any(
        "had already exited" in failure for failure in record["failures"]
    )


def test_case_o3_fails_when_the_rejection_cannot_be_attributed(
    tmp_path, monkeypatch
):
    foreign = marker("o3", 9, "ff")
    log = (
        "2026-11-28T09:00:05.000000000Z repeater - ERROR - Failed to push "
        f"companion message: {foreign}: database is locked"
    )
    lock = _FakeLock()
    _stub_o3_rig(monkeypatch, lock=lock, rejection_log=log)
    matrix = ordering.OrderingMatrix(tmp_path / "ev-o3-foreign", "openhop-bridge")
    matrix.case_o3()
    record = json.loads(
        (tmp_path / "ev-o3-foreign" / "o3-store-locked-memory-served.json").read_text()
    )
    assert record["pass"] is False
    assert record["contention_evidence"]["attributed"] is False
    assert any(
        "never exercised" in failure for failure in record["failures"]
    )
