"""Offline pins for the matrix evidence contracts.

The drivers that carry these contracts are Docker-driven, so every rule
here is expressed as a PURE helper and pinned against a fixture capture.
The rules are the ones a verdict depends on:

* the close window must name the connection that was PARKED before the
  fault was armed, never one inferred afterwards;
* the final accounting needs the companion to be provably quiet: a
  stopped client is not proof that an in-flight fetch stopped popping;
* a marker a drop event names is an OBSERVED loss, and a marker nothing
  explains is UNKNOWN - the two must not be counted as one number;
* the interrupted drain's backlog is what the companion demonstrably
  held, and the recovery is measured from the first delivery of one of
  those markers;
* a client-side reconnect attempt is not wire evidence: the retry must
  have been discarded by the splice itself;
* an exit that abandons accepted traffic must drain it, and the store
  contention must be this run's own rejected write.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, TOOLS / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fault = _load("openhop_fault_matrix", "openhop_fault_matrix.py")
ordering = _load("openhop_ordering_matrix", "openhop_ordering_matrix.py")


def stamped(at: str, payload: dict) -> str:
    return f"{at} {json.dumps(payload)}"


def event(at: str, name: str, connection: int, **extra) -> str:
    return stamped(at, {"event": name, "connection": connection, **extra})


# ---------------------------------------------------------------------------
# The parked connection is identified BEFORE the fault is armed
# ---------------------------------------------------------------------------


def test_the_parked_connection_is_the_last_open_one_before_the_arm():
    """The splice numbers its connections in arrival order.

    The connection the client was parked on is the last one the splice
    opened before the arm that had not been closed. Inferring it from
    the close events afterwards would be a guess: a reconnect inside the
    window would then look like the established link.
    """
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:02Z", "connection_open", 2),
            event("2026-01-01T00:00:03Z", "connection_close", 1),
            event("2026-01-01T00:00:06Z", "connection_open", 3),
        )
    )
    armed = fault.wall_timestamp("2026-01-01T00:00:05Z")
    assert fault.established_connection_before_arm(log, armed) == 2


def test_no_parked_connection_means_no_verdict():
    """With no open connection before the arm, the caller must refuse."""
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:02Z", "connection_close", 1),
        )
    )
    armed = fault.wall_timestamp("2026-01-01T00:00:05Z")
    assert fault.established_connection_before_arm(log, armed) is None
    assert fault.established_connection_before_arm("", armed) is None


def test_the_close_window_is_attributed_to_the_recorded_connection():
    """The recorded id decides; a later connection's close is a handshake."""
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:02Z", "connection_open", 2),
            event("2026-01-01T00:00:06Z", "closed_by_fault_window", 1),
            event("2026-01-01T00:00:07Z", "closed_by_fault_window", 2),
        )
    )
    armed = fault.wall_timestamp("2026-01-01T00:00:05Z")
    end = fault.wall_timestamp("2026-01-01T00:00:20Z")
    evidence = fault.close_window_evidence(log, armed, end, established_connection=1)
    assert evidence["established_connection"] == 1
    assert evidence["in_flight_close_on_established"]["connection"] == 1
    assert [
        event["connection"] for event in evidence["discarded_handshake_closes"]
    ] == [2]


# ---------------------------------------------------------------------------
# The companion must be provably quiet before the final accounting
# ---------------------------------------------------------------------------


def test_a_closed_connection_with_no_later_frames_is_quiescent():
    """The client is gone and nothing reached the companion afterwards."""
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:02Z", "c2s_frame", 1, command="0x0a"),
            event(
                "2026-01-01T00:00:02Z", "message_frame_dropped", 1, packet_type="0x0a"
            ),
            event("2026-01-01T00:00:03Z", "connection_close", 1),
        )
    )
    stopped = fault.wall_timestamp("2026-01-01T00:00:04Z")
    evidence = fault.upstream_quiescence_evidence(log, stopped)
    assert evidence["quiescent"] is True
    assert evidence["reason"] is None
    assert evidence["final_empty_reply_at"] is not None


