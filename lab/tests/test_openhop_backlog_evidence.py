"""Offline tests for the backlog matrix's evidence contracts.

WHAT THESE TESTS PIN
--------------------
The backlog-with-live case's verdict is a claim about what companion A
admitted, and the case's cleanup must leave the rig as it found it.
These tests pin the pure helpers those two claims rest on:

* the A-SIDE arrival evidence (A1): the live batch's admission is read
  from companion A's own queue rows, sampled while the drain runs, and a
  live marker without that evidence makes the case fail rather than
  shrinking the counts it judged;
* the drain observation (A2): a duplicate count read from an unfinished
  drain is not judged at all;
* the removal attribution (A3): a container is only removed when it is
  the expected one, and the outcome distinguishes "nothing to remove"
  from "removal failed";
* the cleanup contract (A4): every cleanup duty runs even when an
  earlier one failed, the config restoration is atomic, and the config
  patch uses the same atomic replace.

No Docker call is made: every helper here is pure, or works on a
temporary directory.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "tools" / "openhop_backlog_matrix.py"
)
spec = importlib.util.spec_from_file_location("openhop_backlog_matrix", MODULE_PATH)
assert spec and spec.loader
matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(matrix)


# ---------------------------------------------------------------------------
# A1 - the A-side arrival evidence.
# ---------------------------------------------------------------------------


def test_the_repeater_stamp_is_a_real_epoch():
    """The repeater's own store keeps created_at as REAL epoch seconds."""
    assert matrix.store_created_at_seconds(1764491594.894445) == pytest.approx(
        1764491594.894445
    )


def test_the_medre_stamp_is_iso_text():
    """MEDRE's store keeps created_at as timezone-aware ISO text."""
    assert matrix.store_created_at_seconds("2026-11-27T01:53:14.894445+00:00") == (
        pytest.approx(1795744394.894445)
    )


def test_a_stamp_that_cannot_be_parsed_is_no_evidence():
    """An unparsable stamp is not evidence, so it yields None."""
    assert matrix.store_created_at_seconds(None) is None
    assert matrix.store_created_at_seconds("") is None
    assert matrix.store_created_at_seconds("not a timestamp") is None
    assert matrix.store_created_at_seconds({"created_at": 1}) is None


def test_a_queue_row_yields_the_marker_and_its_arrival_stamp():
    """A companion A queue row names the marker and when A admitted it."""
    rows = [
        {
            "id": 7,
            "text": "MEDRE-RADIO-b: p4c2l-3-deadbeef",
            "created_at": 1764491594.894445,
        }
    ]
    arrivals = matrix.live_arrival_stamps(rows, {"p4c2l-3-deadbeef"})
    assert arrivals == {"p4c2l-3-deadbeef": pytest.approx(1764491594.894445)}


def test_a_row_of_another_run_is_not_this_runs_evidence():
    """A stale row from an earlier run must not count as this run's evidence."""
    rows = [
        {"id": 1, "text": "p4c2l-3-oldoldold", "created_at": 100.0},
    ]
    arrivals = matrix.live_arrival_stamps(rows, {"p4c2l-3-deadbeef"})
    assert arrivals == {}


def test_a_row_without_a_parsable_stamp_is_not_evidence():
    """A row whose stamp cannot be read proves nothing."""
    rows = [{"id": 1, "text": "p4c2l-3-deadbeef", "created_at": None}]
    assert matrix.live_arrival_stamps(rows, {"p4c2l-3-deadbeef"}) == {}


def test_the_first_observation_of_a_marker_is_kept():
    """A later sample must not move the arrival stamp of the packet."""
    first = [{"id": 1, "text": "p4c2l-3-deadbeef", "created_at": 100.0}]
    later = [{"id": 1, "text": "p4c2l-3-deadbeef", "created_at": 100.0}]
    observed = matrix.merge_live_arrivals({}, first)
    observed = matrix.merge_live_arrivals(observed, later)
    assert observed == {"p4c2l-3-deadbeef": 100.0}


