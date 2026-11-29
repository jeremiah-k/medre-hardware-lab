#!/usr/bin/env python3
"""Companion ordering cases: arrival order across memory and SQLite.

WHAT THIS DRIVES
----------------
Four questions about the companion's arrival-order contract - deliver
oldest first across the in-memory and persisted queues - each run on the
REAL rig: a real repeater process, its real SQLite store, a real MEDRE
client:

EXIT CONTRACT
-------------
Exit status 0 only when EVERY case this invocation ran is PASS; any FAIL
or NOT RUN makes it 1 (--summary-only writes no case and exits 0).

  o1-older-persisted-newer-memory
      OLDER messages are persisted at the companion while NO client is
      attached.  NEWER messages then arrive while the store is locked
      for the derived lock budget (the retry coverage plus the send
      budget, see MEMORY_LOCK_SECONDS) - longer than the repeater's
      whole persist-retry budget
      (a failed persist is retried every 1 s until 60 s after its first
      failure, then never again) - so every retry lands while the lock
      holds and the NEWER block stays in memory BY CONSTRUCTION.  The
      lock lifts and the client syncs: the sync must serve the lowest
      outstanding arrival number across BOTH stores, i.e. OLDER then
      NEWER.

  o2-restart-backlog-then-live
      A backlog is persisted, the REPEATER is restarted (the queue
      survives and the arrival counter re-seeds above the stored rows),
      and one NEW live message arrives with no client attached.  The
      client then syncs: the live message is delivered exactly once,
      after the whole backlog, in arrival order, whichever store it is
      in when the drain begins.

  o3-store-locked-memory-served
      The store is held under an EXCLUSIVE lock while new messages arrive
      with the client ATTACHED.  The store is WAL, so an exclusive lock
      blocks writes, not reads: the degrade the case asserts is that
      in-memory messages are served WHILE the lock holds, the unreadable-
      store fallback obeys its once-per-episode warning contract (zero
      warnings on a lock alone, never a warning per sync), and the bounded
      persist retry lands every accepted message when the lock lifts -
      nothing lost, nothing duplicated, nothing left behind.  The case
      counts what was served during the lock, arrivals, duplicates,
      order, and what remains persisted after it.

  o4-older-memory-newer-persisted
      The roles of o1's two blocks are swapped: the OLDER messages
      arrive under the derived lock budget with NO client attached and
      stay in memory BY CONSTRUCTION (the lock outlasts the repeater's
      whole persist-retry budget - a failed persist is retried every
      1 s until 60 s after its first failure, then never again - so
      every retry lands while the lock holds); the lock lifts, the
      NEWER messages arrive and are persisted with no client attached.
      The client then syncs and must get the OLDER in-memory block
      entirely before the NEWER persisted block.

WHAT A PASS MEANS
-----------------
A pass says THIS bounded run delivered what was accepted with no duplicate
and the measured order - not "exactly once" and not a delivery guarantee.
The companion protocol has no application-level acknowledgement of durable
admission, and the RF medium is simulated by the lab relay.

Counting rules are the backlog matrix's: a message counts when it carries a
nonce marker (the FULL marker, unique tail included), every count is scoped
to the markers this run sent, and ordering is judged within a case.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)
import openhop_backlog_matrix as backlog  # noqa: E402
import openhop_case_summary as case_summary  # noqa: E402

LAB_ROOT = Path(__file__).resolve().parents[2]

REPEATER_A = backlog.REPEATER_A
MEDRE_BRIDGE = backlog.MEDRE_BRIDGE

# The warning the documented fallback logs when the persisted queue cannot
# be read (repeater/companion/frame_server.py, _sync_message_locked).
FALLBACK_WARNING = "persisted queue unreadable"

# Each five-message batch can queue failed 250 ms writes. A retry
# can wake one interval beyond its 60 s deadline and wait for those writes.
MEMORY_RETRY_COVERAGE_S = 65.0
MEMORY_SEND_BUDGET_S = 19.0
MEMORY_LOCK_SECONDS = int(MEMORY_RETRY_COVERAGE_S + MEMORY_SEND_BUDGET_S)


def utcnow() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


# ---------------------------------------------------------------------------
# Pure helpers (offline-testable)
# ---------------------------------------------------------------------------
def marker_block(marker: str) -> str | None:
    """Return the block tag of a marker (``p4o1a-0-<hex>`` -> ``o1a``)."""
    return backlog.nonce_case(marker)


def marker_index(marker: str) -> int | None:
    return backlog.nonce_index(marker)


def merged_block_verdict(markers: list[str], blocks: list[str]) -> dict:
    """Judge an arrival sequence against an expected BLOCK order.

    ``markers`` is the arrival-ordered sequence of full nonce markers.
    ``blocks`` is the expected order of the block tags (for example
    ``["o1a", "o1b"]``).  The verdict checks:

    * duplicates: a marker arriving twice fails;
    * cross-block order: every marker of an earlier block must arrive
      before every marker of the next block;
    * within-block order: the indices of one block must arrive strictly
      increasing;
    * the arrival sequence is returned so the order is a fact in the
      evidence rather than a summary.
    """
    duplicates = len(markers) - len(set(markers))
    positions: dict[str, list[int]] = {}
    arrivals: list[dict] = []
    for position, marker in enumerate(markers):
        block = marker_block(marker) or ""
        index = marker_index(marker)
        arrivals.append({"block": block, "index": index, "marker": marker})
        positions.setdefault(block, []).append(position)
    cross_violations = 0
    message_overtakes = 0
    for earlier, later in zip(blocks, blocks[1:]):
        earlier_positions = positions.get(earlier) or []
        later_positions = positions.get(later) or []
        if not earlier_positions or not later_positions:
            continue
        if max(earlier_positions) > min(later_positions):
            cross_violations += 1
            # The individual messages that overtook: a LATER-block
            # message recorded before an EARLIER-block one.
            message_overtakes += sum(
                1
                for later_position in later_positions
                for earlier_position in earlier_positions
                if later_position < earlier_position
            )
    within_violations: list[str] = []
    highest: dict[str, int] = {}
    for arrival in arrivals:
        block = arrival["block"]
        index = arrival["index"]
        if index is None:
            continue
        previous = highest.get(block)
        if previous is not None and index < previous:
            within_violations.append(
                f"{block}: index {index} arrived after index {previous}"
            )
        highest[block] = max(previous if previous is not None else -1, index)
    return {
        "arrivals": len(markers),
        "distinct": len(set(markers)),
        "duplicate_arrivals": duplicates,
        # The cross-block count counts BLOCK PAIRS whose order broke, not
        # the individual messages that overtook: one late NEWER message
        # can overtake many OLDER ones but is one broken pair.
        "cross_block_violations": cross_violations,
        "cross_block_pair_violations": cross_violations,
        "message_overtakes": message_overtakes,
        "within_block_violations": within_violations,
        "arrival_sequence": arrivals,
    }


def merge_premise_reason(
    persisted_while_locked: int, persisted_before_drain: int
) -> str | None:
    """Return why the cross-store merge premise failed, or None.

    The merge claim (the sync serves the lowest outstanding arrival
    number across the in-memory AND the persisted queue) is only provable
    when the newer block is IN MEMORY ONLY when the client drains.  The
    store lock is held longer than the repeater's whole persist-retry
    budget, so the premise is strict: a row persisted WHILE THE LOCK WAS
    HELD means the lock did not hold, and a row persisted AFTER THE LIFT
    but BEFORE THE DRAIN means a retry outlived the budget - either way
    part of the newer block is on disk and FIFO over the persisted store
    alone would produce the asserted order.  Both counts must be 0.  The
    case is NOT RUN - but only AFTER the drain, so no rows are left
    behind.
    """
    if persisted_while_locked > 0:
        return (
            f"{persisted_while_locked} row(s) were persisted while the store "
            "was locked: the lock did not hold, so the newer block was not "
            "in memory only and the merge premise cannot be verified"
        )
    if persisted_before_drain > 0:
        return (
            f"{persisted_before_drain} row(s) were persisted after the lock "
            "lifted but before the drain: the lock did not outlast the "
            "persist-retry budget, so the newer block was not in memory "
            "only and the merge premise cannot be verified"
        )
    return None


def memory_block_premise_reason(
    older_persisted_while_store_locked: int,
    older_persisted_after_unlock: int,
    older_persisted_before_drain: int,
    newer_persisted_before_drain: int,
    newer_accepted: int | None,
) -> str | None:
    """Return why the o4 premise failed, or None.

    The o4 claim (the OLDER in-memory block arrives entirely before the
    NEWER persisted block) is only provable when the OLDER block is IN
    MEMORY ONLY and the NEWER block is FULLY PERSISTED when the client
    drains.  The OLDER block arrives under a store lock held longer than
    the repeater's whole persist-retry budget, so the premise is strict:
    an OLDER row persisted WHILE THE LOCK WAS HELD means the lock did not
    hold during the arrivals, and an OLDER row persisted AFTER THE LIFT
    means a retry outlived the budget - either way part of the OLDER
    block is on disk.  All three OLDER persisted counts must be 0, and
    the NEWER persisted count must equal the NEWER accepted send (which
    must be positive).  The case is NOT RUN - but only AFTER the drain,
    so no rows are left behind.
    """
    if older_persisted_while_store_locked > 0:
        return (
            f"{older_persisted_while_store_locked} OLDER row(s) were "
            "persisted while the store was locked: the lock did not hold "
            "during the OLDER batch's arrivals, so the OLDER block was "
            "not in memory only and the premise cannot be verified"
        )
    if older_persisted_after_unlock > 0:
        return (
            f"{older_persisted_after_unlock} OLDER row(s) were persisted "
            "after the lock lifted: a persist retry outlived the budget, "
            "so the OLDER block was not in memory only and the premise "
            "cannot be verified"
        )
    if older_persisted_before_drain > 0:
        return (
            f"{older_persisted_before_drain} OLDER row(s) were persisted "
            "before the drain: the OLDER block was not in memory only and "
            "the premise cannot be verified"
        )
    if not newer_accepted or newer_persisted_before_drain != newer_accepted:
        return (
            f"{newer_persisted_before_drain} of {newer_accepted} accepted "
            "NEWER message(s) were persisted before the drain: the NEWER "
            "block was not fully on disk, so the cross-store order cannot "
            "be verified"
        )
    return None


def no_persist_rejection_failure(rejections: int, accepted: int | None) -> str | None:
    """Return why an unexercised memory-block premise fails, or None.

    The memory-only premise is not established by the ABSENCE of rows
    alone: the batch's persist attempts must have actually reached the
    locked store and been rejected there. The pinned repeater logs one
    error per rejected write attempt (the initial persist and every
    bounded retry), so the observed rejection count inside the lock
    window is the direct operation evidence. A positive accepted send
    with zero rejections means the premise was never exercised.
    """
    if accepted and rejections == 0:
        return (
            "the locked store rejected no companion persist attempt inside "
            "the lock window: the memory-only premise was never exercised"
        )
    return None


def late_insert_failure(
    watermark_before_drain: int | None, watermark_after_drain: int | None
) -> str | None:
    """Return why a post-snapshot insert fails the tier premise, or None.

    The store's AUTOINCREMENT watermark survives row deletion, so an
    insert between the pre-drain snapshot and the post-drain read is
    visible even when the drain already consumed and deleted the row it
    minted. A watermark advance means a persistence retry landed during
    the drain: the block was not held in the tier the premise claims,
    and the snapshots alone could not have shown it.
    """
    if (
        watermark_before_drain is None
        or watermark_after_drain is None
        or watermark_after_drain < watermark_before_drain
    ):
        return "companion row-id watermark is missing or regressed"
    if watermark_after_drain == watermark_before_drain:
        return None
    return (
        f"the companion's row-id watermark advanced from "
        f"{watermark_before_drain} to {watermark_after_drain} during the "
        "drain: a persistence retry inserted a row after the pre-drain "
        "snapshot, so the block was not held in the tier the premise "
        "claims"
    )


# The exit paths that abandon traffic the peer already accepted.  The
# companion keeps those messages queued, and the next case reads that
# queue, so the leftovers would be counted as its own backlog unless
# this run drains (or quarantines and reports) them first.
DRAIN_REQUIRED_EXIT_PATHS = (
    "timing_invalid",
    "accepted_not_persisted",
    "lock_unavailable",
    "premise_failure",
)

# The recorded drain evidence.  A case that leaves accepted traffic
# behind has to say so in its record: which markers it accepted, which
# of them the drain delivered, which were still queued afterwards, and
# whether the leftovers were quarantined.
DRAIN_EVIDENCE_KEYS = (
    "exit_path",
    "accepted_markers",
    "drain_attempted",
    "drained_markers",
    "remaining_after_drain",
    "quarantined",
)

# The lock-related persistence failures the pinned repeater logs.  A
# rejection for any other reason is not contention with the store lock.
LOCK_REJECT_REASONS = (
    "database is locked",
    "database table is locked",
    "database is busy",
)


def exit_drain_requirement(exit_path: str, accepted_count: int | None) -> dict:
    """Decide whether an early exit must drain the traffic it accepted.

    WHY: the peer accepted the messages before the case refused to
    judge, so they stay queued at the companion.  A later case reads
    that queue and would count the leftovers as its own backlog, and
    the accepted workload of this run would be hidden.  An exit that
    abandons accepted traffic must therefore drain it (or quarantine it
    and report that), which is what this decision asks for.

    ``exit_path`` names the exit, ``accepted_count`` is how many
    messages the peer accepted.  No accepted message means nothing can
    pollute a later case, so no drain is needed.
    """
    accepted = int(accepted_count or 0)
    if accepted <= 0:
        return {
            "exit_path": exit_path,
            "accepted_count": 0,
            "drain_required": False,
            "reason": None,
        }
    if exit_path in DRAIN_REQUIRED_EXIT_PATHS:
        reason = (
            f"{accepted} accepted message(s) stay queued at the companion "
            f"after the {exit_path} exit: they must be drained (or "
            "quarantined and reported) before the case returns"
        )
    else:
        reason = (
            f"{accepted} accepted message(s) stay queued at the companion "
            f"after the {exit_path} exit, and that exit path is not known "
            "to drain them: they must be drained (or quarantined and "
            "reported) before the case returns"
        )
    return {
        "exit_path": exit_path,
        "accepted_count": accepted,
        "drain_required": True,
        "reason": reason,
    }


def drain_evidence_failure(evidence: dict | None) -> str | None:
    """Return why the recorded drain evidence does not close the case, or None.

    The evidence has to name every accepted marker and say what became
    of it: delivered by the drain, or still queued afterwards.  A marker
    that was neither delivered nor reported is traffic this run left in
    the companion's queue without saying so.  A marker that is still
    queued is accepted only when the record quarantines it: the record
    names it, and every case counts only its own run's markers, so a
    named leftover cannot be counted as a later case's backlog.
    """
    if not isinstance(evidence, dict):
        return "the case record carries no drain evidence"
    missing = [key for key in DRAIN_EVIDENCE_KEYS if key not in evidence]
    if missing:
        return f"the drain evidence is missing {', '.join(missing)}"
    accepted = set(evidence["accepted_markers"] or [])
    drained = set(evidence["drained_markers"] or [])
    remaining = set(evidence["remaining_after_drain"] or [])
    unaccounted = accepted - drained - remaining
    if unaccounted:
        return (
            f"{len(unaccounted)} accepted marker(s) were neither drained "
            "nor reported as still queued"
        )
    if remaining and not evidence["quarantined"]:
        return (
            f"{len(remaining)} accepted marker(s) were still queued at the "
            "companion after the drain and were not quarantined"
        )
    return None


def build_drain_evidence(
    exit_path: str,
    accepted_markers: list[str] | set[str],
    drained_markers: list[str] | set[str],
    remaining_markers: list[str] | set[str],
    quarantined: bool | None = None,
) -> dict:
    """Assemble the recorded evidence of one drain.

    The evidence names every marker the run accepted, which of them the
    drain delivered, and which were still queued afterwards.  Anything
    still queued is quarantined by being named here: every case counts
    only its own run's markers, so a named leftover cannot be counted
    as a later case's backlog.  ``quarantined`` says whether that
    naming happened; a leftover that was not quarantined is traffic
    this run left where a later case could still find it.
    """
    accepted = sorted(accepted_markers)
    drained = sorted(drained_markers)
    remaining = sorted(remaining_markers)
    return {
        "exit_path": exit_path,
        "accepted_markers": accepted,
        "drain_attempted": True,
        "drained_markers": drained,
        "remaining_after_drain": remaining,
        "quarantined": bool(remaining) if quarantined is None else quarantined,
        "quarantine_note": (
            "every leftover marker is named here, and every case counts "
            "only its own run's markers, so a named leftover cannot be "
            "counted as a later case's backlog"
        ),
    }


def persist_rejection_lines(
    log: str, window_start: float, window_end: float
) -> list[str]:
    """The rejected companion persist attempts inside the observed window.

    ``log`` is a ``docker logs --timestamps`` capture of the repeater
    container.  A line counts when its docker stamp falls inside the
    window and it carries the repeater's persist-rejection line with a
    lock-related reason: a rejection for any other reason is not
    contention with the store lock.  The lines are returned whole
    because they carry the rejected message's text, which is what
    attributes the rejection to one run.
    """
    lines: list[str] = []
    for line in log.splitlines():
        stamp = backlog.docker_line_time(line)
        if stamp is None or not window_start <= stamp <= window_end:
            continue
        if backlog.PERSIST_REJECT_LINE not in line:
            continue
        if not any(reason in line.lower() for reason in LOCK_REJECT_REASONS):
            continue
        lines.append(line)
    return lines


def rejection_attribution(
    rejection_lines: list[str], markers: set[str], in_flight_markers: set[str]
) -> dict:
    """Attribute the rejected persist attempts to THIS run's writes.

    "Some rejection happened in the window" is not contention evidence:
    the rejection must be the write of THIS run's message.  Two forms
    of evidence establish that, in order of strength:

    * the rejection line carries the rejected message's text, so a
      marker of this run appears in it; this names the rejected write
      outright;
    * the run's writes were in flight while the store was locked (they
      were accepted and not persisted), and the store refused a write
      inside the window without refusing a write of another run.  The
      store holds the EXCLUSIVE lock for the whole window and refuses
      EVERY write while it holds it, so a run whose writes were in
      flight in that window had its writes refused there too.

    ``in_flight_markers`` are this run's markers that were accepted and
    NOT on disk when the lock window was read.
    """
    marker_attributed: set[str] = set()
    foreign_markers: set[str] = set()
    attributed_lines: list[str] = []
    for line in rejection_lines:
        found = backlog.nonce_marker(line)
        if found is None:
            continue
        if found in markers:
            marker_attributed.add(found)
            attributed_lines.append(line)
        else:
            foreign_markers.add(found)
    in_flight = set(in_flight_markers)
    scope_attributed = bool(in_flight) and bool(rejection_lines) and not foreign_markers
    return {
        "rejections": len(rejection_lines),
        "marker_attributed_markers": sorted(marker_attributed),
        "marker_attributed_lines": attributed_lines[:5],
        "foreign_markers": sorted(foreign_markers),
        "in_flight_markers": sorted(in_flight),
        "in_flight_count": len(in_flight),
        "scope_attributed": scope_attributed,
        "attributed": bool(marker_attributed) or scope_attributed,
        "attribution_basis": (
            "marker_in_rejection_line"
            if marker_attributed
            else ("run_scoped_window" if scope_attributed else "none")
        ),
    }


def contention_premise_failure(
    attribution: dict, accepted_count: int | None
) -> str | None:
    """Return why the contention premise was not exercised, or None.

    The premise is that this run's writes contended with the store
    lock.  It is exercised only when a rejection attributable to this
    run's markers was observed while the lock held.
    """
    accepted = int(accepted_count or 0)
    if accepted <= 0:
        return (
            "the peer accepted no message while the store was locked, so "
            "the contention premise was never exercised"
        )
    if not attribution.get("attributed"):
        return (
            f"the locked store rejected {attribution.get('rejections', 0)} "
            "companion persist attempt(s) inside the lock window, but "
            "none of them is attributable to THIS run's writes: the "
            "contention premise was never exercised"
        )
    return None


def lock_child_failure(
    alive_at_accept: bool, exit_status: int | None
) -> str | None:
    """Return why the lock holder defeats the contention proof, or None.

    The lock holder process must still have been alive when the
    workload was accepted: a lock that ended early contends with
    nothing, so the case would measure an ordinary store.  Its exit
    status after the release is recorded too, because a holder that
    did not exit cleanly leaves the store lock's fate unproven.
    """
    if not alive_at_accept:
        return (
            "the SQLite lock child had already exited when the workload "
            "was accepted, so the store did not contend with it"
        )
    if exit_status is None:
        return "the SQLite lock child's exit status after the release was not observed"
    if exit_status != 0:
        return (
            f"the SQLite lock child exited with status {exit_status} after "
            "the release, so the lock's release is not proven"
        )
    return None


# ---------------------------------------------------------------------------
# Rig plumbing (the backlog matrix's helpers, reused where possible)
# ---------------------------------------------------------------------------
class OrderingMatrix:
    def __init__(self, evidence_dir: Path, profile: str) -> None:
        self.dir = evidence_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        # The evidence holds this run's measurements and lives outside Git
        # by repo policy: it must not be readable by another user.  The
        # mode is set on the directory itself, because the umask only
        # covers files created AFTER it is set.
        self.dir.chmod(0o700)
        self.profile = profile
        self.results: list[dict] = []

    def write(self, name: str, payload: dict) -> None:
        payload.setdefault("label", "protocol-simulated")
        payload.setdefault("generated_at", utcnow())
        path = self.dir / f"{name}.json"
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        self.results.append(
            {
                "case": name,
                "status": "PASS" if payload.get("pass") else "FAIL",
                "evidence": str(path),
            }
        )

    def not_run(self, name: str, reason: str, extra: dict | None = None) -> None:
        payload = {"case": name, "pass": False, "status": "NOT RUN", "reason": reason}
        payload.update(extra or {})
        self.write(name, payload)
        self.results[-1]["status"] = "NOT RUN"

    # small wrappers over the backlog matrix plumbing ---------------------
    def preconditions(self, note: str) -> dict:
        return backlog.Matrix(self.dir, self.profile).preconditions(note)

    def wait_for(self, predicate, timeout: float, interval: float = 1.0) -> bool:
        return backlog.Matrix(self.dir, self.profile).wait_for(
            predicate, timeout, interval
        )

    def peer_send(self, count: int, prefix: str, settle: float = 3.0) -> dict:
        return backlog.peer_send(self.profile, count, prefix, settle=settle)

    def medre_events(self, needle: str, only: set[str] | None = None) -> list[dict]:
        return backlog.Matrix(self.dir, self.profile).medre_events(needle, only)

    def repeater_queue(self, needle: str) -> tuple[list[dict], dict]:
        return backlog.Matrix(self.dir, self.profile).repeater_queue(REPEATER_A, needle)

    def repeater_log(self) -> str:
        return backlog.container_logs(REPEATER_A)

    def markers_from_store(self, needle: str, mine: set[str]) -> list[str]:
        """The run's markers at MEDRE, in MEDRE's store order (arrival order).

        ONE store query filtered by ONE needle: the two sub-batches of a
        case (``p4o1a``/``p4o1b``) share the ``p4o1`` marker family, so a
        single query returns the interleaved arrival order.  Two separate
        per-prefix queries would lose that order.  The backlog cases
        already use MEDRE's store order as the arrival order (c3's
        ``arrival_order_indices``).  Only this run's markers are returned.
        """
        events = self.medre_events(needle, only=mine)
        return [
            marker
            for marker in (
                backlog.nonce_marker(json.dumps(event, sort_keys=True))
                for event in events
            )
            if marker is not None and marker in mine
        ]

    def persisted_markers(self, mine: set[str]) -> tuple[int, list[str]]:
        rows, state = self.repeater_queue("")
        count, markers = backlog.count_nonce_rows(rows, only=mine)
        return count, markers

    def persisted_exactly(self, mine: set[str], count: int) -> bool:
        rows, markers = self.persisted_markers(mine)
        return rows == count == len(mine) and set(markers) == mine

    def rowid_watermark(self, snapshot: dict) -> int | None:
        """The companion store's insert watermark from one snapshot."""
        value = snapshot.get("companion_message_rowid_watermark")
        return int(value) if isinstance(value, int) else None

    def persist_rejections_in_window(
        self, window_start: float, window_end: float
    ) -> dict:
        """The persist attempts the locked store rejected in the window.

        The pinned repeater's sqlite handler logs one error per rejected
        companion write attempt, so the count inside the observed lock
        window is the direct evidence that the batch's persistence
        actually contended with the lock (and that the lock covered the
        retry budget the premise relies on).
        """
        evidence = backlog.lock_window_contention(
            backlog.container_logs(REPEATER_A, timestamps=True),
            window_start,
            window_end,
        )
        return {
            "persist_rejections": evidence["persist_rejections"],
            "persist_first_at": evidence["persist_first_at"],
            "persist_last_at": evidence["persist_last_at"],
        }

    def drain_accepted_traffic(
        self, needle: str, markers: set[str], exit_path: str
    ) -> dict:
        """Drain the traffic this run accepted so a later case is not polluted.

        The decision (which exits need a drain, and what the record has
        to contain) is the pure helper above; this is the rig action.  A
        drain attaches the client, waits for the accepted markers to be
        delivered, and reads the queue again, so the record states what
        is still queued instead of leaving the leftovers in silence.
        """
        requirement = exit_drain_requirement(exit_path, len(markers))
        evidence = build_drain_evidence(exit_path, markers, [], markers)
        evidence["drain_attempted"] = False
        if not requirement["drain_required"]:
            return evidence
        evidence["drain_attempted"] = True
        try:
            self.start_medre()
            self.wait_for(
                lambda: len(set(self.markers_from_store(needle, markers)))
                >= len(markers),
                timeout=120,
                interval=3.0,
            )
            delivered = set(self.markers_from_store(needle, markers))
            # Anything not delivered is still queued at the companion:
            # the drain cannot reach a message the store never persisted
            # and the client never served, so the record names it.
            remaining = sorted(set(markers) - delivered)
            evidence = build_drain_evidence(
                exit_path, markers, delivered, remaining
            )
        except Exception as exc:
            evidence["drain_error"] = f"{type(exc).__name__}: {exc}"
        return evidence

    def exit_with_drain(
        self,
        name: str,
        reason: str,
        exit_path: str,
        needle: str,
        markers: set[str],
        extra: dict | None = None,
    ) -> None:
        """Leave a case after traffic was accepted, without polluting the rig.

        The drain runs first, so the accepted messages do not stay
        queued for the next case to count, and its evidence goes into
        the record: which markers were accepted, which the drain
        delivered, and which stayed queued (quarantined and named).
        """
        evidence = self.drain_accepted_traffic(needle, markers, exit_path)
        failure = drain_evidence_failure(evidence)
        payload = dict(extra or {})
        payload["drain_evidence"] = evidence
        if failure:
            payload["drain_failure"] = failure
            reason = f"{reason}; {failure}"
        self.not_run(name, reason, payload)

    def stop_medre(self) -> None:
        backlog.checked_docker("stop", MEDRE_BRIDGE)

    def start_medre(self) -> None:
        backlog.checked_docker("start", MEDRE_BRIDGE)
        self.wait_for(lambda: backlog.container_running(MEDRE_BRIDGE), 90)

    # -- cases -----------------------------------------------------------
    def case_o1(self, older: int = 5, newer: int = 5) -> None:
        """OLDER persisted block first, NEWER memory block second.

        The NEWER block is held in memory BY CONSTRUCTION: the store lock
        (the derived lock budget) outlasts the repeater's whole
        persist-retry budget (a
        failed persist is retried every 1 s until 60 s after its first
        failure, then never again), so every retry of the NEWER block
        lands while the lock still holds and nothing persists the block
        afterwards.  The premise is strict - both pre-drain persisted
        counts must be 0 - and a NEWER row on disk after the drain is a
        FAIL: a retry would have landed during the drain itself.
        """
        name = "o1-older-persisted-newer-memory"
        old_prefix, new_prefix = "p4o1a", "p4o1b"
        restore_bridge = False
        lock_proc = None
        try:
            if not backlog.container_running(MEDRE_BRIDGE):
                self.not_run(name, "the MEDRE bridge container is not running")
                return
            restore_bridge = True
            self.stop_medre()
            pre = self.preconditions(
                "MEDRE stopped; the OLDER batch is persisted with no client "
                "attached before the NEWER batch arrives"
            )
            if not pre["medre_stopped"] or not pre["companion_a_client_free"]:
                self.not_run(
                    name,
                    "MEDRE did not stop cleanly, so no persisted backlog could form",
                    {"preconditions": pre},
                )
                return
            old_send = self.peer_send(older, old_prefix, settle=5.0)
            old_markers_sent = backlog.sent_markers(old_send)
            if not self.wait_for(
                lambda: self.persisted_exactly(old_markers_sent, older), 60
            ):
                # The OLDER batch was accepted, so it stays queued at the
                # companion: drain it before the case returns, or the next
                # case would count it as its own backlog.
                self.exit_with_drain(
                    name,
                    "the OLDER batch never became fully persisted at the companion",
                    "accepted_not_persisted",
                    "p4o1",
                    old_markers_sent,
                    {"preconditions": pre},
                )
                return
            # Lock the store so the NEWER batch cannot be persisted and
            # stays in the in-memory queue.  The duration is derived from
            # the repeater's persist-retry budget
            # (repeater/companion/frame_server.py): a failed persist is
            # retried every _PERSIST_RETRY_INTERVAL_S (1 s) until
            # _PERSIST_RETRY_DEADLINE_S (60 s) after its first failure,
            # and after that deadline nothing persists the message again.
            # Verify the send left enough lock time for every retry.
            lock_started = time.monotonic()
            lock_started_wall = time.time()
            lock_proc = backlog.hold_exclusive_lock(MEMORY_LOCK_SECONDS)
            if lock_proc is None:
                # The OLDER batch was accepted and is queued at the
                # companion: drain it so the next case does not count it.
                self.exit_with_drain(
                    name,
                    "the repeater's SQLite store could not be locked",
                    "lock_unavailable",
                    "p4o1",
                    old_markers_sent,
                    {"preconditions": pre},
                )
                return
            new_send = self.peer_send(newer, new_prefix, settle=3.0)
            new_markers_sent = backlog.sent_markers(new_send)
            send_elapsed_s = time.monotonic() - lock_started
            rows_while_locked, snap_while_locked = self.repeater_queue(new_prefix)
            persisted_while_locked, _ = backlog.count_nonce_rows(
                rows_while_locked, only=new_markers_sent
            )
            try:
                lock_proc.wait(timeout=MEMORY_LOCK_SECONDS + 5)
            except subprocess.TimeoutExpired:
                lock_proc.kill()
                lock_proc.wait()
                raise
            lock_proc = None
            lock_hold_seconds = round(time.monotonic() - lock_started, 3)
            if send_elapsed_s > MEMORY_SEND_BUDGET_S:
                # Both batches were accepted and are queued at the
                # companion: drain them before the case returns, or the
                # next case would count them as its own backlog.
                self.exit_with_drain(
                    name,
                    "the send left insufficient lock time to exhaust persist retries",
                    "timing_invalid",
                    "p4o1",
                    old_markers_sent | new_markers_sent,
                )
                return
            # The observed operation evidence: the persist attempts the
            # locked store rejected inside the lock window, with their
            # timestamps. This is what ties the memory-only premise to
            # the store's actual behaviour instead of to arithmetic.
            lock_released_wall = time.time()
            rejections = self.persist_rejections_in_window(
                lock_started_wall, lock_released_wall
            )
            # The strict merge premise, read BEFORE the drain: with the
            # lock outlasting the retry budget, BOTH counts must be 0 -
            # a row here means some of the NEWER block reached the disk.
            rows_before_drain, snap_before_drain = self.repeater_queue(new_prefix)
            newer_persisted_before_drain, _ = backlog.count_nonce_rows(
                rows_before_drain, only=new_markers_sent
            )
            watermark_while_locked = self.rowid_watermark(snap_while_locked)
            watermark_before_drain = self.rowid_watermark(snap_before_drain)
            premise_failure = merge_premise_reason(
                persisted_while_locked, newer_persisted_before_drain
            ) or no_persist_rejection_failure(
                rejections["persist_rejections"], new_send.get("accepted_count")
            )
            mine = old_markers_sent | new_markers_sent
            drain_started = time.monotonic()
            self.start_medre()
            self.wait_for(
                lambda: len(set(self.markers_from_store("p4o1", mine)))
                >= older + newer,
                timeout=180,
                interval=3.0,
            )
            drain_seconds = round(time.monotonic() - drain_started, 3)
            markers = self.markers_from_store("p4o1", mine)
            verdict = merged_block_verdict(markers, ["o1a", "o1b"])
            remaining_rows, _ = self.repeater_queue("")
            remaining_count, remaining_markers = backlog.count_nonce_rows(
                remaining_rows, only=mine
            )
            # Read AFTER the drain has completed, BEFORE the record is
            # written: the NEWER block was in memory before the drain and
            # was delivered, so a row on disk here means a persist retry
            # landed during the drain. The row-id watermark also catches
            # a retry whose row the drain already consumed and deleted.
            rows_after_drain, snap_after_drain = self.repeater_queue(new_prefix)
            newer_persisted_after_drain, _ = backlog.count_nonce_rows(
                rows_after_drain, only=new_markers_sent
            )
            watermark_after_drain = self.rowid_watermark(snap_after_drain)
            failures: list[str] = []
            if not old_send.get("accepted_count") or not new_send.get("accepted_count"):
                failures.append("the peer did not accept both batches")
            if verdict["distinct"] != older + newer:
                failures.append(
                    f"MEDRE recorded {verdict['distinct']} distinct markers, "
                    f"expected {older + newer}"
                )
            if verdict["duplicate_arrivals"]:
                failures.append(f"{verdict['duplicate_arrivals']} duplicate arrivals")
            if verdict["cross_block_violations"]:
                failures.append(
                    f"{verdict['message_overtakes']} NEWER message(s) overtook "
                    f"an OLDER persisted message, in "
                    f"{verdict['cross_block_pair_violations']} broken block pair(s)"
                )
            if verdict["within_block_violations"]:
                failures.append(
                    f"within-block order broken: {verdict['within_block_violations']}"
                )
            if remaining_count:
                failures.append(
                    f"{remaining_count} marker(s) remained persisted after the drain"
                )
            late_insert = late_insert_failure(
                watermark_before_drain, watermark_after_drain
            )
            if late_insert:
                failures.append(late_insert)
            if newer_persisted_after_drain:
                failures.append(
                    f"{newer_persisted_after_drain} NEWER row(s) were persisted "
                    "during the drain: a persist retry landed after the lock "
                    "lifted, so the NEWER block was not in memory only"
                )
            if premise_failure:
                # The premise failed AFTER the drain ran, so no rows are
                # left behind; the case is NOT RUN with the pre-drain
                # counts in the record.
                self.not_run(
                    name,
                    premise_failure,
                    {
                        "newer_persisted_while_store_locked": persisted_while_locked,
                        "newer_persisted_before_drain": newer_persisted_before_drain,
                        "newer_persisted_after_drain": newer_persisted_after_drain,
                        # The drain ran before this exit, so the accepted
                        # traffic is not left queued for the next case.
                        "drain_evidence": build_drain_evidence(
                            "premise_failure", mine, markers, remaining_markers
                        ),
                        "preconditions": pre,
                    },
                )
                return
            self.write(
                name,
                {
                    "case": name,
                    "pass": not failures,
                    "failures": failures,
                    "preconditions": pre,
                    "older_requested": older,
                    "older_accepted": old_send.get("accepted_count"),
                    "newer_requested": newer,
                    "newer_accepted": new_send.get("accepted_count"),
                    "newer_persisted_while_store_locked": persisted_while_locked,
                    "newer_persisted_before_drain": newer_persisted_before_drain,
                    "newer_persisted_after_drain": newer_persisted_after_drain,
                    "store_tiers_through_drain": {
                        "older": "persisted",
                        "newer": "memory",
                        "evidence": (
                            "the OLDER block was fully persisted before the "
                            "lock (waited-for row count), the NEWER block had "
                            "zero rows at every pre-drain read and the store's "
                            "row-id watermark did not advance during the drain, "
                            "so every NEWER delivery during the drain was "
                            "served from memory and every OLDER delivery from "
                            "the persisted queue"
                        ),
                    },
                    "newer_rowid_watermark": {
                        "while_locked": watermark_while_locked,
                        "before_drain": watermark_before_drain,
                        "after_drain": watermark_after_drain,
                    },
                    "newer_persist_rejections_while_locked": rejections,
                    "lock_hold_seconds": lock_hold_seconds,
                    "locked_send_seconds": send_elapsed_s,
                    "drain_seconds": drain_seconds,
                    "block_verdict": verdict,
                    "remaining_persisted": remaining_markers,
                    "ordering_promise": (
                        "sync serves the lowest outstanding arrival number "
                        "across the in-memory and the SQLite queue; the NEWER "
                        "block is held in memory by construction (the store "
                        "lock outlasts the whole persist-retry budget, the "
                        "locked store rejected the block's persist attempts, "
                        "and no row was inserted after the pre-drain "
                        "snapshot), so the OLDER persisted block must arrive "
                        "entirely before the NEWER in-memory block"
                    ),
                    "older_send": old_send,
                    "newer_send": new_send,
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.not_run(name, f"{type(exc).__name__}: {exc}")
        finally:
            if lock_proc is not None:
                try:
                    backlog.release_lock(lock_proc, MEMORY_LOCK_SECONDS + 5)
                except Exception as exc:
                    self.not_run(name, f"could not release store lock: {exc}")
            if restore_bridge and not backlog.container_running(MEDRE_BRIDGE):
                try:
                    self.start_medre()
                except (RuntimeError, subprocess.SubprocessError) as exc:
                    self.not_run(name, f"could not restore the MEDRE bridge: {exc}")

    def case_o4(self, older: int = 5, newer: int = 5) -> None:
        """OLDER in-memory block first, NEWER persisted block second.

        The mirror of o1: the OLDER block is held in memory BY
        CONSTRUCTION - it arrives while the store is locked for the
        derived lock budget,
        past the repeater's whole persist-retry budget (a failed persist
        is retried every 1 s until 60 s after its first failure, then
        never again), so every retry lands while the lock holds and
        nothing persists the block afterwards.  The NEWER block then
        arrives with the store writable and is fully persisted before
        the drain.  The premise is strict - all three OLDER persisted
        counts must be 0 and the NEWER persisted count must equal the
        accepted send - and an OLDER row on disk after the drain is a
        FAIL: the OLDER block would not have been memory-only, so the
        case would have proved single-store order, not the merge.
        """
        name = "o4-older-memory-newer-persisted"
        old_prefix, new_prefix = "p4o4a", "p4o4b"
        restore_bridge = False
        lock_proc = None
        try:
            if not backlog.container_running(MEDRE_BRIDGE):
                self.not_run(name, "the MEDRE bridge container is not running")
                return
            restore_bridge = True
            self.stop_medre()
            pre = self.preconditions(
                "MEDRE stopped; the OLDER batch arrives under the store "
                "lock with no client attached and stays in memory; the "
                "NEWER batch is persisted with no client attached before "
                "the drain"
            )
            if not pre["medre_stopped"] or not pre["companion_a_client_free"]:
                self.not_run(
                    name,
                    "MEDRE did not stop cleanly, so no in-memory block could form",
                    {"preconditions": pre},
                )
                return
            # Lock the store so the OLDER batch cannot be persisted and
            # stays in the in-memory queue.  The duration is derived from
            # the repeater's persist-retry budget
            # (repeater/companion/frame_server.py): a failed persist is
            # retried every _PERSIST_RETRY_INTERVAL_S (1 s) until
            # _PERSIST_RETRY_DEADLINE_S (60 s) after its first failure,
            # and after that deadline nothing persists the message again.
            # Verify the send left enough lock time for every retry.
            lock_started = time.monotonic()
            lock_started_wall = time.time()
            lock_proc = backlog.hold_exclusive_lock(MEMORY_LOCK_SECONDS)
            if lock_proc is None:
                self.not_run(
                    name,
                    "the repeater's SQLite store could not be locked",
                    {"preconditions": pre},
                )
                return
            old_send = self.peer_send(older, old_prefix, settle=5.0)
            old_markers_sent = backlog.sent_markers(old_send)
            send_elapsed_s = time.monotonic() - lock_started
            rows_while_locked, snap_while_locked = self.repeater_queue(old_prefix)
            older_persisted_while_store_locked, _ = backlog.count_nonce_rows(
                rows_while_locked, only=old_markers_sent
            )
            try:
                lock_proc.wait(timeout=MEMORY_LOCK_SECONDS + 5)
            except subprocess.TimeoutExpired:
                lock_proc.kill()
                lock_proc.wait()
                raise
            lock_proc = None
            lock_hold_seconds = round(time.monotonic() - lock_started, 3)
            if send_elapsed_s > MEMORY_SEND_BUDGET_S:
                # The OLDER batch was accepted and is queued at the
                # companion: drain it before the case returns, or the
                # next case would count it as its own backlog.
                self.exit_with_drain(
                    name,
                    "the send left insufficient lock time to exhaust persist retries",
                    "timing_invalid",
                    "p4o4",
                    old_markers_sent,
                )
                return
            # The observed operation evidence: the persist attempts the
            # locked store rejected inside the lock window, with their
            # timestamps. This is what ties the memory-only premise to
            # the store's actual behaviour instead of to arithmetic.
            lock_released_wall = time.time()
            rejections = self.persist_rejections_in_window(
                lock_started_wall, lock_released_wall
            )
            # A retry that somehow outlived the budget would land and be
            # counted within these seconds: after the lift, nothing may
            # persist any part of the OLDER block.
            time.sleep(3)
            rows_after_unlock, snap_after_unlock = self.repeater_queue(old_prefix)
            older_persisted_after_unlock, _ = backlog.count_nonce_rows(
                rows_after_unlock, only=old_markers_sent
            )
            # No client is attached and the store is writable, so the
            # NEWER block is normally on disk within about a second of
            # its arrival; both counts are read from the store BEFORE
            # the drain.
            new_send = self.peer_send(newer, new_prefix, settle=5.0)
            new_markers_sent = backlog.sent_markers(new_send)
            rows_older_before_drain, snap_before_drain = self.repeater_queue("")
            older_persisted_before_drain, _ = backlog.count_nonce_rows(
                rows_older_before_drain, only=old_markers_sent
            )
            rows_newer_before_drain = rows_older_before_drain
            newer_persisted_before_drain, newer_markers_before_drain = (
                backlog.count_nonce_rows(rows_newer_before_drain, only=new_markers_sent)
            )
            watermark_while_locked = self.rowid_watermark(snap_while_locked)
            watermark_before_drain = self.rowid_watermark(snap_before_drain)
            premise_failure = memory_block_premise_reason(
                older_persisted_while_store_locked,
                older_persisted_after_unlock,
                older_persisted_before_drain,
                newer_persisted_before_drain,
                new_send.get("accepted_count"),
            ) or no_persist_rejection_failure(
                rejections["persist_rejections"], old_send.get("accepted_count")
            )
            if set(newer_markers_before_drain) != new_markers_sent:
                premise_failure = (
                    premise_failure
                    or "the exact newer marker set was not persisted before drain"
                )
            mine = old_markers_sent | new_markers_sent
            drain_started = time.monotonic()
            self.start_medre()
            self.wait_for(
                lambda: len(set(self.markers_from_store("p4o4", mine)))
                >= older + newer,
                timeout=180,
                interval=3.0,
            )
            drain_seconds = round(time.monotonic() - drain_started, 3)
            markers = self.markers_from_store("p4o4", mine)
            verdict = merged_block_verdict(markers, ["o4a", "o4b"])
            remaining_rows, _ = self.repeater_queue("")
            remaining_count, remaining_markers = backlog.count_nonce_rows(
                remaining_rows, only=mine
            )
            # Read AFTER the drain has completed, BEFORE the record is
            # written: the OLDER block was in memory before the drain and
            # was delivered, so a row on disk here means part of the
            # OLDER block reached the store at some point - single-store
            # order, not the merge the case proves. The row-id watermark
            # also catches a retry whose row the drain already consumed
            # and deleted.
            rows_after_drain, snap_after_drain = self.repeater_queue(old_prefix)
            older_persisted_after_drain, _ = backlog.count_nonce_rows(
                rows_after_drain, only=old_markers_sent
            )
            watermark_after_drain = self.rowid_watermark(snap_after_drain)
            failures: list[str] = []
            if not old_send.get("accepted_count") or not new_send.get("accepted_count"):
                failures.append("the peer did not accept both batches")
            if verdict["distinct"] != older + newer:
                failures.append(
                    f"MEDRE recorded {verdict['distinct']} distinct markers, "
                    f"expected {older + newer}"
                )
            if verdict["duplicate_arrivals"]:
                failures.append(f"{verdict['duplicate_arrivals']} duplicate arrivals")
            if verdict["cross_block_violations"]:
                failures.append(
                    f"{verdict['message_overtakes']} NEWER persisted message(s) "
                    "overtook an OLDER in-memory message"
                )
            if verdict["within_block_violations"]:
                failures.append(
                    f"within-block order broken: {verdict['within_block_violations']}"
                )
            if remaining_count:
                failures.append(
                    f"{remaining_count} marker(s) remained persisted after the drain"
                )
            late_insert = late_insert_failure(
                watermark_before_drain, watermark_after_drain
            )
            if late_insert:
                failures.append(late_insert)
            if older_persisted_after_drain:
                failures.append(
                    f"{older_persisted_after_drain} OLDER row(s) were on disk "
                    "after the drain: the OLDER block was not in memory only, "
                    "so the case proved single-store order, not the merge"
                )
            if premise_failure:
                # The premise failed AFTER the drain ran, so no rows are
                # left behind; the case is NOT RUN with the counts in the
                # record.
                self.not_run(
                    name,
                    premise_failure,
                    {
                        "older_persisted_while_store_locked": (
                            older_persisted_while_store_locked
                        ),
                        "older_persisted_after_unlock": older_persisted_after_unlock,
                        "older_persisted_before_drain": older_persisted_before_drain,
                        "newer_persisted_before_drain": newer_persisted_before_drain,
                        # The drain ran before this exit, so the accepted
                        # traffic is not left queued for the next case.
                        "drain_evidence": build_drain_evidence(
                            "premise_failure", mine, markers, remaining_markers
                        ),
                        "preconditions": pre,
                    },
                )
                return
            self.write(
                name,
                {
                    "case": name,
                    "pass": not failures,
                    "failures": failures,
                    "preconditions": pre,
                    "older_requested": older,
                    "older_accepted": old_send.get("accepted_count"),
                    "newer_requested": newer,
                    "newer_accepted": new_send.get("accepted_count"),
                    "older_persisted_while_store_locked": (
                        older_persisted_while_store_locked
                    ),
                    "older_persisted_after_unlock": older_persisted_after_unlock,
                    "older_persisted_before_drain": older_persisted_before_drain,
                    "newer_persisted_before_drain": newer_persisted_before_drain,
                    "older_persisted_after_drain": older_persisted_after_drain,
                    "store_tiers_through_drain": {
                        "older": "memory",
                        "newer": "persisted",
                        "evidence": (
                            "the OLDER block had zero rows at every pre-drain "
                            "read and the store's row-id watermark did not "
                            "advance during the drain, so every OLDER delivery "
                            "during the drain was served from memory; the "
                            "NEWER block was fully persisted before the drain "
                            "(row count equals the accepted send), so every "
                            "NEWER delivery came from the persisted queue"
                        ),
                    },
                    "older_rowid_watermark": {
                        "while_locked": watermark_while_locked,
                        "after_unlock": self.rowid_watermark(snap_after_unlock),
                        "before_drain": watermark_before_drain,
                        "after_drain": watermark_after_drain,
                    },
                    "older_persist_rejections_while_locked": rejections,
                    "lock_hold_seconds": lock_hold_seconds,
                    "locked_send_seconds": send_elapsed_s,
                    "drain_seconds": drain_seconds,
                    "block_verdict": verdict,
                    "remaining_persisted": remaining_markers,
                    "ordering_promise": (
                        "sync serves the lowest outstanding arrival number "
                        "across the in-memory and the SQLite queue; the OLDER "
                        "block is held in memory by construction (the store "
                        "lock outlasts the whole persist-retry budget, the "
                        "locked store rejected the block's persist attempts, "
                        "and no row was inserted after the pre-drain "
                        "snapshot), so the OLDER in-memory block must arrive "
                        "entirely before the NEWER persisted block"
                    ),
                    "older_send": old_send,
                    "newer_send": new_send,
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.not_run(name, f"{type(exc).__name__}: {exc}")
        finally:
            if lock_proc is not None:
                try:
                    backlog.release_lock(lock_proc, MEMORY_LOCK_SECONDS + 5)
                except Exception as exc:
                    self.not_run(name, f"could not release store lock: {exc}")
            if restore_bridge and not backlog.container_running(MEDRE_BRIDGE):
                try:
                    self.start_medre()
                except (RuntimeError, subprocess.SubprocessError) as exc:
                    self.not_run(name, f"could not restore the MEDRE bridge: {exc}")

    def case_o2(self, backlog_count: int = 5) -> None:
        """Backlog first, then one live message - whichever store it is in.

        After a repeater restart with a persisted backlog, a live message
        that arrives afterwards is delivered exactly once, after the
        whole backlog, in arrival order, WHICHEVER STORE it is in when
        the drain begins.  No store lock and no premise: the repeater
        persists a live message within about a second of its arrival, so
        where the row sat is recorded (``live_persisted_before_drain``,
        expected 1) and the claim is stated to hold either way.
        """
        name = "o2-restart-backlog-then-live"
        back_prefix, live_prefix = "p4o2a", "p4o2b"
        restore_bridge = False
        try:
            if not backlog.container_running(MEDRE_BRIDGE):
                self.not_run(name, "the MEDRE bridge container is not running")
                return
            restore_bridge = True
            self.stop_medre()
            pre = self.preconditions(
                "MEDRE stopped; the backlog is persisted, then the repeater "
                "restarts before the live message arrives"
            )
            if not pre["medre_stopped"] or not pre["companion_a_client_free"]:
                self.not_run(
                    name,
                    "MEDRE did not stop cleanly, so no persisted backlog could form",
                    {"preconditions": pre},
                )
                return
            back_send = self.peer_send(backlog_count, back_prefix, settle=5.0)
            back_markers_sent = backlog.sent_markers(back_send)
            if not self.wait_for(
                lambda: self.persisted_exactly(back_markers_sent, backlog_count),
                60,
            ):
                # The backlog was accepted and is queued at the
                # companion: drain it so the next case does not count it.
                self.exit_with_drain(
                    name,
                    "the backlog never became fully persisted at the companion",
                    "accepted_not_persisted",
                    "p4o2",
                    back_markers_sent,
                    {"preconditions": pre},
                )
                return
            backlog.restart_repeater(REPEATER_A)
            time.sleep(3)
            rows_after_restart, _ = self.repeater_queue(back_prefix)
            persisted_after_restart, restart_markers = backlog.count_nonce_rows(
                rows_after_restart, only=back_markers_sent
            )
            live_send = self.peer_send(1, live_prefix, settle=3.0)
            live_markers_sent = backlog.sent_markers(live_send)
            # Information only (expected 1): the repeater persists the
            # live message within about a second of the send, so the row
            # is normally on disk before the drain.  The claim holds
            # whichever store the message is in when the drain begins.
            rows_live_before_drain, _ = self.repeater_queue(live_prefix)
            live_persisted_before_drain, _ = backlog.count_nonce_rows(
                rows_live_before_drain, only=live_markers_sent
            )
            mine = back_markers_sent | live_markers_sent
            drain_started = time.monotonic()
            self.start_medre()
            self.wait_for(
                lambda: len(set(self.markers_from_store("p4o2", mine)))
                >= backlog_count + 1,
                timeout=180,
                interval=3.0,
            )
            drain_seconds = round(time.monotonic() - drain_started, 3)
            markers = self.markers_from_store("p4o2", mine)
            verdict = merged_block_verdict(markers, ["o2a", "o2b"])
            remaining_rows, _ = self.repeater_queue("")
            remaining_count, remaining_markers = backlog.count_nonce_rows(
                remaining_rows, only=mine
            )
            failures: list[str] = []
            if not back_send.get("accepted_count") or not live_send.get(
                "accepted_count"
            ):
                failures.append(
                    "the peer did not accept the backlog and the live message"
                )
            if (
                persisted_after_restart != len(back_markers_sent)
                or set(restart_markers) != back_markers_sent
            ):
                failures.append(
                    f"the persisted backlog changed across the restart: "
                    f"{persisted_after_restart} of {len(back_markers_sent)} "
                    "survived"
                )
            if verdict["distinct"] != backlog_count + 1:
                failures.append(
                    f"MEDRE recorded {verdict['distinct']} distinct markers, "
                    f"expected {backlog_count + 1}"
                )
            if verdict["duplicate_arrivals"]:
                failures.append(f"{verdict['duplicate_arrivals']} duplicate arrivals")
            if verdict["cross_block_violations"]:
                failures.append("the live message overtook the persisted backlog")
            if verdict["within_block_violations"]:
                failures.append(
                    f"within-block order broken: {verdict['within_block_violations']}"
                )
            if remaining_count:
                failures.append(
                    f"{remaining_count} marker(s) remained persisted after the drain"
                )
            self.write(
                name,
                {
                    "case": name,
                    "pass": not failures,
                    "failures": failures,
                    "preconditions": pre,
                    "backlog_requested": backlog_count,
                    "backlog_accepted": back_send.get("accepted_count"),
                    "backlog_persisted_before_restart": len(back_markers_sent),
                    "backlog_persisted_after_restart": persisted_after_restart,
                    "live_accepted": live_send.get("accepted_count"),
                    "live_persisted_before_drain": live_persisted_before_drain,
                    "drain_seconds": drain_seconds,
                    "block_verdict": verdict,
                    "remaining_persisted": remaining_markers,
                    "ordering_promise": (
                        "after a repeater restart with a persisted backlog, a "
                        "live message that arrives afterwards is delivered "
                        "exactly once, after the whole backlog, in arrival "
                        "order, whichever store it is in when the drain begins"
                    ),
                    "backlog_send": back_send,
                    "live_send": live_send,
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.not_run(name, f"{type(exc).__name__}: {exc}")
        finally:
            if restore_bridge and not backlog.container_running(MEDRE_BRIDGE):
                try:
                    self.start_medre()
                except (RuntimeError, subprocess.SubprocessError) as exc:
                    self.not_run(name, f"could not restore the MEDRE bridge: {exc}")

    def case_o3(self, count: int = 8, lock_seconds: int = 40) -> None:
        name = "o3-store-locked-memory-served"
        prefix = "p4o3"
        lock_proc = None
        try:
            if not backlog.container_running(MEDRE_BRIDGE):
                self.not_run(name, "the MEDRE bridge container is not running")
                return
            pre = self.preconditions(
                "MEDRE stays attached to companion A while the store is locked"
            )
            warnings_before = self.repeater_log().count(FALLBACK_WARNING)
            lock_started = time.monotonic()
            lock_started_wall = time.time()
            lock_proc = backlog.hold_exclusive_lock(lock_seconds, release_on_close=True)
            if lock_proc is None:
                self.not_run(name, "the repeater's SQLite store could not be locked")
                return
            send = self.peer_send(count, prefix, settle=3.0)
            mine = backlog.sent_markers(send)
            # The lock holder must still have been alive when the
            # workload was accepted: a lock that ended early contends
            # with nothing, so the case would measure an ordinary store.
            alive_at_accept = lock_proc.poll() is None
            # Serve what can be served WHILE the store is still locked.
            during_lock = self.markers_from_store(prefix, mine)
            served_while_locked = len(during_lock) if alive_at_accept else 0
            rows_while_locked, _ = self.repeater_queue(prefix)
            persisted_while_locked, persisted_markers_while_locked = (
                backlog.count_nonce_rows(rows_while_locked, only=mine)
            )
            # The run's writes that were in flight while the lock held:
            # accepted by the companion and not on disk, so the store's
            # refusal inside the window was one of these writes.
            in_flight_markers = set(mine) - set(persisted_markers_while_locked)
            if lock_proc.poll() is not None:
                served_while_locked = 0
            assert lock_proc.stdin is not None
            lock_proc.stdin.close()
            try:
                lock_exit_status = lock_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                lock_proc.kill()
                lock_proc.wait()
                raise
            lock_proc = None
            lock_hold_seconds = time.monotonic() - lock_started
            lock_released_wall = time.time()
            # The contention evidence: the persist attempts the locked
            # store rejected inside the lock window, attributed to THIS
            # run's markers.  "Some rejection happened" is not enough:
            # the rejection must be this run's write that the lock
            # turned away, or the premise was never exercised.
            rejection_lines = persist_rejection_lines(
                backlog.container_logs(REPEATER_A, timestamps=True),
                lock_started_wall,
                lock_released_wall,
            )
            attribution = rejection_attribution(
                rejection_lines, mine, in_flight_markers
            )
            # After the lock lifts: nothing new may appear and nothing may
            # duplicate; everything accepted must have been delivered or
            # must still be preserved at the companion.
            time.sleep(5)
            markers = self.markers_from_store(prefix, mine)
            report = backlog.ordering_report(markers)
            rows_after, _ = self.repeater_queue(prefix)
            persisted_after, _ = backlog.count_nonce_rows(rows_after, only=mine)
            warnings_after = self.repeater_log().count(FALLBACK_WARNING)
            warning_lines = [
                line.strip()
                for line in self.repeater_log().splitlines()
                if FALLBACK_WARNING in line
            ][-3:]
            warning_delta = warnings_after - warnings_before
            failures: list[str] = []
            if not send.get("accepted_count"):
                failures.append(
                    "the peer sent no accepted message while the store was locked"
                )
            lock_failure = lock_child_failure(alive_at_accept, lock_exit_status)
            if lock_failure:
                failures.append(lock_failure)
            premise_failure = contention_premise_failure(
                attribution, send.get("accepted_count")
            )
            if premise_failure:
                failures.append(premise_failure)
            if persisted_while_locked:
                failures.append(
                    "the workload was persisted during the claimed write lock"
                )
            if served_while_locked == 0:
                failures.append(
                    "nothing was served from memory while the store was locked"
                )
            if warning_delta:
                failures.append(
                    f"the readable WAL store triggered {warning_delta} "
                    "unreadable-store warnings"
                )
            if report["duplicate_arrivals"]:
                failures.append(
                    f"{report['duplicate_arrivals']} duplicate arrivals across the lock"
                )
            accepted = int(send.get("accepted_count") or 0)
            if report["distinct"] != accepted:
                failures.append(
                    f"MEDRE recorded {report['distinct']} of {accepted} accepted "
                    "messages after the lock lifted"
                )
            delivered_or_preserved = report["distinct"] + persisted_after
            if delivered_or_preserved != accepted:
                failures.append(
                    f"{report['distinct']} delivered + {persisted_after} preserved != "
                    f"{accepted} accepted messages"
                )
            if report["out_of_order_arrivals"]:
                failures.append(
                    f"{report['out_of_order_arrivals']} arrivals were out of order"
                )
            self.write(
                name,
                {
                    "case": name,
                    "pass": not failures,
                    "failures": failures,
                    "preconditions": pre,
                    "requested_messages": count,
                    "peer_accepted_sends": send.get("accepted_count"),
                    "served_while_store_locked": served_while_locked,
                    "persisted_while_store_locked": persisted_while_locked,
                    "lock_hold_seconds": lock_hold_seconds,
                    "lock_child": {
                        "alive_when_workload_accepted": alive_at_accept,
                        "exit_status_after_release": lock_exit_status,
                    },
                    "contention_evidence": attribution,
                    "total_delivered_observed_after_unlock": report["arrivals"],
                    "distinct_at_medre": report["distinct"],
                    "duplicate_arrivals": report["duplicate_arrivals"],
                    "arrival_order_indices": [
                        backlog.nonce_index(marker)
                        for marker in markers
                        if backlog.nonce_index(marker) is not None
                    ],
                    "remained_persisted_after_unlock": persisted_after,
                    "fallback_warning_delta": warning_delta,
                    "fallback_warning_lines": warning_lines,
                    "fallback_promise": (
                        "the store is WAL, so an exclusive lock blocks writes "
                        "but not reads: messages accepted during the lock are "
                        "served from memory while it holds. The case asserts "
                        "memory service during contention, zero unreadable-store "
                        "warnings, and that the "
                        "episode ends with every accepted message delivered "
                        "with no duplicate and nothing left behind"
                    ),
                    "probe": send,
                    "note": (
                        "The repeater's SQLite store was held under an EXCLUSIVE "
                        "lock for the whole arrival-and-sync window; the counts "
                        "above are what survived that contention."
                    ),
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.not_run(name, f"{type(exc).__name__}: {exc}")

        finally:
            if lock_proc is not None:
                try:
                    backlog.release_lock(lock_proc, lock_seconds + 5)
                except Exception as exc:
                    self.not_run(name, f"could not release store lock: {exc}")


CASES = {
    "o1": "case_o1",
    "o2": "case_o2",
    "o3": "case_o3",
    "o4": "case_o4",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--evidence-dir", default=str(LAB_ROOT / "lab/logs/openhop-ordering")
    )
    parser.add_argument("--profile", default="openhop-bridge")
    parser.add_argument("--case", default="all", choices=["all", *CASES])
    parser.add_argument(
        "--summary-only",
        action="store_true",
        help="regenerate the summary from the existing case files; run no case",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="stop after the first case that does not pass",
    )
    args = parser.parse_args(argv)

    matrix = OrderingMatrix(Path(args.evidence_dir), args.profile)
    if args.summary_only:
        summary = case_summary.build_summary(
            matrix.dir,
            prefix="o",
            label="protocol-simulated",
            generated_at=utcnow(),
            profile=args.profile,
        )
        case_summary.write_summary(matrix.dir, summary)
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    try:
        case_summary.bind_source_selection(matrix.dir, LAB_ROOT, args.profile)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    selected = list(CASES) if args.case == "all" else [args.case]
    for key in selected:
        getattr(matrix, CASES[key])()
        if args.fail_fast and any(row["status"] != "PASS" for row in matrix.results):
            break
    summary = case_summary.build_summary(
        matrix.dir,
        prefix="o",
        label="protocol-simulated",
        generated_at=utcnow(),
        profile=args.profile,
    )
    case_summary.write_summary(matrix.dir, summary)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return (
        0
        if matrix.results and all(row["status"] == "PASS" for row in matrix.results)
        else 1
    )


if __name__ == "__main__":
    sys.exit(main())