def test_a_fetch_after_an_empty_reply_remains_outstanding_at_close():
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:02Z", "c2s_frame", 1, command="0x0a"),
            event("2026-01-01T00:00:03Z", "frame_forwarded", 1, packet_type="0x0a"),
            event("2026-01-01T00:00:04Z", "c2s_frame", 1, command="0x0a"),
            event("2026-01-01T00:00:05Z", "connection_close", 1),
        )
    )
    evidence = fault.upstream_quiescence_evidence(
        log, fault.wall_timestamp("2026-01-01T00:00:06Z")
    )
    assert evidence["quiescent"] is False
    assert evidence["outstanding_fetches"] == 1


def test_a_frame_after_the_stop_breaks_quiescence():
    """A frame that reached the companion after the stop can still pop."""
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:05Z", "connection_close", 1),
            event("2026-01-01T00:00:06Z", "frame_forwarded", 1, packet_type="0x08"),
        )
    )
    stopped = fault.wall_timestamp("2026-01-01T00:00:04Z")
    evidence = fault.upstream_quiescence_evidence(log, stopped)
    assert evidence["quiescent"] is False
    assert evidence["reason"]


# ---------------------------------------------------------------------------
# Observed loss and unknown stay distinct
# ---------------------------------------------------------------------------


def test_a_named_drop_is_an_observed_loss_and_the_rest_are_unknown():
    """Only a marker a drop event names may be counted as consumed."""
    result = fault.classify_lost_markers(
        ["p4qd-1-aaaaaaaa", "p4qd-2-bbbbbbbb"], {"p4qd-1-aaaaaaaa"}
    )
    assert result["observed_losses"] == ["p4qd-1-aaaaaaaa"]
    assert result["unknown_losses"] == ["p4qd-2-bbbbbbbb"]
    assert result["observed_loss_count"] == 1
    assert result["unknown_loss_count"] == 1


# ---------------------------------------------------------------------------
# The backlog is what the companion held; the recovery is its first delivery
# ---------------------------------------------------------------------------


def test_only_queue_rows_observed_before_the_window_end_prove_the_backlog():
    """A send initiation proves nothing about the companion's queue."""
    samples = [
        {"at": 10.0, "rows": [{"text": "p4qsd-0-aaaaaaaa"}]},
        {"at": 30.0, "rows": [{"text": "p4qsd-1-bbbbbbbb"}]},
    ]
    assert fault.proven_backlog_markers(samples, 20.0) == {"p4qsd-0-aaaaaaaa"}
    assert fault.proven_backlog_markers(samples, 40.0) == {
        "p4qsd-0-aaaaaaaa",
        "p4qsd-1-bbbbbbbb",
    }


def test_a_marker_of_another_run_is_not_backlog_evidence():
    samples = [{"at": 10.0, "rows": [{"text": "p4qsd-0-aaaaaaaa"}]}]
    assert fault.proven_backlog_markers(samples, 20.0, {"p4other-0-cccccccc"}) == set()


def test_the_recovery_is_measured_from_the_first_proven_backlog_delivery():
    """A late send delivered after the window is not the drain resuming."""
    backlog = {"p4qsd-0-aaaaaaaa"}
    deliveries = [
        {"created_at": "2026-01-01T00:00:30+00:00", "payload": "p4qsd-9-zzzzzzzz"},
        {"created_at": "2026-01-01T00:00:40+00:00", "payload": "p4qsd-0-aaaaaaaa"},
    ]
    end = fault.wall_timestamp("2026-01-01T00:00:20+00:00")
    assert fault.first_backlog_delivery_seconds(deliveries, backlog, end) == 20.0
    # Without a proven backlog marker there is no recovery to measure.
    assert fault.first_backlog_delivery_seconds(deliveries, set(), end) is None


# ---------------------------------------------------------------------------
# The retry must have been discarded by the splice itself
# ---------------------------------------------------------------------------


