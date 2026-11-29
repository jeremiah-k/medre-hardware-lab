"""Offline pins for the matrix drivers' EVIDENCE WIRING.

The helpers a verdict rests on are pure, so they are pinned in
``test_openhop_matrix_evidence.py``.  This file pins the other half of
the contract: that the case bodies actually USE them, and that the
rules the wiring depends on hold for the shapes the drivers produce.

The rules pinned here:

* the close window names the connection that was PARKED before the
  fault was armed, and the driver records that id rather than
  inferring it from the close events afterwards;
* the retry that the blackhole case waits for is one the SPLICE
  discarded - a client-side attempt line is not wire evidence;
* the recovery after a blackhole is attributed to ONE connection, and a
  recovery nobody can name is not a proven recovery;
* the interrupted drain's backlog is what the companion's own queue
  rows showed, and the recovery is measured from the first delivery of
  one of those markers;
* a measured timeout after a valid workload is a FAIL that carries its
  captured evidence, and the capture completes BEFORE the verdict row
  is written;
* the fault's CLEAR is the splice's own record of it, not a sampled
  wall-clock instant.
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

SOURCE = (TOOLS / "openhop_fault_matrix.py").read_text(encoding="utf-8")


def stamped(at: str, payload: dict) -> str:
    return f"{at} {json.dumps(payload)}"


def event(at: str, name: str, connection: int, **extra) -> str:
    return stamped(at, {"event": name, "connection": connection, **extra})


# ---------------------------------------------------------------------------
# The close window names the PARKED connection, recorded before the arm
# ---------------------------------------------------------------------------


def test_the_reconnect_case_records_the_parked_connection_before_the_arm():
    """The id is read from the splice's own records before the arm.

    Inferring it from the close events afterwards would let a reconnect
    inside the window look like the established link, so the driver
    reads it BEFORE it arms and refuses to judge without it.
    """
    source = SOURCE
    arm = source.index(
        "established_connection_before_arm(\n                timestamped_logs(PROXY), armed_at\n            )"
    )
    write = source.index(
        'write_fault(\n                fault_path,\n                {\n                    "delay_ms": 400,'
    )
    assert arm < write, "the parked connection must be read before the arm"


def test_the_reconnect_case_passes_the_recorded_id_to_the_close_window():
    """The judge must not fall back to the inferred connection."""
    assert "established_connection=established" in SOURCE
    # The call must carry the recorded id, not fall back to the inferred
    # path the judge uses when no id is supplied.
    call = SOURCE[SOURCE.index("close_window_evidence(\n                ") :]
    assert "established_connection=established" in call[:400]


def test_the_close_window_names_the_recorded_connection_not_the_lowest():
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
    # The PARKED connection was 2 (the last one open before the arm),
    # while the lowest connection id is 1.
    parked = fault.established_connection_before_arm(log, armed)
    assert parked == 2
    evidence = fault.close_window_evidence(
        log, armed, end, established_connection=parked
    )
    assert evidence["established_connection"] == 2
    assert evidence["established_connection_source"] == "recorded_before_the_arm"
    assert evidence["in_flight_close_on_established"]["connection"] == 2
    assert [item["connection"] for item in evidence["discarded_handshake_closes"]] == []


# ---------------------------------------------------------------------------
# The retry is wire evidence only when the splice discarded it
# ---------------------------------------------------------------------------


def test_the_blackhole_case_waits_for_a_splice_discarded_retry():
    """The blackhole stays armed until the wire evidence arrives.

    Clearing the fault on a client-side "reconnect attempt" line would
    let the retry succeed on a link the fault never touched.
    """
    assert "retry_discarded_by_the_splice" in SOURCE
    assert "blackholed_retry_connections(" in SOURCE


def test_a_retry_the_splice_never_saw_is_not_a_retry():
    """A client-side attempt without the splice's own record proves nothing."""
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


def test_the_parked_connection_is_not_counted_as_its_own_retry():
    """The blackhole armed on the parked link is not the retry evidence."""
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            stamped(
                "2026-01-01T00:00:02Z",
                {
                    "event": "blackhole_armed",
                    "direction": "stall_server_to_client",
                    "connection": 1,
                },
            ),
        )
    )
    armed = fault.wall_timestamp("2026-01-01T00:00:01Z")
    assert (
        fault.blackholed_retry_connections(log, armed, established_connection=1) == []
    )


# ---------------------------------------------------------------------------
# The recovery after the blackhole names ONE connection
# ---------------------------------------------------------------------------


def test_the_surviving_link_recovery_is_attributed_to_one_connection():
    """A recovery nobody can name is not a proven recovery."""
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:06Z", "frame_forwarded", 1, packet_type="0x08"),
        )
    )
    cleared = fault.wall_timestamp("2026-01-01T00:00:04Z")
    attribution = fault.recovery_connection_attribution(log, cleared)
    assert attribution["attributed"] is True
    assert attribution["recovery_connection"] == 1
    # The connection was opened BEFORE the clear: it SURVIVED the fault.
    assert attribution["survived_the_fault"] is True