def test_a_marker_seen_twice_keeps_the_earlier_stamp():
    """A duplicate row must not rewrite the first arrival."""
    early = [{"id": 1, "text": "p4c2l-3-deadbeef", "created_at": 100.0}]
    late = [{"id": 2, "text": "p4c2l-3-deadbeef", "created_at": 250.0}]
    observed = matrix.merge_live_arrivals({}, early)
    observed = matrix.merge_live_arrivals(observed, late)
    assert observed["p4c2l-3-deadbeef"] == 100.0


def test_a_marker_with_no_arrival_evidence_is_named():
    """The missing markers are named, so the failure is specific."""
    missing = matrix.missing_live_arrivals(
        {"p4c2l-0-aa", "p4c2l-1-bb"}, {"p4c2l-0-aa": 10.0}
    )
    assert missing == ["p4c2l-1-bb"]


def test_a_complete_arrival_set_has_no_missing_marker():
    markers = {"p4c2l-0-aa", "p4c2l-1-bb"}
    arrivals = {"p4c2l-0-aa": 10.0, "p4c2l-1-bb": 11.0}
    assert matrix.missing_live_arrivals(markers, arrivals) == []


def test_a_live_marker_without_arrival_evidence_fails_the_case():
    """The overlap cannot be proven, so the case fails."""
    failures = matrix.live_evidence_failures(
        {"p4c2l-0-aa", "p4c2l-1-bb"}, {"p4c2l-0-aa": 10.0}
    )
    assert len(failures) == 1
    assert "no A-side arrival evidence" in failures[0]
    assert "p4c2l-1-bb" in failures[0]


def test_a_complete_arrival_evidence_does_not_fail_the_case():
    markers = {"p4c2l-0-aa", "p4c2l-1-bb"}
    arrivals = {"p4c2l-0-aa": 10.0, "p4c2l-1-bb": 11.0}
    assert matrix.live_evidence_failures(markers, arrivals) == []


def test_a_peer_that_accepted_fewer_sends_than_requested_fails():
    """The requested workload is the contract, not the accepted count."""
    failures = matrix.live_workload_failures(
        requested=20, accepted=17, reported_markers=17
    )
    assert len(failures) == 2
    assert "accepted 17 of the requested 20 live sends" in failures[0]
    assert "reported 17 of the requested 20 live markers" in failures[1]


def test_a_peer_that_carried_the_whole_workload_does_not_fail():
    assert (
        matrix.live_workload_failures(requested=20, accepted=20, reported_markers=20)
        == []
    )


def test_the_overlap_is_computed_from_the_a_side_arrival_stamps():
    """The A-side arrival - not the peer's send acknowledgement - is the proof."""
    report = matrix.backlog_live_overlap_report([100.0, 200.0], [150.0])
    assert report["overlap_in_time"] is True
    assert report["overlap_seconds"] == pytest.approx(50.0)


def test_an_overlap_measured_only_by_the_peer_acknowledgement_is_rejected():
    """A send acknowledged AFTER the drain ended is not an overlap.

    The peer's finished_at proves that companion B took the packet; it
    says nothing about when companion A admitted it.  A live packet whose
    A-side arrival comes after the last backlog delivery therefore does
    NOT overlap, even though the peer acknowledged it early.
    """
    report = matrix.backlog_live_overlap_report([100.0, 200.0], [260.0])
    assert report["overlap_in_time"] is False
    assert report["overlap_seconds"] == pytest.approx(-60.0)


# ---------------------------------------------------------------------------
# A2 - the duplicate judgement needs a finished drain.
# ---------------------------------------------------------------------------


def test_a_finished_drain_judges_the_duplicate_count():
    judgement = matrix.drain_judgement(
        drained=True,
        delivered_distinct=6,
        expected_distinct=6,
        bound_s=300.0,
        duplicate_arrivals=0,
    )
    assert judgement["drain_finished"] is True
    assert judgement["duplicate_judgement"] == "PASS"
    assert judgement["reason"] is None