def test_a_retry_discarded_by_the_splice_is_the_wire_evidence():
    """The splice dropped the retry's own frames: the attempt reached it.

    The splice records the discard as ``blackhole_armed`` with the
    direction it discarded, so that is the event the evidence is read
    from.
    """
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:05Z", "connection_open", 2),
            stamped(
                "2026-01-01T00:00:06Z",
                {
                    "event": "blackhole_armed",
                    "direction": "stall_client_to_server",
                    "connection": 2,
                },
            ),
        )
    )
    armed = fault.wall_timestamp("2026-01-01T00:00:04Z")
    retries = fault.blackholed_retry_connections(log, armed, established_connection=1)
    assert [retry["connection"] for retry in retries] == [2]
    assert retries[0]["directions"] == ["stall_client_to_server"]


def test_a_client_attempt_without_splice_evidence_is_not_a_retry():
    """An attempt the splice never saw proves nothing about the wire."""
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:05Z", "connection_open", 2),
        )
    )
    armed = fault.wall_timestamp("2026-01-01T00:00:04Z")
    assert (
        fault.blackholed_retry_connections(log, armed, established_connection=1) == []
    )


def test_the_recovery_is_attributed_to_one_connection():
    """The surviving link's recovery names the connection that carried it."""
    log = "\n".join(
        (
            event("2026-01-01T00:00:05Z", "connection_open", 2),
            event("2026-01-01T00:00:06Z", "frame_forwarded", 2, packet_type="0x08"),
        )
    )
    cleared = fault.wall_timestamp("2026-01-01T00:00:04Z")
    attribution = fault.recovery_connection_attribution(log, cleared)
    assert attribution["recovery_connection"] == 2
    assert attribution["attributed"] is True
    # With no traffic carried forward, the recovery is unattributed.
    empty = fault.recovery_connection_attribution("", cleared)
    assert empty["attributed"] is False
    assert empty["reason"]


# ---------------------------------------------------------------------------
# The bridge client must be provably stopped before the fault client attaches
# ---------------------------------------------------------------------------


def test_a_bridge_client_still_running_refuses_the_attach():
    """The companion serves one client at a time."""
    verdict = fault.bridge_stop_verdict(0, True)
    assert verdict["stopped"] is False
    assert verdict["reason"]
    # A container that no longer exists is as good as stopped.
    assert fault.bridge_stop_verdict(0, None)["stopped"] is True
    assert fault.bridge_stop_verdict(1, False)["stopped"] is True


def test_the_fault_clear_is_sampled_from_the_splice_record():
    """The splice re-reads the fault file per chunk, so the planned end is
    only the earliest the clear could have happened."""
    log = event("2026-01-01T00:00:25Z", "frame_forwarded", 1, packet_type="0x08")
    planned = fault.wall_timestamp("2026-01-01T00:00:20Z")
    assert fault.observed_fault_clear(log, planned) == fault.wall_timestamp(
        "2026-01-01T00:00:25Z"
    )
    assert fault.observed_fault_clear("", planned) is None


# ---------------------------------------------------------------------------
# The ordering matrix: drain the accepted traffic, prove the contention
# ---------------------------------------------------------------------------


def test_an_exit_with_accepted_traffic_requires_a_drain():
    """Accepted messages stay queued and would pollute the next case."""
    requirement = ordering.exit_drain_requirement("timing_invalid", 5)
    assert requirement["drain_required"] is True
    assert requirement["reason"]
    # Nothing accepted means nothing can pollute a later case.
    assert (
        ordering.exit_drain_requirement("timing_invalid", 0)["drain_required"] is False
    )


def test_the_drain_evidence_must_account_for_every_accepted_marker():
    """A leftover that is neither drained nor quarantined is not a proof."""
    complete = {
        "exit_path": "timing_invalid",
        "accepted_markers": ["p4o1a-0-aaaaaaaa"],
        "drain_attempted": True,
        "drained_markers": ["p4o1a-0-aaaaaaaa"],
        "remaining_after_drain": [],
        "quarantined": False,
    }
    assert ordering.drain_evidence_failure(complete) is None
    leftover = dict(
        complete, drained_markers=[], remaining_after_drain=["p4o1a-0-aaaaaaaa"]
    )
    assert ordering.drain_evidence_failure(leftover)
    assert ordering.drain_evidence_failure(None)