def test_a_reconnection_after_the_clear_is_not_a_surviving_link():
    log = "\n".join(
        (
            event("2026-01-01T00:00:01Z", "connection_open", 1),
            event("2026-01-01T00:00:06Z", "connection_open", 2),
            event("2026-01-01T00:00:07Z", "frame_forwarded", 2, packet_type="0x08"),
        )
    )
    cleared = fault.wall_timestamp("2026-01-01T00:00:04Z")
    attribution = fault.recovery_connection_attribution(log, cleared)
    assert attribution["recovery_connection"] == 2
    assert attribution["survived_the_fault"] is False


def test_a_recovery_with_no_traffic_is_unattributed():
    attribution = fault.recovery_connection_attribution(
        "", fault.wall_timestamp("2026-01-01T00:00:04Z")
    )
    assert attribution["attributed"] is False
    assert attribution["reason"]


# ---------------------------------------------------------------------------
# The interrupted drain's backlog comes from the companion's own rows
# ---------------------------------------------------------------------------


def test_the_drain_stall_case_samples_the_companion_queue_while_stalled():
    """The repeater deletes a row as soon as the client takes it, so the
    evidence that the companion HELD the backlog exists only while the
    drain is stalled."""
    assert "queue_samples" in SOURCE
    assert "self.companion_queue_sample(prefix)" in SOURCE


def test_the_drain_stall_backlog_is_the_companions_own_rows():
    """A send initiation proves nothing about the companion's queue."""
    assert "proven_backlog = proven_backlog_markers(" in SOURCE
    # The old, send-initiation-derived set must be gone from the case.
    assert "queued_before_window_end = {" not in SOURCE


def test_the_recovery_is_measured_from_the_first_proven_backlog_delivery():
    """A late send delivered after the window is not the drain resuming."""
    assert "resume_seconds = first_backlog_delivery_seconds(" in SOURCE


def test_a_backlog_the_companion_never_held_fails_the_case():
    """Without the companion's rows the backlog was never proven."""
    assert "the interrupted drain's backlog" in SOURCE
    assert "was never proven and the recovery cannot be measured" in SOURCE


# ---------------------------------------------------------------------------
# A measured timeout is a FAIL that carries its evidence
# ---------------------------------------------------------------------------


def test_the_measured_timeout_paths_record_a_failure_not_a_not_run():
    """A valid workload plus a measured outcome is a FAIL."""
    for reason in (
        "did not observe recovery and an empty companion queue",
        "did not observe the interrupted backlog drain finish",
        "did not observe a reconnect after the fault window",
        "the replacement connection did not drain the traffic batch",
        "did not observe the blackholed batch drain after restoration",
        "the delayed link did not finish the traffic batch",
    ):
        index = SOURCE.index(f'"{reason}"')
        # The reason is passed to measured_failure, not to not_run.
        window = SOURCE[max(0, index - 400) : index]
        assert "measured_failure(" in window, reason


def test_the_capture_completes_before_the_verdict_row_is_written():
    """No verdict row can exist without its evidence."""
    body = SOURCE[
        SOURCE.index("    def measured_failure(") : SOURCE.index(
            "    def companion_queue_sample("
        )
    ]
    assert body.index("self.capture_case_logs(") < body.index(
        "self.write(name, payload)"
    )


def test_a_capture_failure_keeps_the_measured_verdict():
    """The measurement happened; a capture error must not hide it."""
    body = SOURCE[
        SOURCE.index("    def measured_failure(") : SOURCE.index(
            "    def companion_queue_sample("
        )
    ]
    assert "log_capture_failure" in body
    assert "except Exception" in body


# ---------------------------------------------------------------------------
# The fault's clear is the splice's own record of it
# ---------------------------------------------------------------------------


def test_the_window_case_measures_from_the_observed_clear():
    """A sampled wall-clock instant can sit on either side of the clear.

    The splice's own record of the clear is searched from the
    REPLACEMENT instant, which is sampled before the fault file is
    written: the splice may resume forwarding in the moment the file
    changes, and a search anchored after that moment would miss the
    frame that proves the fault stopped applying.
    """
    assert "replaced_at = time.time()" in SOURCE
    assert "observed_clear = self.observe_fault_clear(replaced_at)" in SOURCE
    assert "observed_fault_clear_at" in SOURCE


def test_the_observed_clear_is_the_first_frame_forwarded_after_the_replacement():
    log = "\n".join(
        (
            event("2026-01-01T00:00:10Z", "frame_forwarded", 1, packet_type="0x08"),
            event("2026-01-01T00:00:25Z", "frame_forwarded", 1, packet_type="0x08"),
        )
    )
    after = fault.wall_timestamp("2026-01-01T00:00:20Z")
    assert fault.observed_fault_clear(log, after) == fault.wall_timestamp(
        "2026-01-01T00:00:25Z"
    )


# ---------------------------------------------------------------------------
# The final accounting needs the companion to be provably quiet
# ---------------------------------------------------------------------------


def test_the_bounded_case_requires_upstream_quiescence():
    """A stopped client is not proof that an in-flight fetch stopped popping."""
    assert "quiescence = self.await_upstream_quiescence(freeze_at)" in SOURCE
    assert "the companion was not provably quiet after the client" in SOURCE


def test_the_bounded_case_keeps_observed_and_unknown_losses_apart():
    """An unknown loss is a failure; an observed one is the bound."""
    assert "loss_split = classify_lost_markers(" in SOURCE
    assert "are explained by no recorded drop event" in SOURCE