def test_a_finished_drain_with_duplicates_fails_the_judgement():
    judgement = matrix.drain_judgement(
        drained=True,
        delivered_distinct=6,
        expected_distinct=6,
        bound_s=300.0,
        duplicate_arrivals=2,
    )
    assert judgement["duplicate_judgement"] == "FAIL"


def test_an_unfinished_drain_does_not_judge_duplicates():
    """A duplicate count read from an unfinished drain proves nothing."""
    judgement = matrix.drain_judgement(
        drained=False,
        delivered_distinct=4,
        expected_distinct=6,
        bound_s=300.0,
        duplicate_arrivals=0,
    )
    assert judgement["drain_finished"] is False
    assert judgement["duplicate_judgement"] == "NOT RUN"
    assert "did not finish within its 300 s bound" in judgement["reason"]
    assert "4 of 6" in judgement["reason"]


# ---------------------------------------------------------------------------
# A3 - the removal is attributed and its outcome classified.
# ---------------------------------------------------------------------------


def container(name: str, ident: str = "abc123") -> dict:
    return {"Id": ident, "Name": f"/{name}"}


def test_an_absent_container_is_nothing_to_remove():
    """An absent container is not an error: there is nothing to remove."""
    decision = matrix.removal_decision(expected_name="medre-lab-x", inspected=None)
    assert decision["outcome"] == matrix.REMOVAL_ABSENT
    assert decision["allowed"] is True


def test_a_container_of_another_name_is_refused():
    """The name must match the container the driver means to remove."""
    decision = matrix.removal_decision(
        expected_name="medre-lab-x", inspected=container("medre-lab-y")
    )
    assert decision["outcome"] == matrix.REMOVAL_REFUSED
    assert decision["allowed"] is False
    assert "medre-lab-y" in decision["reason"]


def test_a_container_that_took_the_name_afterwards_is_refused():
    """A container that is not the one this run started is not ours."""
    decision = matrix.removal_decision(
        expected_name="medre-lab-x",
        inspected=container("medre-lab-x", ident="someone-else"),
        expected_id="ours",
    )
    assert decision["outcome"] == matrix.REMOVAL_REFUSED
    assert "not the one this run created" in decision["reason"]


def test_the_container_this_run_started_is_removed():
    decision = matrix.removal_decision(
        expected_name="medre-lab-x",
        inspected=container("medre-lab-x", ident="ours"),
        expected_id="ours",
    )
    assert decision["outcome"] == matrix.REMOVAL_REMOVED
    assert decision["allowed"] is True


def test_a_fault_client_this_run_did_not_create_is_refused():
    """The fault client must carry the marker that this run created it."""
    decision = matrix.removal_decision(
        expected_name="medre-lab-medre-openhop-fault",
        inspected=container("medre-lab-medre-openhop-fault", ident="stale"),
        expected_id=None,
        require_run_marker=True,
    )
    assert decision["outcome"] == matrix.REMOVAL_REFUSED
    assert "did not create it" in decision["reason"]


def test_a_successful_removal_is_classified_as_removed():
    assert matrix.removal_result(existed=True, remove_rc=0) == matrix.REMOVAL_REMOVED


def test_a_failed_removal_is_classified_as_failed():
    """A removal that failed must be reported, never ignored."""
    assert (
        matrix.removal_result(existed=True, remove_rc=1, remove_stderr="boom")
        == matrix.REMOVAL_FAILED
    )


def test_a_container_that_vanished_midway_is_absent_not_failed():
    """The container was already gone: there was nothing to remove."""
    assert (
        matrix.removal_result(
            existed=True, remove_rc=1, remove_stderr="Error: No such container"
        )
        == matrix.REMOVAL_ABSENT
    )


# ---------------------------------------------------------------------------
# A4 - the cleanup is independent and the config restoration is atomic.
# ---------------------------------------------------------------------------