def test_the_contention_must_be_this_runs_own_rejected_write():
    """A rejection of somebody else's write is not this run's contention."""
    lines = [stamped("2026-01-01T00:00:05Z", {"x": 1})]
    lines = [
        "2026-01-01T00:00:05Z repeater - ERROR - Failed to push companion "
        "message: database is locked"
    ]
    mine = {"p4o3-0-aaaaaaaa"}
    attribution = ordering.rejection_attribution(lines, mine, set())
    assert attribution["rejections"] == 1
    assert attribution["marker_attributed_markers"] == []
    assert attribution["attributed"] is False
    assert ordering.contention_premise_failure(attribution, 4)
    # A rejection that carries this run's marker IS the contention.
    with_marker = [
        "2026-01-01T00:00:05Z repeater - ERROR - Failed to push companion "
        "message p4o3-0-aaaaaaaa: database is locked"
    ]
    attributed = ordering.rejection_attribution(with_marker, mine, mine)
    assert attributed["marker_attributed_markers"] == ["p4o3-0-aaaaaaaa"]
    assert attributed["attributed"] is True
    assert ordering.contention_premise_failure(attributed, 4) is None
    # A rejection of ANOTHER run's write does not attribute this run's.
    foreign = [
        "2026-01-01T00:00:05Z repeater - ERROR - Failed to push companion "
        "message p4other-0-1234abcd: database is locked"
    ]
    mixed = ordering.rejection_attribution(foreign, mine, mine)
    assert mixed["foreign_markers"] == ["p4other-0-1234abcd"]
    assert mixed["scope_attributed"] is False
    assert mixed["attributed"] is False


def test_a_lock_that_ended_early_contends_with_nothing():
    """The lock holder must have been alive when the workload was accepted."""
    assert ordering.lock_child_failure(False, 0)
    assert ordering.lock_child_failure(True, None)
    assert ordering.lock_child_failure(True, 1)
    assert ordering.lock_child_failure(True, 0) is None


# ---------------------------------------------------------------------------
# The evidence directories are private
# ---------------------------------------------------------------------------


def test_each_matrix_creates_a_private_evidence_directory(tmp_path):
    """The evidence lives outside Git: another user must not read it."""
    backlog = _load("openhop_backlog_matrix", "openhop_backlog_matrix.py")
    for make in (
        lambda path: backlog.Matrix(path, "openhop-bridge"),
        lambda path: ordering.OrderingMatrix(path, "openhop-bridge"),
        lambda path: fault.FaultMatrix(path),
    ):
        directory = tmp_path / "evidence"
        make(directory)
        assert directory.stat().st_mode & 0o777 == 0o700


# ---------------------------------------------------------------------------
# The block-pair count and the message-overtake count agree
# ---------------------------------------------------------------------------


def test_the_cross_block_count_names_the_pairs_and_the_messages():
    """One late NEWER message can overtake many OLDER ones: one broken
    block pair, several overtaking messages."""
    verdict = ordering.merged_block_verdict(
        [
            "p4o1a-0-aaaaaaaa",
            "p4o1a-1-bbbbbbbb",
            "p4o1b-0-cccccccc",
            "p4o1b-1-dddddddd",
        ],
        ["o1a", "o1b"],
    )
    assert verdict["cross_block_violations"] == 0
    assert verdict["message_overtakes"] == 0
    # The NEWER block arrives first: the pair order broke, and both of
    # its messages overtook the two OLDER ones.
    broken = ordering.merged_block_verdict(
        [
            "p4o1b-0-cccccccc",
            "p4o1b-1-dddddddd",
            "p4o1a-0-aaaaaaaa",
            "p4o1a-1-bbbbbbbb",
        ],
        ["o1a", "o1b"],
    )
    assert broken["cross_block_pair_violations"] == 1
    assert broken["cross_block_violations"] == 1
    assert broken["message_overtakes"] == 4