def test_every_cleanup_duty_runs_even_when_one_fails():
    """A broken duty must not skip the duties that follow it."""
    ran: list[str] = []

    def broken() -> None:
        ran.append("broken")
        raise RuntimeError("boom")

    def later() -> None:
        ran.append("later")

    failures = matrix.collect_cleanup_failures([("broken", broken), ("later", later)])
    assert ran == ["broken", "later"]
    assert len(failures) == 1
    assert "broken" in failures[0]


def test_the_cleanup_failures_are_reported_together():
    failures = matrix.collect_cleanup_failures(
        [
            ("first", lambda: (_ for _ in ()).throw(RuntimeError("one"))),
            ("second", lambda: (_ for _ in ()).throw(RuntimeError("two"))),
        ]
    )
    assert len(failures) == 2
    assert "one" in failures[0]
    assert "two" in failures[1]


def test_a_successful_cleanup_reports_nothing():
    assert matrix.collect_cleanup_failures([("ok", lambda: None)]) == []


def test_the_config_restoration_replaces_the_file_atomically(tmp_path):
    """A reader must see the old file or the new one, never a half write."""
    target = tmp_path / "bridge.yaml"
    target.write_text("old\n", encoding="utf-8")
    matrix.atomic_write_text(target, "new\n")
    assert target.read_text(encoding="utf-8") == "new\n"


def test_the_atomic_write_leaves_no_temporary_file_behind(tmp_path):
    target = tmp_path / "bridge.yaml"
    target.write_text("old\n", encoding="utf-8")
    matrix.atomic_write_text(target, "new\n")
    assert [entry.name for entry in tmp_path.iterdir()] == ["bridge.yaml"]


def test_the_atomic_write_keeps_the_file_mode(tmp_path):
    """The container reads the config as a specific user; the mode matters."""
    target = tmp_path / "bridge.yaml"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, 0o640)
    matrix.atomic_write_text(target, "new\n")
    assert target.stat().st_mode & 0o777 == 0o640


def test_a_failed_atomic_write_leaves_the_original_file_intact(tmp_path, monkeypatch):
    """A crash during the write must not truncate the live config."""
    target = tmp_path / "bridge.yaml"
    target.write_text("old\n", encoding="utf-8")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(matrix.os, "replace", boom)
    with pytest.raises(OSError):
        matrix.atomic_write_text(target, "new\n")
    assert target.read_text(encoding="utf-8") == "old\n"
    assert [entry.name for entry in tmp_path.iterdir()] == ["bridge.yaml"]


def test_the_config_patch_and_the_restoration_use_the_same_atomic_write(
    tmp_path, monkeypatch
):
    """Both writes go through the atomic replace, so neither can tear."""
    target = tmp_path / "bridge.yaml"
    target.write_text("host: openhop-repeater-a\n", encoding="utf-8")
    seen: list[str] = []
    original = matrix.os.replace

    def recording(src, dst):
        seen.append(str(dst))
        return original(src, dst)

    monkeypatch.setattr(matrix.os, "replace", recording)
    matrix.atomic_write_text(target, "host: openhop-fault-proxy\n")
    matrix.atomic_write_text(target, "host: openhop-repeater-a\n")
    assert seen == [str(target), str(target)]
    assert target.read_text(encoding="utf-8") == "host: openhop-repeater-a\n"


def test_the_patch_rewrites_the_meshcore_peer_and_nothing_else():
    """Only the meshcore adapter's host and port move to the splice."""
    config = (
        "adapters:\n"
        "  meshcore:\n"
        "    openhop-a:\n"
        '      host: "openhop-repeater-a"\n'
        "      port: 5000\n"
        "  meshtastic:\n"
        "    radio-c:\n"
        '      host: "meshtasticd-c-medre"\n'
        "      port: 4403\n"
    )
    patched = matrix.point_bridge_config_at_splice(config)
    assert '"openhop-fault-proxy"' in patched
    assert "port: 5050" in patched
    assert '"meshtasticd-c-medre"' in patched
    assert "port: 4403" in patched


def test_the_patch_refuses_a_config_that_does_not_match():
    """The caller refuses rather than patching blind."""
    config = "adapters:\n  meshcore:\n    openhop-a:\n      port: 5000\n"
    assert matrix.point_bridge_config_at_splice(config) == config


# ---------------------------------------------------------------------------
# The case's own evidence file keeps the measurement when cleanup fails.
# ---------------------------------------------------------------------------


def test_a_cleanup_failure_is_folded_into_the_cases_own_evidence(tmp_path):
    """The measurement must not be lost to a late cleanup failure."""
    rig = matrix.Matrix(tmp_path / "evidence", "openhop-bridge")
    rig.write_case(
        "c2-backlog-with-live",
        {"case": "c2-backlog-with-live", "pass": True, "failures": []},
    )
    rig.amend_case(
        "c2-backlog-with-live",
        {"cleanup_failures": ["remove the fault splice: boom"]},
    )
    payload = json.loads(
        (tmp_path / "evidence" / "c2-backlog-with-live.json").read_text()
    )
    assert payload["pass"] is False
    assert payload["cleanup_failures"] == ["remove the fault splice: boom"]
    assert rig.results[-1]["status"] == "FAIL"


def test_a_not_run_case_keeps_its_not_run_status(tmp_path):
    """A case that could not measure is NOT RUN, not FAIL."""
    rig = matrix.Matrix(tmp_path / "evidence", "openhop-bridge")
    rig.write_case(
        "c2-backlog-with-live",
        {
            "case": "c2-backlog-with-live",
            "pass": False,
            "status": "NOT RUN",
            "reason": "the fault splice did not start",
        },
    )
    assert rig.results[-1]["status"] == "NOT RUN"


# ---------------------------------------------------------------------------
# The case itself, driven against a stub rig: no Docker call is made.
# ---------------------------------------------------------------------------


BACK_PREFIX = "p4c2b"
LIVE_PREFIX = "p4c2l"
BACKLOG_AT = "2026-11-27T01:00:00+00:00"
BACKLOG_AT_PLUS = "2026-11-27T01:01:00+00:00"
LIVE_AT = "2026-11-27T01:02:00+00:00"
LIVE_AT_PLUS = "2026-11-27T01:02:01+00:00"


def backlog_markers(count: int) -> list[str]:
    return [f"{BACK_PREFIX}-{index}-aabb" for index in range(count)]


def live_markers(count: int) -> list[str]:
    return [f"{LIVE_PREFIX}-{index}-ccdd" for index in range(count)]


def iso_to_epoch(text: str) -> float:
    """The epoch seconds of an ISO stamp, read through the module's parser."""
    stamp = matrix.wall_timestamp(text)
    assert stamp is not None
    return stamp


class StubRig(matrix.Matrix):
    """The case, with every Docker-touching step replaced by a fixture.

    The rig carries the inputs the case reads - the backlog and live
    markers, the companion A queue rows, the A-side arrival stamps and
    the peer's acknowledgement - so the case's own wiring can be
    exercised without a container.
    """

    def __init__(
        self,
        evidence_dir: Path,
        *,
        backlog: int = 2,
        live: int = 2,
        live_accepted: int | None = None,
        a_side_arrivals: dict[str, float] | None = None,
        drained: bool = True,
    ) -> None:
        super().__init__(evidence_dir, "openhop-bridge")
        self.backlog = backlog
        self.live = live
        self.live_accepted = live if live_accepted is None else live_accepted
        self.a_side_arrivals = a_side_arrivals or {}
        self.drained = drained
        self.splice_removed = False

    def preconditions(self, note: str) -> dict:
        return {"medre_stopped": True, "companion_a_client_free": True}

    def repeater_queue(self, container: str, needle: str):
        rows = [{"text": marker} for marker in backlog_markers(self.backlog)]
        return rows, {}

    def medre_events(self, needle: str, only=None, container=None):
        events = [
            {"text": f"MEDRE-RADIO-b: {marker}", "created_at": BACKLOG_AT}
            for marker in backlog_markers(self.backlog)[:1]
        ]
        events += [
            {"text": f"MEDRE-RADIO-b: {marker}", "created_at": BACKLOG_AT_PLUS}
            for marker in backlog_markers(self.backlog)[1:]
        ]
        events += [
            {"text": f"MEDRE-RADIO-b: {marker}", "created_at": LIVE_AT}
            for marker in live_markers(self.live)[:1]
        ]
        events += [
            {"text": f"MEDRE-RADIO-b: {marker}", "created_at": LIVE_AT_PLUS}
            for marker in live_markers(self.live)[1:]
        ]
        if only is not None:
            events = [
                event for event in events if matrix.nonce_marker(event["text"]) in only
            ]
        return events

    def start_splice(self, fault: dict) -> None:
        self.owned_containers[matrix.PROXY] = "stub-splice-id"

    def wait_for(self, predicate, timeout: float, interval: float = 1.0) -> bool:
        # The readiness waits (the bridge and the splice) always succeed;
        # the DRAIN waits report whether the drain finished.
        if timeout >= 180:
            return self.drained
        return True

    def remove_splice(self) -> str:
        self.splice_removed = True
        return matrix.REMOVAL_REMOVED

    def _restore_bridge(self, config_was_patched: bool) -> None:
        return None


def install_stub_rig(monkeypatch, tmp_path: Path, rig: StubRig) -> StubRig:
    """Wire the module's Docker calls onto the stub rig."""
    config = tmp_path / "lab" / "state" / "config" / "medre-openhop-bridge.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "adapters:\n"
        "  meshcore:\n"
        "    openhop-a:\n"
        '      host: "openhop-repeater-a"\n'
        "      port: 5000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(matrix, "LAB_ROOT", tmp_path)
    monkeypatch.setattr(matrix, "container_running", lambda name: True)
    monkeypatch.setattr(matrix, "checked_docker", lambda *args, **kwargs: "")
    monkeypatch.setattr(matrix, "run", lambda *args, **kwargs: (0, "", ""))
    monkeypatch.setattr(
        matrix,
        "peer_send",
        lambda *args, **kwargs: {
            "pass": True,
            "accepted_count": rig.backlog,
            "nonces": backlog_markers(rig.backlog),
            "sends": [
                {"nonce": marker, "accepted": True}
                for marker in backlog_markers(rig.backlog)
            ],
        },
    )
    monkeypatch.setattr(matrix.PeerSender, "start", lambda self, command: None)
    monkeypatch.setattr(
        matrix.PeerSender,
        "collect",
        lambda self, timeout: {
            "pass": True,
            "accepted_count": rig.live_accepted,
            "nonces": live_markers(rig.live),
            "sends": [
                {"nonce": marker, "accepted": True}
                for marker in live_markers(rig.live_accepted)
            ],
        },
    )
    monkeypatch.setattr(matrix.PeerSender, "close", lambda self: None)

    class StubSampler:
        def __init__(self, read_rows, interval=2.0):
            self._read_rows = read_rows

        def start(self):
            return None

        def stop(self):
            return dict(rig.a_side_arrivals)

    monkeypatch.setattr(matrix, "LiveArrivalSampler", StubSampler)
    return rig


def a_side_arrivals_for(markers: list[str], base: float) -> dict[str, float]:
    """A-side arrival stamps for the markers, inside the drain window."""
    return {marker: base + index * 10.0 for index, marker in enumerate(markers)}


def read_case(evidence_dir: Path) -> dict:
    return json.loads((evidence_dir / "c2-backlog-with-live.json").read_text())


def test_the_case_judges_the_overlap_from_the_a_side_arrival_stamps(
    monkeypatch, tmp_path
):
    """The peer's acknowledgement is later than the drain; the A-side
    arrival is inside it - and the A-side arrival is what decides."""
    rig = StubRig(
        tmp_path / "evidence",
        backlog=2,
        live=2,
        a_side_arrivals=a_side_arrivals_for(
            live_markers(2), iso_to_epoch(BACKLOG_AT) + 1.0
        ),
    )
    install_stub_rig(monkeypatch, tmp_path, rig)
    rig.case_c2(backlog=2, live=2)
    payload = read_case(tmp_path / "evidence")
    assert payload["pass"] is True, payload["failures"]
    assert payload["overlap_report"]["overlap_in_time"] is True
    assert payload["overlap_report"]["live_a_side_arrival_stamps"]


def test_the_case_fails_when_a_live_marker_has_no_a_side_evidence(
    monkeypatch, tmp_path
):
    """A live marker companion A never showed arriving fails the case."""
    arrivals = a_side_arrivals_for(live_markers(2), iso_to_epoch(BACKLOG_AT) + 1.0)
    del arrivals[live_markers(2)[1]]
    rig = StubRig(tmp_path / "evidence", backlog=2, live=2, a_side_arrivals=arrivals)
    install_stub_rig(monkeypatch, tmp_path, rig)
    rig.case_c2(backlog=2, live=2)
    payload = read_case(tmp_path / "evidence")
    assert payload["pass"] is False
    assert any(
        "no A-side arrival evidence" in failure for failure in payload["failures"]
    )


def test_the_case_fails_when_the_peer_accepted_fewer_than_requested(
    monkeypatch, tmp_path
):
    """The requested workload is the contract, not the accepted count."""
    rig = StubRig(
        tmp_path / "evidence",
        backlog=2,
        live=2,
        live_accepted=1,
        a_side_arrivals=a_side_arrivals_for(
            live_markers(1), iso_to_epoch(BACKLOG_AT) + 1.0
        ),
    )
    install_stub_rig(monkeypatch, tmp_path, rig)
    rig.case_c2(backlog=2, live=2)
    payload = read_case(tmp_path / "evidence")
    assert payload["pass"] is False
    assert any(
        "accepted 1 of the requested 2 live sends" in failure
        for failure in payload["failures"]
    )


def test_the_case_does_not_judge_duplicates_on_an_unfinished_drain(
    monkeypatch, tmp_path
):
    """A duplicate count from an unfinished drain is not judged."""
    rig = StubRig(
        tmp_path / "evidence",
        backlog=2,
        live=2,
        drained=False,
        a_side_arrivals=a_side_arrivals_for(
            live_markers(2), iso_to_epoch(BACKLOG_AT) + 1.0
        ),
    )
    install_stub_rig(monkeypatch, tmp_path, rig)
    rig.case_c2(backlog=2, live=2)
    payload = read_case(tmp_path / "evidence")
    assert payload["duplicate_judgement"] == "NOT RUN"
    assert payload["pass"] is False
    assert any(
        "did not finish within its" in failure for failure in payload["failures"]
    )


def test_the_case_removes_the_splice_it_created(monkeypatch, tmp_path):
    """The splice the case created must not be left behind."""
    rig = StubRig(
        tmp_path / "evidence",
        backlog=2,
        live=2,
        a_side_arrivals=a_side_arrivals_for(
            live_markers(2), iso_to_epoch(BACKLOG_AT) + 1.0
        ),
    )
    install_stub_rig(monkeypatch, tmp_path, rig)
    rig.case_c2(backlog=2, live=2)
    assert rig.splice_removed is True


def test_a_live_marker_sent_after_the_drain_needs_no_a_side_stamp(
    monkeypatch, tmp_path
):
    """A marker sent after the last backlog delivery cannot overlap the
    drain: its queue row lives one fetch cycle, under the sampler's
    cadence, so the stamp rule covers only the markers sent while the
    drain ran.  Its delivery is still judged in full by the other legs.
    """
    markers = live_markers(2)
    arrivals = a_side_arrivals_for(markers, iso_to_epoch(BACKLOG_AT) + 1.0)
    del arrivals[markers[1]]
    rig = StubRig(tmp_path / "evidence", backlog=2, live=2, a_side_arrivals=arrivals)
    install_stub_rig(monkeypatch, tmp_path, rig)
    # Give the SECOND live marker a send start AFTER the drain's last
    # backlog delivery (BACKLOG_AT_PLUS); the first keeps none, which
    # must stay fail-closed.
    original_collect = matrix.PeerSender.collect

    def collect_with_stamps(self, timeout):
        result = original_collect(self, timeout)
        stamps = {
            markers[0]: None,
            markers[1]: iso_to_epoch(BACKLOG_AT_PLUS) + 30.0,
        }
        for entry in result.get("sends") or []:
            entry["started_at"] = matrix.stamp_to_iso(stamps[entry["nonce"]])
        return result

    monkeypatch.setattr(matrix.PeerSender, "collect", collect_with_stamps)
    rig.case_c2(backlog=2, live=2)
    payload = read_case(tmp_path / "evidence")
    assert payload["pass"] is True, payload["failures"]
    assert payload["a_side_arrival_evidence"]["sent_after_drain_markers"] == [
        markers[1]
    ]


def test_a_live_marker_with_no_parseable_start_stays_subject_to_the_stamp_rule(
    monkeypatch, tmp_path
):
    """The boundary must fail closed: a send without a parseable start
    time cannot claim it ran after the drain, so the stamp rule holds."""
    markers = live_markers(2)
    arrivals = a_side_arrivals_for(markers, iso_to_epoch(BACKLOG_AT) + 1.0)
    del arrivals[markers[1]]
    rig = StubRig(tmp_path / "evidence", backlog=2, live=2, a_side_arrivals=arrivals)
    install_stub_rig(monkeypatch, tmp_path, rig)
    rig.case_c2(backlog=2, live=2)
    payload = read_case(tmp_path / "evidence")
    assert payload["pass"] is False
    assert any(
        "no A-side arrival evidence" in failure for failure in payload["failures"]
    )


def test_a_replaced_client_that_reported_its_eviction_passes():
    """The replaced client is EXPECTED to end early: its probe exits
    nonzero and its generic pass flag is False by design, so the case
    judges the eviction facts - disconnect inside the window, nothing
    received, zero duplicates - not the pass flag."""
    needle = "p4c4abcdef-0-123456"
    send = {"pass": True, "nonces": [needle]}
    second = {
        "pass": True,
        "arrival_count": 1,
        "disconnected_before_window_end": False,
        "arrivals": [{"text": f"MEDRE-RADIO-a: {needle}"}],
    }
    first = {
        "exit_status": 1,
        "disconnected_before_window_end": True,
        "arrival_count": 0,
        "duplicate_client_events": 0,
    }
    assert matrix.replacement_failures(first, second, send, 1) == []


def test_a_silent_replaced_client_fails_the_case():
    """A replaced client that produced no observation proves nothing."""
    needle = "p4c4abcdef-0-123456"
    send = {"pass": True, "nonces": [needle]}
    second = {
        "pass": True,
        "arrival_count": 1,
        "disconnected_before_window_end": False,
        "arrivals": [{"text": f"MEDRE-RADIO-a: {needle}"}],
    }
    failures = matrix.replacement_failures({}, second, send, 1)
    # An empty report proves nothing beyond the missing eviction: the
    # observation claim is only judgeable when the eviction was reported.
    assert failures == ["the first client did not report its eviction"]


def test_a_replaced_client_that_received_a_message_fails_the_case():
    """A delivery reaching the replaced client after the eviction is an
    out-of-contract delivery, not a proof."""
    needle = "p4c4abcdef-0-123456"
    send = {"pass": True, "nonces": [needle]}
    second = {
        "pass": True,
        "arrival_count": 1,
        "disconnected_before_window_end": False,
        "arrivals": [{"text": f"MEDRE-RADIO-a: {needle}"}],
    }
    first = {
        "exit_status": 1,
        "disconnected_before_window_end": True,
        "arrival_count": 1,
        "duplicate_client_events": 0,
    }
    failures = matrix.replacement_failures(first, second, send, 1)
    assert any("empty post-replacement observation" in failure for failure in failures)
