#!/usr/bin/env python3
"""Companion backlog/persistence matrix driver (host side).

WHAT THIS DRIVES
----------------
Six questions about the MEDRE <-> openHop companion link, each measured on
the lab's virtual radio rig.  Every case reports PASS / FAIL / NOT RUN with
the counts it measured and the evidence path it wrote.

EXIT CONTRACT
-------------
Exit status 0 only when EVERY case this invocation ran is PASS; any FAIL
or NOT RUN makes it 1 (--summary-only writes no case and exits 0).

  c1-backlog-120-medre-restart
      120 unique nonces are sent while MEDRE is STOPPED, so the companion
      persists them with no client attached.  MEDRE is then started and must
      drain them: no loss, no duplicate, order kept.

  c2-backlog-with-live
      An 80-message backlog is queued while MEDRE is stopped; the bridge
      MEDRE's client link then runs through the fault splice with a mild
      250 ms per-chunk delay (far below the 2 s fetch timeout; the
      latency-under case passes at 900 ms), stretching the pre-queued
      backlog's fetch-bound drain to tens of seconds, and at the FIRST
      observed backlog delivery the peer starts sending 20 live
      notifications on the radio side, undelayed.  Three fail-closed
      conditions: every backlog and live message delivered exactly once
      with zero duplicates; OVERLAP IN TIME - at least one live message
      accepted by the companion before the last backlog delivery was
      recorded at MEDRE, with a margin of at least 5 s (the FIFO queue
      makes live traffic overlap the drain in time, never in the
      recorded order).  The overlap is proved from the A SIDE: companion
      A's own queue rows are sampled while the drain runs, and each live
      marker must carry an observed A-side arrival stamp - the peer's
      send acknowledgement proves only that companion B took the
      packet, not that companion A admitted it; ARRIVAL ORDER
      PRESERVED - no live marker recorded
      at MEDRE ahead of an older backlog marker, which would be
      out-of-order delivery.

  c3-client-sync-during-persist
      The repeater's SQLite store is LOCKED (held from inside the repeater
      container) while a message arrives and the client syncs, so the persist
      and the sync contend for the same store.

  c4-replaced-client
      A second client replaces the first one on companion B (the companion
      serves ONE client at a time).  The replaced client must be fenced and
      nothing may be lost or duplicated.  MEDRE is never evicted from
      companion A.

  c5-kill-mid-drain-one-in-flight
      The fault splice withholds replies from the first client->server
      request it sees after the arm - phased to open a couple of seconds
      after a fresh idle-link probe line, so the parked pump's next probe
      is a full interval away and the wake-driven fetch is that first
      request - so the companion pops message 1 and its frame never
      reaches MEDRE.  The case holds that state - the
      companion's queue must stop shrinking for longer than two fetch
      windows (2 s each) while that one message is outstanding - kills
      MEDRE inside it, clears the fault, and restarts.  The drain is
      stop-and-wait, so exactly that one message is lost: every other
      message is delivered exactly once, nothing is preserved at the
      companion afterwards, and the case records in_flight_at_kill = 1.

  c6-repeater-restart-persisted-queue
      The repeater is restarted while a queue is persisted; the queue must
      survive the restart and be delivered.

COUNTING RULES
--------------
* A message counts when it carries a nonce marker, whether or not it renders
  perfectly: a corrupted duplicate still carries the marker and is counted.
* The wire truth is the repeater's own record (its SQLite queue rows and its
  RX log); the client truth is what the client received.  Both are reported.
* No payload, key or secret is printed - only counts, lengths and digests.
* Every evidence file is labelled "protocol-simulated": the RF MEDIUM is
  simulated by the lab relay.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

# The summary aggregator is a SIBLING module: it is imported by path so
# the driver runs from any working directory.
_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)
import openhop_case_summary as case_summary  # noqa: E402
from openhop_fault_settings import write_fault  # noqa: E402
from openhop_observe import (  # noqa: E402
    command_budget,
    empty_reply_after,
    private_evidence_dir,
    scoped_log_line,
    wait_until,
    withheld_markers,
)
from openhop_peer_send import PeerSender, peer_send_command  # noqa: E402

LAB_ROOT = Path(__file__).resolve().parents[2]
TOOLS = LAB_ROOT / "lab" / "tools"
STATE_TOOL = TOOLS / "openhop_store_snapshot.py"
PEER_PROBE = TOOLS / "openhop_peer_probe.py"

REPEATER_A = "medre-lab-openhop-repeater-a"
REPEATER_B = "medre-lab-openhop-repeater-b"
MEDRE_BRIDGE = "medre-lab-medre-openhop-bridge"
MEDRE_FAULT = "medre-lab-medre-openhop-fault"
PROXY = "medre-lab-openhop-fault-proxy"

# The splice's forwarded-frame trace: both drivers start the splice with
# it ALWAYS on, so the case records carry every forwarded frame's packet
# type and lab marker next to the fault events.
PROXY_TRACE_ENV = "OPENHOP_FAULT_PROXY_TRACE"
RELAY = "medre-lab-openhop-radio-relay"
FAULT_STATE_DIR = LAB_ROOT / "lab/state/openhop-fault"

# The removal outcomes the driver distinguishes.  A container that is
# already gone is NOT an error - there was nothing to remove - while a
# removal that fails or that targets the wrong container is.
REMOVAL_ABSENT = "absent"
REMOVAL_REMOVED = "removed"
REMOVAL_FAILED = "failed"
REMOVAL_REFUSED = "refused"

# The full marker is p4<case>-<index>-<unique>: the case separates the
# cases, the index gives the order, and the unique tail makes one message
# one message (the index alone repeats every run).
NONCE_INDEX = re.compile(r"p4(?P<case>[a-z0-9]+)-(?P<index>\d+)-(?P<unique>[0-9a-f]+)")
# The pinned MeshCore receive pump probes every 15 s. Wait for a
# successful reply, which marks the start of a full idle interval.
PROBE_LINE = "idle-link probe answered"
C5_PROBE_PHASE_BOUND_S = 15.0 + 15.0 + 2.0  # interval, probe deadline, poll margin
C5_RESTART_DRAIN_BOUND_S = 30.0 + 15.0 + 8.0  # reconnect cap, probe, local drain


def utcnow() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


def run(cmd: list[str], timeout: int = 600) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=command_budget(timeout)
    )
    return proc.returncode, proc.stdout, proc.stderr


def checked_docker(*args: str, timeout: int = 180) -> str:
    rc, output, _ = run(["docker", *args], timeout=timeout)
    if rc:
        raise RuntimeError(f"docker {args[0]} failed (exit {rc})")
    return output.strip()


def restart_repeater(container: str) -> None:
    before = checked_docker("inspect", "-f", "{{.State.StartedAt}}", container)
    checked_docker("restart", container, timeout=300)
    after = checked_docker("inspect", "-f", "{{.State.StartedAt}}", container)
    if not after or before == after or not container_running(container):
        raise RuntimeError(f"did not observe a new start of {container}")


def hold_exclusive_lock(
    seconds: int, *, release_on_close: bool = False
) -> subprocess.Popen[bytes] | None:
    # An interactive lock can be released when its last under-lock
    # observation is captured. The deadline still releases an orphan.
    wait = (
        "select.select([sys.stdin],[],[],float(sys.argv[1]));"
        if release_on_close
        else "time.sleep(float(sys.argv[1]));"
    )
    script = (
        "import select,sqlite3,time,sys;"
        "c=sqlite3.connect('/var/lib/openhop_repeater/repeater.db',"
        "timeout=1,isolation_level=None);"
        "c.execute('BEGIN EXCLUSIVE');"
        "print('locked',flush=True);" + wait + "c.execute('ROLLBACK')"
    )
    interactive = ["-i"] if release_on_close else []
    proc = subprocess.Popen(
        [
            "docker",
            "exec",
            *interactive,
            REPEATER_A,
            "python3",
            "-c",
            script,
            str(seconds),
        ],
        stdin=subprocess.PIPE if release_on_close else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    confirmed = False
    try:
        # A partial line can block readline() even after select marks it ready.
        deadline = time.monotonic() + 20
        expected = b"locked\n"
        marker = b""
        while len(marker) < len(expected):
            ready, _, _ = select.select(
                [proc.stdout], [], [], max(0, deadline - time.monotonic())
            )
            if not ready or time.monotonic() >= deadline:
                return None
            chunk = os.read(proc.stdout.fileno(), len(expected) - len(marker))
            if not chunk:
                return None
            marker += chunk
        confirmed = marker == expected and proc.poll() is None
        return proc if confirmed else None
    finally:
        proc.stdout.close()
        if not confirmed:
            if proc.stdin is not None:
                proc.stdin.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def release_lock(proc: subprocess.Popen, timeout: int) -> None:
    """Release interactive holds, or wait for the in-container timed hold."""
    if proc.stdin is not None and not proc.stdin.closed:
        proc.stdin.close()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise RuntimeError("SQLite lock owner did not exit within its hold budget")


# ---------------------------------------------------------------------------
# Pure helpers (offline-testable)
# ---------------------------------------------------------------------------
def nonce_marker(text: str) -> str | None:
    """Return the FULL nonce marker embedded in a text, or None.

    The marker is ``p4<case>-<index>-<unique>``.  The unique tail is what
    makes one message one message: the index alone repeats every run and in
    every case, so counting on the index would call a correct run a pile of
    duplicates.
    """
    match = NONCE_INDEX.search(str(text or ""))
    return match.group(0) if match else None


def nonce_case(text: str) -> str | None:
    """Return the case part of a nonce marker, or None."""
    match = NONCE_INDEX.search(str(text or ""))
    return match.group("case") if match else None


def nonce_index(text: str) -> int | None:
    """Return the index embedded in a nonce marker, or None."""
    match = NONCE_INDEX.search(str(text or ""))
    return int(match.group("index")) if match else None


def sent_markers(probe_result: dict) -> set[str]:
    """Return the markers THIS run sent, so the counts cover this run only.

    MEDRE's store is cumulative: it still holds the events of an earlier run
    of the same case.  Without this filter a re-run would count the earlier
    run's events as duplicates of this one's.
    """
    markers: set[str] = set()
    for nonce in probe_result.get("nonces") or []:
        marker = nonce_marker(nonce)
        if marker:
            markers.add(marker)
    return markers


def accepted_markers(probe_result: dict) -> set[str]:
    """Return the markers the peer got ACCEPTED, not the ones it attempted.

    The probe records every nonce it tried, including one the companion
    refused, so the attempted set would overstate the workload that
    actually left the peer.
    """
    markers: set[str] = set()
    for entry in probe_result.get("sends") or []:
        if entry.get("accepted") is not True:
            continue
        marker = nonce_marker(entry.get("nonce") or "")
        if marker:
            markers.add(marker)
    return markers


def count_nonce_rows(
    rows: list[dict], field: str = "text", only: set[str] | None = None
) -> tuple[int, list[str]]:
    """Count nonce-bearing rows and return their markers in row order.

    A row counts when it carries a nonce marker, whether or not it renders
    perfectly: a corrupted duplicate still carries the marker and is counted.
    ``only`` restricts the count to the markers this run sent.
    """
    markers: list[str] = []
    for row in rows:
        marker = nonce_marker(row.get(field) or "")
        if marker is None:
            continue
        if only is not None and marker not in only:
            continue
        markers.append(marker)
    return len(markers), markers


def ordering_report(markers: list[str]) -> dict:
    """Report duplicates, losses and ordering over a marker sequence.

    Ordering is judged WITHIN a case: the nonces of one case must arrive in
    the order they were sent.  The ordering of two different cases relative
    to each other is not a property of the link.
    """
    seen: set[str] = set()
    duplicates = 0
    out_of_order = 0
    highest: dict[str, int] = {}
    for marker in markers:
        if marker in seen:
            duplicates += 1
        else:
            seen.add(marker)
        case = nonce_case(marker) or ""
        index = nonce_index(marker)
        if index is None:
            continue
        if index < highest.get(case, -1):
            out_of_order += 1
        highest[case] = max(highest.get(case, -1), index)
    return {
        "arrivals": len(markers),
        "distinct": len(seen),
        "duplicate_arrivals": duplicates,
        "out_of_order_arrivals": out_of_order,
        "distinct_indices": sorted(seen),
    }


def missing_indices(markers: list[str], expected: set[str]) -> list[str]:
    """Return the markers of this run that never arrived."""
    seen = set(markers)
    return sorted(expected - seen)


BRIDGE_CONFIG_HOST_LINE = '      host: "openhop-repeater-a"'
BRIDGE_CONFIG_SPLICE_HOST_LINE = '      host: "openhop-fault-proxy"'
BRIDGE_CONFIG_PORT_LINE = "      port: 5000"
BRIDGE_CONFIG_SPLICE_PORT_LINE = "      port: 5050"


def point_bridge_config_at_splice(config_text: str) -> str:
    """Point the bridge config's meshcore adapter at the fault splice.

    The generated bridge config carries exactly one meshcore adapter
    (``openhop-a``, the companion client) and one meshtastic adapter; only
    the meshcore block's host and port lines are rewritten, so the bridge
    MEDRE's client link runs through the splice while its meshtastic side
    and its route are untouched.  Returns the text unchanged when the
    block does not match exactly once - the caller refuses rather than
    patching blind.
    """
    if (
        config_text.count(BRIDGE_CONFIG_HOST_LINE) != 1
        or config_text.count(BRIDGE_CONFIG_PORT_LINE) != 1
    ):
        return config_text
    return config_text.replace(
        BRIDGE_CONFIG_HOST_LINE, BRIDGE_CONFIG_SPLICE_HOST_LINE
    ).replace(BRIDGE_CONFIG_PORT_LINE, BRIDGE_CONFIG_SPLICE_PORT_LINE)


def wall_timestamp(value: object) -> float | None:
    """Return the epoch seconds of an ISO timestamp, or None.

    The peer probe's send stamps and MEDRE's event ``created_at`` are both
    timezone-aware ISO strings read from the host clock, so they compare
    directly.
    """
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp.timestamp() if stamp.tzinfo is not None else None


# Docker stamps every ``docker logs --timestamps`` line with the host's
# UTC time; the lock-window evidence reads that prefix so the contended
# operations are attributed with ACTUAL OBSERVED timestamps.
DOCKER_LOG_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2}T[^ ]+) ")


def docker_line_time(line: str) -> float | None:
    """Return the line's docker -t timestamp as epoch seconds, or None."""
    match = DOCKER_LOG_TIME.match(line.strip())
    if not match:
        return None
    try:
        return datetime.fromisoformat(match.group(1).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# The two log lines that directly name a companion store operation the
# locked store rejected. The PERSIST path logs one error per rejected
# write attempt (the initial persist and every bounded retry; the pinned
# repeater's sqlite_handler logs it at ERROR). The client SYNC path logs
# the unreadable-store warning once per lock episode (the pinned
# repeater's frame server logs it at WARNING with the store exception).
PERSIST_REJECT_LINE = "Failed to push companion message"
SYNC_UNREADABLE_LINE = "persisted queue unreadable"


def lock_window_contention(log: str, window_start: float, window_end: float) -> dict:
    """Extract the store operations the locked store actually rejected.

    ``log`` is a ``docker logs --timestamps`` capture of the repeater
    container. A line counts when its docker stamp falls INSIDE the
    observed lock window (the wall-clock instants the lock was acquired
    and released) and it carries one of the two contention lines above.
    Returns the persist and sync counts, the first and last stamps of
    each, and up to five sample lines, so the evidence records the
    operations that contended rather than inferring them.
    """
    persist: list[float] = []
    sync: list[float] = []
    persist_lines: list[str] = []
    sync_lines: list[str] = []
    for line in log.splitlines():
        stamp = docker_line_time(line)
        if stamp is None or not window_start <= stamp <= window_end:
            continue
        if PERSIST_REJECT_LINE in line and any(
            reason in line.lower()
            for reason in (
                "database is locked",
                "database table is locked",
                "database is busy",
            )
        ):
            persist.append(stamp)
            if len(persist_lines) < 5:
                persist_lines.append(line)
        elif SYNC_UNREADABLE_LINE in line:
            sync.append(stamp)
            if len(sync_lines) < 5:
                sync_lines.append(line)

    def bounds(stamps: list[float]) -> tuple[float | None, float | None]:
        return (stamps[0], stamps[-1]) if stamps else (None, None)

    persist_first, persist_last = bounds(persist)
    sync_first, sync_last = bounds(sync)
    return {
        "persist_rejections": len(persist),
        "persist_first_at": persist_first,
        "persist_last_at": persist_last,
        "persist_sample_lines": persist_lines,
        "sync_unreadable_warnings": len(sync),
        "sync_first_at": sync_first,
        "sync_last_at": sync_last,
        "sync_sample_lines": sync_lines,
    }


def settled_store_boundary(
    deliver_read, persist_read, markers: set[str], *, deadline_s: float = 120.0
) -> dict:
    """Read both stores at a COMMON settled boundary.

    The repeater's queue and MEDRE's store are read repeatedly until one
    observation pair satisfies the settled contract on two consecutive
    reads: every marker this run sent is either delivered (MEDRE holds
    it) or preserved (the repeater still queues it), and no marker is in
    both - an in-flight transfer would put one marker on both sides.
    ``deliver_read`` returns the delivered marker list (MEDRE order) and
    ``persist_read`` the preserved marker list (repeater row order) for
    one observation. Returns the final lists, the delivered/preserved
    sets, whether the boundary settled, how many observations it took,
    and the wall-clock instant of the accepted boundary read.
    """
    delivered: list[str] = []
    preserved: list[str] = []
    observations = 0
    settled = False
    previous_consistent = None

    def observed() -> bool:
        nonlocal delivered, preserved, observations, previous_consistent
        delivered = list(deliver_read())
        preserved = list(persist_read())
        observations += 1
        delivered_set, preserved_set = set(delivered), set(preserved)
        partition = (delivered, preserved)
        consistent = (
            delivered_set | preserved_set == markers
            and not delivered_set & preserved_set
        )
        same = consistent and partition == previous_consistent
        previous_consistent = partition if consistent else None
        return same

    settled = wait_until(observed, deadline_s, 2.0)
    return {
        "delivered": delivered,
        "preserved": preserved,
        "settled": settled,
        "observations": observations,
        "boundary_at": time.time(),
    }


def stamp_to_iso(stamp: float | None) -> str | None:
    """Render an epoch stamp as the evidence ISO form, or None."""
    if stamp is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(stamp))


# The two stores stamp their rows differently: the repeater's companion
# queue keeps ``created_at`` as a REAL epoch, MEDRE's canonical events
# keep it as ISO text.  Both forms name the same instant, so the arrival
# evidence from the two sides is comparable once parsed.
def store_created_at_seconds(value: object) -> float | None:
    """Return the epoch seconds of a store row's ``created_at``, or None.

    The repeater's SQLite store keeps the column as a REAL epoch; MEDRE's
    store keeps it as timezone-aware ISO text.  A row whose stamp cannot
    be parsed is not evidence, so it yields None rather than a guess.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        return wall_timestamp(text)
    return None


def live_arrival_stamps(
    rows: list[dict], markers: set[str] | None = None
) -> dict[str, float]:
    """Return the arrival stamp of each live marker seen in the A-side rows.

    The rows are the companion A's OWN queue rows (the repeater store
    snapshot, mode ``repeater``).  A row's ``created_at`` is the instant
    companion A admitted the packet, which is exactly the evidence the
    overlap proof needs: the peer's send acknowledgement only proves that
    companion B took the packet, not that companion A admitted it.

    ``markers`` restricts the result to the named markers, so a stale row
    from an earlier run of the case cannot be counted as this run's
    evidence; None accepts every marker the rows carry.
    """
    arrivals: dict[str, float] = {}
    for row in rows:
        marker = nonce_marker(row.get("text") or "")
        if marker is None:
            continue
        if markers is not None and marker not in markers:
            continue
        stamp = store_created_at_seconds(row.get("created_at"))
        if stamp is None:
            continue
        if marker not in arrivals or stamp < arrivals[marker]:
            arrivals[marker] = stamp
    return arrivals


def merge_live_arrivals(
    observed: dict[str, float], rows: list[dict], markers: set[str] | None = None
) -> dict[str, float]:
    """Fold one queue sample into the live markers' arrival evidence.

    The FIRST observation of a marker is kept: a later sample of the same
    row carries the same ``created_at``, and a re-delivered duplicate must
    not move the arrival stamp of the packet that arrived first.
    """
    merged = dict(observed)
    for marker, stamp in live_arrival_stamps(rows, markers).items():
        if marker not in merged:
            merged[marker] = stamp
    return merged


def missing_live_arrivals(markers: set[str], arrivals: dict[str, float]) -> list[str]:
    """Return the overlap-eligible live markers with NO A-side stamp.

    The caller passes the markers the overlap claim covers (the ones
    sent while the drain ran).  A marker among them without an A-side
    arrival stamp was never observed arriving at companion A, so the
    overlap in time cannot be proven for it; the caller must fail the
    case rather than shrink the counts.
    """
    return sorted(marker for marker in markers if marker not in arrivals)


def live_evidence_failures(
    live_markers: set[str], arrivals: dict[str, float]
) -> list[str]:
    """Fail when an overlap-eligible live marker has no A-side evidence.

    The overlap in time is a claim about what companion A admitted.  A
    live marker the companion's own queue never showed arriving makes the
    claim unprovable, so the case fails with the missing markers named
    rather than shrinking the counts it judged.  The caller passes only
    the markers the overlap claim covers.
    """
    missing = missing_live_arrivals(live_markers, arrivals)
    if not missing:
        return []
    return [
        f"{len(missing)} live marker(s) have no A-side arrival evidence at "
        f"companion A ({', '.join(missing[:5])}): the overlap in time "
        "cannot be proven"
    ]


def live_workload_failures(
    *, requested: int, accepted: int, reported_markers: int
) -> list[str]:
    """Fail when the peer did not carry the whole REQUESTED live workload.

    The requested workload is the contract: a peer that accepted fewer
    sends than it was asked to send is a defect of the run, not a smaller
    workload that may pass.
    """
    failures: list[str] = []
    if accepted != requested:
        failures.append(
            f"the peer accepted {accepted} of the requested {requested} live sends"
        )
    if reported_markers != requested:
        failures.append(
            f"the peer reported {reported_markers} of the requested "
            f"{requested} live markers"
        )
    return failures


def drain_judgement(
    *,
    drained: bool,
    delivered_distinct: int,
    expected_distinct: int,
    bound_s: float,
    duplicate_arrivals: int = 0,
) -> dict:
    """Judge whether the duplicate count may be trusted yet.

    The duplicate count is only conclusive once the drain has FINISHED:
    a snapshot taken while the drain is still running misses a duplicate
    that arrives late, and a case that passed on it would have certified
    an incomplete observation.  When the drain did not finish within its
    bound the duplicate judgement is NOT RUN, and the measured counts are
    reported so the gap is visible.
    """
    if not drained:
        return {
            "drain_finished": False,
            "duplicate_judgement": "NOT RUN",
            "reason": (
                f"the drain did not finish within its {bound_s:.0f} s bound "
                f"({delivered_distinct} of {expected_distinct} messages were "
                "recorded), so the duplicate judgement was not made"
            ),
        }
    return {
        "drain_finished": True,
        "duplicate_judgement": "PASS" if not duplicate_arrivals else "FAIL",
        "reason": None,
    }


def removal_decision(
    *,
    expected_name: str,
    inspected: dict | None,
    expected_id: str | None = None,
    require_run_marker: bool = False,
) -> dict:
    """Decide whether a container may be removed, and classify the outcome.

    ``inspected`` is the container's ``docker inspect`` payload, or None
    when the container does not exist.  A container that is absent is not
    an error - there is nothing to remove.  A container that IS there may
    only be removed when it is the expected one:

    * its name must match the name the driver knows;
    * when the driver recorded the id of the container it started, the
      container must still be that one - a container that took the name
      afterwards is not ours to remove;
    * when ``require_run_marker`` is set, the driver must have started
      the container itself.  A container this run did not create is
      refused, never removed.

    Anything else is refused and reported.
    """
    if inspected is None:
        return {"outcome": REMOVAL_ABSENT, "allowed": True, "reason": None}
    name = str(inspected.get("Name") or "").lstrip("/")
    if name != expected_name:
        return {
            "outcome": REMOVAL_REFUSED,
            "allowed": False,
            "reason": (
                f"the container found under that name is {name!r}, not "
                f"{expected_name!r}"
            ),
        }
    if require_run_marker and expected_id is None:
        return {
            "outcome": REMOVAL_REFUSED,
            "allowed": False,
            "reason": "this run did not create it",
        }
    if expected_id is not None and str(inspected.get("Id") or "") != expected_id:
        return {
            "outcome": REMOVAL_REFUSED,
            "allowed": False,
            "reason": (
                f"the container {expected_name!r} is not the one this run " "created"
            ),
        }
    return {"outcome": REMOVAL_REMOVED, "allowed": True, "reason": None}


def removal_result(*, existed: bool, remove_rc: int, remove_stderr: str = "") -> str:
    """Classify the outcome of the removal command itself.

    A container that vanished between the check and the removal is
    absent - nothing to remove - while any other non-zero exit is a
    failed removal that must be reported.
    """
    if remove_rc == 0:
        return REMOVAL_REMOVED
    if "No such container" in remove_stderr:
        return REMOVAL_ABSENT
    if not existed:
        return REMOVAL_ABSENT
    return REMOVAL_FAILED


def atomic_write_text(path: Path, text: str) -> None:
    """Replace a file's contents atomically.

    The bridge config is read by a running container, so a half-written
    config could be observed as a truncated file.  The replacement text
    goes to a temporary file in the SAME directory and is moved into place
    with ``os.replace``, which is atomic within a filesystem: a reader
    sees either the old file or the new one, never a partial write.
    """
    directory = path.parent
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    handle = tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=directory,
        prefix=path.name + ".",
        suffix=".tmp",
        delete=False,
    )
    try:
        with handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(handle.name, mode)
        os.replace(handle.name, path)
    except BaseException:
        try:
            os.unlink(handle.name)
        except OSError:
            pass
        raise


def collect_cleanup_failures(
    duties: list[tuple[str, Callable[[], None]]],
) -> list[str]:
    """Run every cleanup duty and collect the failures.

    Each duty runs on its own: a duty that raises is recorded and the
    remaining duties still run, so one broken step cannot leave the rig
    half-restored.  The failures come back together so the caller can
    report them as one set.
    """
    failures: list[str] = []
    for label, duty in duties:
        try:
            duty()
        except Exception as exc:  # noqa: BLE001 - every duty must be attempted
            failures.append(f"{label}: {type(exc).__name__}: {exc}")
    return failures


class CaseNotRun(Exception):
    """Raised when a case cannot measure what it must measure.

    The case's own cleanup still runs, and the reason is recorded as a
    NOT RUN verdict rather than a FAIL: a case that never got to measure
    the defect has not measured a defect.
    """

    def __init__(self, reason: str, extra: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.extra = extra or {}


class LiveArrivalSampler:
    """Sample the companion's own queue rows while the drain is running.

    The repeater deletes a row as soon as the client takes it, so the
    arrival evidence exists only WHILE the drain runs: the sampler has to
    look during the drain window, and it keeps the FIRST stamp it saw
    for each marker.  Sampling once at the end would miss every row the
    drain already consumed.
    """

    def __init__(
        self, read_rows: Callable[[], list[dict]], interval: float = 2.0
    ) -> None:
        self._read_rows = read_rows
        self._interval = interval
        self._lock = threading.Lock()
        self._arrivals: dict[str, float] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                rows = self._read_rows()
            except Exception:  # noqa: BLE001 - a failed sample is retried
                rows = []
            with self._lock:
                self._arrivals = merge_live_arrivals(self._arrivals, rows)
            self._stop.wait(self._interval)

    def stop(self) -> dict[str, float]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=60)
            self._thread = None
        with self._lock:
            return dict(self._arrivals)


def backlog_live_overlap_report(
    backlog_arrival_stamps: list[float],
    live_accepted_stamps: list[float],
) -> dict:
    """The OVERLAP-IN-TIME proof: live accepted while the drain delivered.

    The companion queue is first-in, first-out and the repeater serves the
    lowest outstanding arrival first, so live traffic that overlaps a
    backlog drain overlaps it IN TIME, not in the recorded order: a live
    message admitted by companion A while the drain is still delivering is
    delivered AFTER the backlog, in arrival order.  The proof is therefore
    a timestamp fact - at least one live packet was ADMITTED BY COMPANION
    A (its own queue row's ``created_at``) before the last backlog
    delivery was recorded at MEDRE.

    The stamps passed in are therefore A-side arrival stamps; the peer's
    send acknowledgement is recorded as information only, because it
    attests that companion B took the packet, not that companion A
    admitted it.
    """
    last_backlog = max(backlog_arrival_stamps) if backlog_arrival_stamps else None
    first_live = min(live_accepted_stamps) if live_accepted_stamps else None
    before = (
        [stamp for stamp in live_accepted_stamps if stamp < last_backlog]
        if last_backlog is not None
        else []
    )
    overlap_seconds = (
        last_backlog - first_live if last_backlog is not None and first_live else None
    )
    return {
        "backlog_arrivals": len(backlog_arrival_stamps),
        "live_sends": len(live_accepted_stamps),
        "first_backlog_arrival_at": stamp_to_iso(
            min(backlog_arrival_stamps) if backlog_arrival_stamps else None
        ),
        "last_backlog_arrival_at": stamp_to_iso(last_backlog),
        "first_live_accepted_at": stamp_to_iso(first_live),
        "live_sends_before_last_backlog": len(before),
        "overlap_in_time": bool(before),
        "overlap_seconds": overlap_seconds,
        "required_margin_s": 5.0,
        "overlap_margin_ok": overlap_seconds is not None and overlap_seconds >= 5.0,
    }


def backlog_live_order_report(
    arrival_order: list[str],
    backlog_markers: set[str],
    live_markers: set[str],
) -> dict:
    """The queue's ARRIVAL ORDER contract over the recorded arrivals.

    A live marker recorded at MEDRE before the last backlog marker would
    be out-of-order delivery - the queue serves the lowest outstanding
    arrival first - and is a defect, never a proof of overlap.
    """
    backlog_positions = [
        index for index, marker in enumerate(arrival_order) if marker in backlog_markers
    ]
    live_positions = {
        marker: index
        for index, marker in enumerate(arrival_order)
        if marker in live_markers
    }
    last_backlog = max(backlog_positions) if backlog_positions else None
    ahead = sorted(
        marker
        for marker, index in live_positions.items()
        if last_backlog is not None and index < last_backlog
    )
    return {
        "last_backlog_position": last_backlog,
        "backlog_arrivals": len(backlog_positions),
        "live_arrivals": len(live_positions),
        "live_markers_ahead_of_backlog": ahead,
        "order_preserved": bool(backlog_positions) and not ahead,
    }


def backlog_with_live_failures(
    *,
    delivered_distinct: int,
    expected_distinct: int,
    duplicate_arrivals: int,
    arrival_order: list[str],
    backlog_markers: set[str],
    live_markers: set[str],
    backlog_arrival_stamps: list[float],
    live_accepted_stamps: list[float],
) -> list[str]:
    """Judge the backlog-with-live case by the FIFO queue's contract.

    Three fail-closed conditions:

    * accounting - every backlog and live message delivered exactly once,
      zero duplicates;
    * OVERLAP IN TIME - at least one live message was ACCEPTED BY
      COMPANION A (the A-side arrival stamps taken from companion A's own
      queue rows) BEFORE the last backlog message was delivered at MEDRE,
      with a MARGIN of at least 5 s
      (``overlap_seconds = last_backlog_arrival - first_live_accepted``).
      "Live traffic overlapping the drain" means overlap in time, not in
      the recorded order.  The stamps are the A-side admission evidence:
      the peer's send acknowledgement proves only that companion B took
      the packet, not that companion A admitted it;
    * ARRIVAL ORDER PRESERVED - no live marker is recorded at MEDRE
      before the last backlog marker: a live message delivered ahead of
      an older backlog message is out-of-order delivery, a defect, not a
      proof.

    Without the timestamps the overlap cannot be proven and the case is
    not a pass; without both kinds in the recorded order the queue
    contract cannot be judged and the case is not a pass either.
    """
    failures: list[str] = []
    if delivered_distinct != expected_distinct:
        failures.append(
            f"MEDRE recorded {delivered_distinct} distinct nonces, expected "
            f"{expected_distinct}"
        )
    if duplicate_arrivals:
        failures.append(
            f"{duplicate_arrivals} duplicate arrivals while the backlog "
            "competed with live notifications"
        )
    overlap = backlog_live_overlap_report(backlog_arrival_stamps, live_accepted_stamps)
    if not overlap["overlap_in_time"]:
        failures.append(
            "no live message was accepted by the companion before the last "
            "backlog delivery: the recorded timestamps do not prove live "
            "traffic overlapped the drain in time"
        )
    margin = overlap["overlap_seconds"]
    if margin is None or margin < 5.0:
        margin_text = "no overlap" if margin is None else f"{margin:.1f} s"
        failures.append(
            f"the recorded overlap (last backlog arrival minus first live "
            f"acceptance) was {margin_text}, less than the required "
            f"{overlap['required_margin_s']:.0f} s margin"
        )
    order = backlog_live_order_report(arrival_order, backlog_markers, live_markers)
    if order["live_markers_ahead_of_backlog"]:
        failures.append(
            "a live message was delivered ahead of an older backlog message "
            f"(out-of-order delivery): {order['live_markers_ahead_of_backlog']}"
        )
    elif not order["order_preserved"]:
        failures.append(
            "the recorded arrival order does not cover the backlog and the "
            "live batch, so the queue's order contract cannot be judged"
        )
    return failures


def replacement_failures(
    first: dict, second: dict, send: dict, evictions: int
) -> list[str]:
    failures = []
    # The REPLACED client's observation is expected to end early: its
    # connection was evicted, which is exactly what this case proves.
    # Its probe therefore exits nonzero and its generic "pass" flag (a
    # window that survived) is False by design, so the eviction is judged
    # by the facts the probe recorded - the disconnect inside the window
    # and a post-eviction observation that received nothing, zero
    # duplicates - never by "pass".
    if not first or first.get("disconnected_before_window_end") is not True:
        failures.append("the first client did not report its eviction")
    elif first.get("arrival_count") != 0 or first.get("duplicate_client_events") != 0:
        failures.append(
            "the first client did not report an empty post-replacement observation"
        )
    if evictions != 1:
        failures.append(f"expected one client eviction, observed {evictions}")
    mine = sent_markers(send)
    if send.get("pass") is not True or len(mine) != 1:
        failures.append("the opposite repeater did not accept the test packet")
    arrivals = second.get("arrivals") or []
    if (
        second.get("pass") is not True
        or second.get("arrival_count") != 1
        or second.get("disconnected_before_window_end") is not False
        or len(arrivals) != 1
        or nonce_marker(arrivals[0].get("text", "")) not in mine
    ):
        failures.append(
            "the replacement did not stay connected and receive exactly the test packet"
        )
    return failures


def hold_state_reached(held: int, accepted: int) -> bool:
    """The held state the c5 samples must wait for before the first one.

    With the first fetch's reply withheld, the companion has popped
    exactly one message whose frame never left the splice: the queue
    holds exactly accepted - 1 of this run's markers.  Messages may
    still be propagating when peer_send returns, so sampling before this
    state is reached would fail the hold on propagation, not on the
    fault.
    """
    return accepted > 0 and held == accepted - 1


def kill_mid_drain_failures(
    *,
    accepted: int,
    delivered_distinct: int,
    duplicate_wakes: int,
    preserved_distinct: int,
    missing: list[str],
    delivered_before_kill: int,
    queue_samples: list[int],
    hold_seconds: float | None,
) -> list[str]:
    """Judge the killed-with-one-in-flight case by the stop-and-wait contract.

    The splice withheld replies from the first client->server request after
    the arm, so the companion popped exactly one message whose frame never
    reached MEDRE.  What the case asserts:

    * the hold was real: the companion's queue stopped shrinking across
      samples spanning longer than two fetch windows (2 s each) while
      exactly that one message was outstanding, and MEDRE was killed with
      nothing delivered;
    * zero duplicates anywhere in the run;
    * exactly one message is missing after the restart, and it is the
      backlog's FIRST message: the drain pops oldest first, so the
      withheld frame is the first pop;
    * every other accepted message was delivered (nothing is preserved at
      the companion afterwards).
    """
    failures: list[str] = []
    if accepted <= 0:
        failures.append("the peer sent no accepted message")
        return failures
    if hold_seconds is None or hold_seconds < 4.0:
        failures.append("the queue hold spanned less than two fetch windows (2 s each)")
    if not queue_samples:
        failures.append("no queue-depth sample was taken across the hold")
    elif len(set(queue_samples)) != 1:
        failures.append(
            "the companion's queue did not hold still while one message was "
            f"outstanding: samples {queue_samples}"
        )
    elif queue_samples[0] != accepted - 1:
        failures.append(
            f"the companion held {queue_samples[0]} queued messages while one "
            f"was outstanding; expected {accepted - 1} of {accepted}"
        )
    if delivered_before_kill:
        failures.append(
            f"{delivered_before_kill} message(s) were delivered before the "
            "kill; the held state must have nothing delivered"
        )
    if duplicate_wakes:
        failures.append(f"{duplicate_wakes} duplicate wake(s) reached MEDRE's store")
    if delivered_distinct + preserved_distinct != accepted - 1:
        failures.append(
            f"{delivered_distinct} delivered + {preserved_distinct} preserved "
            f"at the companion != {accepted - 1} of {accepted} messages: the "
            "stop-and-wait drain loses at most the one in-flight message"
        )
    if preserved_distinct:
        failures.append(
            f"{preserved_distinct} message(s) were still queued at the "
            "companion after the restarted drain should have emptied it"
        )
    if len(missing) != 1:
        failures.append(
            f"{len(missing)} message(s) are missing after the restart "
            f"({sorted(missing)}); the stop-and-wait drain loses exactly the "
            "one message whose reply was withheld"
        )
    elif nonce_index(missing[0]) != 0:
        failures.append(
            f"the missing message is {missing[0]}; the drain pops oldest "
            "first, so the withheld reply must be the backlog's first message"
        )
    return failures


# ---------------------------------------------------------------------------
# Lab plumbing
# ---------------------------------------------------------------------------
def container_running(name: str) -> bool:
    rc, out, _ = run(["docker", "inspect", "-f", "{{.State.Running}}", name])
    return rc == 0 and out.strip() == "true"


def container_exists(name: str) -> bool:
    return run(["docker", "inspect", "-f", "{{.State.Status}}", name])[0] == 0


def container_logs(name: str, *, timestamps: bool = False) -> str:
    """Return the container's logs.

    The repeater logs to STDERR, so both streams are needed: counting only
    stdout would silently report zero of everything.
    """
    if timestamps:
        # Keep stdout and stderr in Docker's original emission order.
        result = subprocess.run(
            ["docker", "logs", "--timestamps", name],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=command_budget(120),
            check=True,
        )
        return result.stdout
    rc, out, err = run(["docker", "logs", name], timeout=120)
    if rc:
        raise RuntimeError(f"could not read logs from {name} (exit {rc})")
    return out + err


def peer_send(
    profile: str,
    count: int,
    prefix: str,
    settle: float = 3.0,
    host: str = "openhop-repeater-b",
    timeout: int = 1800,
) -> dict:
    """Send N unique nonces from a one-shot SDK client on the peer companion."""
    cmd = peer_send_command(profile, count, prefix, settle, host)
    rc, out, err = run(cmd, timeout=timeout)
    text = out.strip()
    start = text.find("{")
    if start < 0:
        return {"pass": False, "error": "the probe produced no JSON", "exit_status": rc}
    try:
        data = json.loads(text[start:])
    except ValueError as exc:
        return {"pass": False, "error": str(exc), "exit_status": rc}
    data["exit_status"] = rc
    data["accepted_count"] = data.get("accepted_count", 0)
    return data


def copy_snapshot_reader(container: str) -> None:
    """Copy the snapshot reader into a container (read-only usage)."""
    rc, _, _ = run(
        [
            "docker",
            "cp",
            str(STATE_TOOL),
            f"{container}:/tmp/openhop_store_snapshot.py",
        ]
    )
    if rc:
        raise RuntimeError(f"could not copy the snapshot reader into {container}")


def state_in(
    container: str, mode: str, needle: str = "", prepared: bool = False
) -> dict:
    """Read a store snapshot from inside a container (read-only).

    ``prepared`` skips the copy of the reader into the container: a caller
    that reads the same container repeatedly copies it once.
    """
    if not prepared:
        copy_snapshot_reader(container)
    cmd = [
        "docker",
        "exec",
        container,
        "python3",
        "/tmp/openhop_store_snapshot.py",
        "--mode",
        mode,
    ]
    if needle:
        cmd += ["--needle", needle]
    rc, out, _ = run(cmd, timeout=300)
    try:
        snapshot = json.loads(out)
    except ValueError as exc:
        raise RuntimeError(f"invalid {mode} snapshot from {container}") from exc
    if rc or not isinstance(snapshot, dict) or "error" in snapshot:
        raise RuntimeError(
            f"could not read {mode} snapshot from {container} (exit {rc})"
        )
    return snapshot


class RepeaterRowReader:
    """Read a repeater's queue rows repeatedly, cheaply.

    The reader script is copied into the container ONCE: the sampler
    polls the companion's queue every couple of seconds while the drain
    runs, and a copy per poll would cost more than the read itself.
    """

    def __init__(self, container: str) -> None:
        self.container = container
        self._prepared = False

    def read(self, needle: str = "") -> list[dict]:
        """Return the repeater's queue rows carrying the needle."""
        if not self._prepared:
            copy_snapshot_reader(self.container)
            self._prepared = True
        snapshot = state_in(self.container, "repeater", needle, prepared=True)
        return snapshot.get("companion_messages") or []


class Matrix:
    def __init__(self, evidence_dir: Path, profile: str) -> None:
        self.dir = evidence_dir
        # The evidence holds the measurements of this run, and it lives
        # outside Git by repo policy: it must not be readable by another
        # user.
        self.evidence_dir_mode = private_evidence_dir(self.dir)
        self.profile = profile
        self.results: list[dict] = []
        # The containers this run started, by name and container id.  A
        # removal is only allowed for the container the run owns, so a
        # container that merely borrowed the name is refused.
        self.owned_containers: dict[str, str] = {}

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

    def write_case(self, name: str, payload: dict) -> None:
        """Write a case verdict, honouring an explicit NOT RUN status.

        A case that could not measure what it must measure is NOT RUN,
        while a case that measured a defect is FAIL.  The two are
        different verdicts, so the status travels with the payload.
        """
        self.write(name, payload)
        if payload.get("status") == "NOT RUN":
            self.results[-1]["status"] = "NOT RUN"

    def amend_case(self, name: str, extra: dict) -> None:
        """Fold a late finding into the case's own evidence file.

        A cleanup failure is discovered after the case wrote its
        measurement, and the measurement must not be lost: the finding
        is merged into the file the case already wrote.
        """
        path = self.dir / f"{name}.json"
        payload: dict = {}
        if path.exists():
            try:
                payload = json.loads(path.read_text())
            except ValueError:
                payload = {}
        payload.setdefault("case", name)
        payload.update(extra)
        payload["pass"] = False
        payload["status"] = "FAIL"
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        for row in self.results:
            if row["case"] == name:
                row["status"] = "FAIL"
                return
        self.results.append({"case": name, "status": "FAIL", "evidence": str(path)})

    def not_run(self, name: str, reason: str, extra: dict | None = None) -> None:
        payload = {"case": name, "pass": False, "status": "NOT RUN", "reason": reason}
        payload.update(extra or {})
        self.write(name, payload)
        self.results[-1]["status"] = "NOT RUN"

    def preconditions(self, note: str) -> dict:
        """Capture the state the case depends on, BEFORE any traffic.

        The backlog cases only mean something if MEDRE really was stopped
        and companion A really had no client attached: otherwise the
        messages were delivered live and no backlog was ever persisted.
        """
        medre_state = run(
            ["docker", "inspect", "-f", "{{.State.Status}}", MEDRE_BRIDGE]
        )[1].strip()
        a_state = run(["docker", "inspect", "-f", "{{.State.Status}}", REPEATER_A])[
            1
        ].strip()
        a_log = container_logs(REPEATER_A)
        # The companion logs "Companion client connected (port=5000)" and
        # "Companion client disconnected (port=5000)".  The LAST of those two
        # decides whether a client is attached right now.
        client_lines = [
            line
            for line in a_log.splitlines()
            if "Companion client connected" in line
            or "Companion client disconnected" in line
        ]
        attached = False
        for line in client_lines:
            if "Companion client connected" in line:
                attached = True
            elif "Companion client disconnected" in line:
                attached = False
        return {
            "note": note,
            "captured_at": utcnow(),
            "medre_container_status": medre_state,
            "medre_stopped": medre_state != "running",
            "repeater_a_status": a_state,
            "companion_a_client_attached": attached,
            "companion_a_client_free": not attached,
            "repeater_a_client_lines": client_lines[-4:],
        }

    def wait_for(self, predicate, timeout: float, interval: float = 1.0) -> bool:
        return wait_until(predicate, timeout, interval)

    def medre_events(
        self,
        needle: str,
        only: set[str] | None = None,
        container: str = MEDRE_BRIDGE,
    ) -> list[dict]:
        """Return MEDRE's canonical events carrying the needle.

        ``only`` restricts the result to the markers of THIS run: MEDRE's
        store is cumulative, so an unscoped read would also return the
        events of an earlier run of the same case.  ``container`` selects
        which MEDRE instance to read: the c5 case runs the fault MEDRE
        behind the splice.
        """
        snapshot = state_in(container, "medre", needle)
        events = snapshot.get("canonical_events") or []
        if only is None:
            return events
        scoped = []
        for event in events:
            marker = nonce_marker(json.dumps(event, sort_keys=True))
            if marker is not None and marker in only:
                scoped.append(event)
        return scoped

    def repeater_queue(self, container: str, needle: str) -> tuple[list[dict], dict]:
        snapshot = state_in(container, "repeater", needle)
        rows = snapshot.get("companion_messages") or []
        return rows, snapshot

    # -- c5 rig control: the fault splice and its MEDRE instance ---------
    # The killed-with-one-in-flight case needs the link held while one
    # popped message is outstanding, which only the fault splice can do.
    # The helpers mirror the fault matrix driver's proven rig pattern.
    def container_identity(self, name: str) -> dict | None:
        """Return the container's inspect payload, or None when absent.

        The payload names the container Docker actually resolved for that
        name, so a removal can check that it is about to remove the
        container it means to remove.
        """
        rc, out, _ = run(["docker", "inspect", "--type", "container", name], timeout=60)
        if rc:
            return None
        try:
            payload = json.loads(out)
        except ValueError:
            return None
        if not isinstance(payload, list) or not payload:
            return None
        return payload[0]

    def remove_container(
        self,
        name: str,
        *,
        expected_id: str | None = None,
        require_owned: bool = False,
    ) -> str:
        """Remove a container this driver owns and classify the outcome.

        The removal is ATTRIBUTED: the container that Docker resolves for
        the name must be the expected one, and - where the driver has to
        be sure the container belongs to THIS run - it must be the
        container this run recorded when it started it.  Anything else is
        refused and reported rather than removed.

        The outcome is one of:

        * ``REMOVAL_ABSENT`` - the container was already gone, so there
          was nothing to remove.  That is NOT an error;
        * ``REMOVAL_REMOVED`` - the container was removed;
        * ``REMOVAL_FAILED`` - the removal itself failed, which is
          reported, never ignored.
        """
        inspected = self.container_identity(name)
        decision = removal_decision(
            expected_name=name,
            inspected=inspected,
            expected_id=expected_id,
            require_run_marker=require_owned,
        )
        if not decision["allowed"]:
            raise RuntimeError(f"refusing to remove {name}: {decision['reason']}")
        if decision["outcome"] == REMOVAL_ABSENT:
            return REMOVAL_ABSENT
        rc, _out, err = run(["docker", "rm", "-f", name], timeout=180)
        outcome = removal_result(existed=True, remove_rc=rc, remove_stderr=err)
        if outcome == REMOVAL_FAILED:
            raise RuntimeError(f"could not remove {name} (exit {rc}): {err.strip()}")
        self.owned_containers.pop(name, None)
        return outcome

    def remove_fault_medre(self) -> str:
        """Remove the fault MEDRE container this run started.

        The fault MEDRE is created by compose, so the marker that it was
        created by THIS run is the container id this run recorded when it
        started it.  A container that merely carries the name - a leftover
        of an earlier run, or one that took the name afterwards - is
        refused rather than removed.
        """
        return self.remove_container(
            MEDRE_FAULT,
            expected_id=self.owned_containers.get(MEDRE_FAULT),
            require_owned=True,
        )

    def remove_splice(self) -> str:
        """Remove the fault splice this run started.

        The splice is the driver's own container under its known name.
        When this run started the splice itself, the container id it
        recorded identifies it, so a container that took the name
        afterwards is refused rather than removed.
        """
        return self.remove_container(
            PROXY, expected_id=self.owned_containers.get(PROXY)
        )

    def remove_stale_fault_medre(self) -> str:
        """Remove a fault MEDRE container this run did NOT start.

        A leftover of an earlier run must not hold companion A's single
        client slot, but the driver's own removal refuses a container it
        did not create.  Compose owns the service, so compose removes it:
        the removal is attributed by compose's own project and service
        labels instead of by a bare container name.
        """
        if self.container_identity(MEDRE_FAULT) is None:
            return REMOVAL_ABSENT
        rc, _out, err = run(
            [
                "docker",
                "compose",
                "--profile",
                "openhop-bridge",
                "--profile",
                "openhop-fault",
                "rm",
                "-s",
                "-f",
                "medre-openhop-fault",
            ],
            timeout=180,
        )
        if rc:
            raise RuntimeError(
                f"could not remove the stale fault MEDRE (exit {rc}): {err.strip()}"
            )
        return REMOVAL_REMOVED

    def start_splice(self, fault: dict) -> None:
        """Start the fault splice with THIS case's fault arguments.

        The splice is started with DOCKER RUN and an explicit network
        alias rather than compose: the MEDRE client resolves the splice's
        NAME once, at connect time, so the alias has to be on the network
        the client is on.  The fault arguments live in a file the splice
        re-reads per chunk, so the case arms and clears the fault without
        restarting the splice.
        """
        FAULT_STATE_DIR.mkdir(parents=True, exist_ok=True)
        write_fault(FAULT_STATE_DIR / "fault.json", fault)
        # The pre-clean removes whatever holds the splice's name, so the
        # id this run recorded (if any) no longer describes it.
        self.owned_containers.pop(PROXY, None)
        self.remove_splice()
        run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                PROXY,
                "--network",
                "medre-lab-openhop-radio",
                "--network-alias",
                "openhop-fault-proxy",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-e",
                f"{PROXY_TRACE_ENV}=1",
                "-v",
                f"{LAB_ROOT / 'lab/openhop-radio/openhop_fault_proxy.py'}:"
                "/opt/openhop-fault/openhop_fault_proxy.py:ro",
                # The state dir stays WRITABLE: it is the parent mount of
                # the script bind above, and Docker applies parent mounts
                # first, so a read-only parent fails the child's
                # mountpoint creation with a read-only file system. The
                # compose fault service mounts the same dir writable; the
                # splice itself only ever reads fault.json.
                "-v",
                f"{FAULT_STATE_DIR}:/opt/openhop-fault",
                "medre-lab/openhop-radio-relay:latest",
                "python3",
                "/opt/openhop-fault/openhop_fault_proxy.py",
                "--listen-host",
                "0.0.0.0",  # nosec B104 # serves the private lab Docker network only.
                "--listen-port",
                "5050",
                "--upstream-host",
                "openhop-repeater-a",
                "--upstream-port",
                "5000",
                "--fault-file",
                "/opt/openhop-fault/fault.json",
            ],
            timeout=300,
        )
        inspected = self.container_identity(PROXY)
        if inspected is not None:
            self.owned_containers[PROXY] = str(inspected.get("Id") or "")

    def start_fault_medre(self) -> bool:
        """Start the MEDRE instance whose meshcore peer is the splice.

        The fault MEDRE mounts lab/state/config, so its config template
        has to be generated there first.  Any container already holding
        the name is removed first, so the container compose creates IS the
        one this run created - which is what the later removal checks.
        """
        target = LAB_ROOT / "lab/state/config/medre-openhop-fault.yaml"
        source = LAB_ROOT / "lab/config/medre-openhop-fault.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, source.read_text(encoding="utf-8"))
        self.remove_stale_fault_medre()
        run(
            [
                "docker",
                "compose",
                "--profile",
                "openhop-bridge",
                "--profile",
                "openhop-fault",
                "up",
                "-d",
                "--no-deps",
                "medre-openhop-fault",
            ],
            timeout=300,
        )
        inspected = self.container_identity(MEDRE_FAULT)
        if inspected is None:
            raise RuntimeError("the fault MEDRE container did not start")
        self.owned_containers[MEDRE_FAULT] = str(inspected.get("Id") or "")
        return self.wait_for(lambda: container_running(MEDRE_FAULT), 90, interval=2.0)

    # -- cases -----------------------------------------------------------
    def case_c1(self, count: int = 120) -> None:
        name = "c1-backlog-120-medre-restart"
        prefix = "p4c1"
        restore_bridge = False
        try:
            if not container_running(MEDRE_BRIDGE):
                self.not_run(name, "the MEDRE bridge container is not running")
                return
            restore_bridge = True
            checked_docker("stop", MEDRE_BRIDGE)
            pre = self.preconditions(
                "MEDRE stopped, so companion A has no client attached"
            )
            if not pre["medre_stopped"]:
                self.not_run(
                    name,
                    "MEDRE did not stop, so no backlog could form",
                    {"preconditions": pre},
                )
                return
            if not pre["companion_a_client_free"]:
                self.not_run(
                    name,
                    "companion A still had a client attached, so no backlog could form",
                    {"preconditions": pre},
                )
                return
            a_rx_before = container_logs(REPEATER_A).count("RX GRP_TXT")
            send = peer_send(self.profile, count, prefix, settle=5.0)
            accepted = int(send.get("accepted_count") or 0)
            rows, repeater_state = self.repeater_queue(REPEATER_A, prefix)
            mine = sent_markers(send)
            persisted_count, persisted_indices = count_nonce_rows(rows, only=mine)
            persisted_report = ordering_report(persisted_indices)
            checked_docker("start", MEDRE_BRIDGE)
            self.wait_for(lambda: container_running(MEDRE_BRIDGE), 90)
            # The drain wait is bounded and its result is OBSERVED: a
            # duplicate count read from a snapshot taken while the drain
            # was still running would miss a late duplicate.
            drained = self.wait_for(
                lambda: len(self.medre_events(prefix, only=mine)) >= persisted_count,
                timeout=180,
                interval=3.0,
            )
            mine = sent_markers(send)
            events = self.medre_events(prefix, only=mine)
            markers = [
                marker
                for marker in (
                    nonce_marker(json.dumps(event, sort_keys=True)) for event in events
                )
                if marker is not None and marker in mine
            ]
            report = ordering_report(markers)
            a_rx_after = container_logs(REPEATER_A).count("RX GRP_TXT")
            failures: list[str] = []
            judgement = drain_judgement(
                drained=drained,
                delivered_distinct=report["distinct"],
                expected_distinct=persisted_count,
                bound_s=180.0,
                duplicate_arrivals=report["duplicate_arrivals"],
            )
            if not judgement["drain_finished"]:
                failures.append(judgement["reason"])
            if send.get("pass") is not True or accepted != count or len(mine) != count:
                failures.append(
                    "the peer did not accept the complete requested workload"
                )
            if persisted_count == 0:
                failures.append(
                    "the repeater persisted no nonce-bearing message "
                    "while no client was attached"
                )
            if set(persisted_indices) != mine or set(markers) != mine:
                failures.append(
                    "the persisted and delivered markers must match the accepted batch"
                )
            if report["distinct"] != persisted_count:
                failures.append(
                    f"MEDRE recorded {report['distinct']} of the "
                    f"{persisted_count} persisted nonces"
                )
            if report["duplicate_arrivals"]:
                failures.append(
                    f"MEDRE recorded {report['duplicate_arrivals']} duplicate arrivals"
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
                    "peer_accepted_sends": accepted,
                    "persisted_at_companion": persisted_count,
                    "persisted_report": persisted_report,
                    "drained_at_medre": report["arrivals"],
                    "drain_report": report,
                    "drain_finished": judgement["drain_finished"],
                    "duplicate_judgement": judgement["duplicate_judgement"],
                    "missing_nonce_indices": missing_indices(
                        markers, sent_markers(send)
                    ),
                    "repeater_rx_group_text_delta": a_rx_after - a_rx_before,
                    "repeater_queue_total": repeater_state.get(
                        "companion_message_total"
                    ),
                    "probe": send,
                    "note": (
                        "MEDRE's meshcore adapter dedups inbound packets by native "
                        "message id, so the client-level duplicate count here is a "
                        "REGRESSION counter over distinct canonical events; the wire "
                        "truth is the repeater's own RX count and persisted rows."
                    ),
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.not_run(name, f"{type(exc).__name__}: {exc}")
        finally:
            if restore_bridge and not container_running(MEDRE_BRIDGE):
                try:
                    checked_docker("start", MEDRE_BRIDGE)
                except (RuntimeError, subprocess.SubprocessError) as exc:
                    self.not_run(name, f"could not restore the MEDRE bridge: {exc}")

    def case_c2(self, backlog: int = 80, live: int = 20) -> None:
        name = "c2-backlog-with-live"
        back_prefix = "p4c2b"
        live_prefix = "p4c2l"
        # The DRAIN-SLOWING MECHANISM, this case only: the bridge MEDRE's
        # client link runs through the fault splice with a mild per-chunk
        # delay (250 ms - far below the 2 s fetch timeout; the latency-under
        # case passes at 900 ms), so the pre-queued backlog's fetch-bound
        # drain (~2 s undelayed for 80 messages) lasts tens of seconds while
        # the live traffic, sent on the radio side through companion B, is
        # not delayed.  The bridge MEDRE's config is pointed at the splice
        # for this case only and restored afterwards; the splice is removed.
        delay_ms = 250
        bridge_config = LAB_ROOT / "lab/state/config/medre-openhop-bridge.yaml"
        restore_bridge = False
        splice_up = False
        config_backup = None
        live_sender: PeerSender | None = None
        sampler: LiveArrivalSampler | None = None
        payload: dict = {}
        try:
            if not container_running(MEDRE_BRIDGE):
                raise CaseNotRun("the MEDRE bridge container is not running")
            restore_bridge = True
            checked_docker("stop", MEDRE_BRIDGE)
            pre = self.preconditions(
                "MEDRE stopped, so companion A has no client attached"
            )
            if not pre["medre_stopped"]:
                raise CaseNotRun(
                    "MEDRE did not stop, so no backlog could form",
                    {"preconditions": pre},
                )
            if not pre["companion_a_client_free"]:
                raise CaseNotRun(
                    "companion A still had a client attached, so no backlog could form",
                    {"preconditions": pre},
                )
            back_send = peer_send(self.profile, backlog, back_prefix, settle=3.0)
            back_markers = sent_markers(back_send)
            rows, _ = self.repeater_queue(REPEATER_A, back_prefix)
            persisted_count, persisted_markers = count_nonce_rows(
                rows, only=back_markers
            )
            # Wire the client link through the splice BEFORE MEDRE starts:
            # the client resolves the peer's name once, at connect time.
            self.start_splice({"delay_ms": delay_ms})
            splice_up = True
            if not self.wait_for(lambda: container_running(PROXY), 60, interval=1.0):
                raise CaseNotRun("the fault splice did not start")
            config_backup = bridge_config.read_text(encoding="utf-8")
            patched = point_bridge_config_at_splice(config_backup)
            if patched == config_backup:
                raise CaseNotRun(
                    "the bridge config's meshcore block did not match; the "
                    "splice link could not be wired"
                )
            atomic_write_text(bridge_config, patched)
            checked_docker("start", MEDRE_BRIDGE)
            self.wait_for(lambda: container_running(MEDRE_BRIDGE), 90)
            # The live batch must OVERLAP the drain in time: it starts at the
            # FIRST observed backlog delivery, while the delayed drain is
            # still pulling the backlog across.  The FIFO companion queue
            # then delivers the live messages after the backlog, in arrival
            # order - which is exactly the order contract the verdict
            # asserts.
            live_armed_at = None
            deadline = time.monotonic() + 600
            # The A-SIDE arrival evidence: repeater A's OWN queue rows are
            # sampled WHILE the drain runs, because the repeater deletes a
            # row as soon as the client takes it.  A single snapshot at the
            # end would miss every live row the drain already consumed, and
            # the peer send acknowledgement only proves that companion B
            # took the packet - not that companion A admitted it.
            #
            # The sampler is armed BEFORE the live batch goes out: a live
            # packet that reached companion A before the first sample
            # would have no evidence at all.
            queue_reader = RepeaterRowReader(REPEATER_A)
            sampler = LiveArrivalSampler(
                lambda: queue_reader.read(live_prefix),
                interval=2.0,
            )
            while time.monotonic() < deadline:
                if len(self.medre_events(back_prefix, only=back_markers)) > 0:
                    live_armed_at = time.time()
                    sampler.start()
                    live_sender = PeerSender()
                    live_sender.start(
                        peer_send_command(
                            self.profile, live, live_prefix, 8.0, "openhop-repeater-b"
                        )
                    )
                    break
                time.sleep(0.5)
            if live_sender is None:
                raise CaseNotRun(
                    "no backlog delivery was observed at MEDRE; no live "
                    "traffic to overlap the drain with"
                )
            # The backlog keeps draining while the live batch sends.  The
            # wait is bounded and its result is OBSERVED: the duplicate
            # judgement may only be a PASS on a drain that finished.
            backlog_drained = self.wait_for(
                lambda: len(self.medre_events(back_prefix, only=back_markers))
                >= persisted_count,
                timeout=300,
                interval=2.0,
            )
            # The live batch must be COMPLETE before the markers are read,
            # or the delivery waits and the recorded order would miss the
            # batch's late messages.
            live_send = live_sender.collect(timeout=600)
            # The ACCEPTED markers are the workload that had to arrive:
            # a marker the peer never got accepted was never on the air.
            live_markers_sent = accepted_markers(live_send)
            live_accepted = int(live_send.get("accepted_count") or 0)
            # The whole drain - backlog AND live - must finish before the
            # arrival snapshot is judged: a snapshot taken while the drain
            # still runs can miss a duplicate that arrives later.
            live_drained = self.wait_for(
                lambda: len(self.medre_events(back_prefix, only=back_markers))
                + len(self.medre_events(live_prefix, only=live_markers_sent))
                >= persisted_count + live_accepted,
                timeout=180,
                interval=3.0,
            )
            drained = backlog_drained and live_drained
            live_arrivals = sampler.stop()
            sampler = None
            # The REQUESTED workload is the contract: the case expects every
            # requested live message to arrive, so a peer that accepted
            # fewer than it was asked to send is a FAILURE of the case, not
            # a smaller workload that quietly passes.
            expected_distinct = backlog + live
            failures: list[str] = []
            if live_send.get("pass") is not True:
                failures.append("the peer did not accept the complete live batch")
            failures += live_workload_failures(
                requested=live,
                accepted=live_accepted,
                reported_markers=len(live_markers_sent),
            )
            # The backlog's arrival stamps at MEDRE and the live markers'
            # A-SIDE arrival stamps are the overlap evidence.  The peer's
            # send acknowledgement is recorded as information only.
            mine = back_markers | live_markers_sent
            events = self.medre_events("p4c2", only=mine)
            markers = [
                marker
                for marker in (
                    nonce_marker(json.dumps(event, sort_keys=True)) for event in events
                )
                if marker is not None and marker in mine
            ]
            report = ordering_report(markers)
            backlog_arrival_stamps = [
                stamp
                for event in events
                if nonce_marker(json.dumps(event, sort_keys=True)) in back_markers
                and (stamp := wall_timestamp(event.get("created_at"))) is not None
            ]
            # A live marker SENT WHILE THE DRAIN STILL RAN must carry an
            # A-SIDE arrival stamp: it is a marker the overlap claim
            # covers, and its queue row lives across the drain's fetch
            # cycles, well inside the sampler's cadence.  A live marker
            # SENT after the last backlog delivery was recorded at MEDRE
            # cannot overlap the drain - the FIFO queue is empty by then,
            # so the client takes the row within one fetch cycle, faster
            # than the sampler's cadence, and no rig can retain that
            # evidence - so demanding a stamp for it would fail healthy
            # runs on an observation the case's own pacing makes
            # impossible.  Its delivery is still judged in full by the
            # workload, order and duplicate legs.  A send with no
            # parseable start time stays subject to the stamp rule: the
            # boundary must fail closed.
            live_send_started: dict[str, float] = {}
            for entry in live_send.get("sends") or []:
                if entry.get("accepted") is not True:
                    continue
                started = wall_timestamp(entry.get("started_at"))
                if entry.get("nonce") is not None:
                    live_send_started[entry["nonce"]] = (
                        started if started is not None else float("-inf")
                    )
            drain_end = max(backlog_arrival_stamps) if backlog_arrival_stamps else None
            if drain_end is None:
                overlap_markers = set(live_markers_sent)
            else:
                overlap_markers = {
                    marker
                    for marker in live_markers_sent
                    if live_send_started.get(marker, float("-inf")) < drain_end
                }
            sent_after_drain = sorted(set(live_markers_sent) - overlap_markers)
            # An overlap-eligible marker without an A-SIDE arrival stamp
            # was never observed arriving at companion A, so the overlap
            # in time cannot be proven for it; the case fails with the
            # missing markers named rather than shrinking the counts.
            failures += live_evidence_failures(overlap_markers, live_arrivals)
            missing = missing_live_arrivals(overlap_markers, live_arrivals)
            if (
                back_send.get("pass") is not True
                or len(back_markers) != backlog
                or persisted_count != backlog
                or set(persisted_markers) != back_markers
            ):
                failures.append(
                    "the case needs a full persisted backlog before MEDRE starts"
                )
            live_markers = [
                marker
                for marker in (
                    nonce_marker(json.dumps(event, sort_keys=True))
                    for event in self.medre_events(live_prefix, only=live_markers_sent)
                )
                if marker is not None and marker in live_markers_sent
            ]
            live_report = ordering_report(live_markers)
            live_a_side_stamps = [
                live_arrivals[marker]
                for marker in sorted(live_markers_sent)
                if marker in live_arrivals
            ]
            peer_send_stamps = [
                stamp
                for entry in live_send.get("sends") or []
                if entry.get("accepted") is True
                and (stamp := wall_timestamp(entry.get("finished_at"))) is not None
            ]
            overlap = backlog_live_overlap_report(
                backlog_arrival_stamps, live_a_side_stamps
            )
            order = backlog_live_order_report(markers, back_markers, live_markers_sent)
            failures += backlog_with_live_failures(
                delivered_distinct=report["distinct"],
                expected_distinct=expected_distinct,
                duplicate_arrivals=report["duplicate_arrivals"],
                arrival_order=markers,
                backlog_markers=back_markers,
                live_markers=live_markers_sent,
                backlog_arrival_stamps=backlog_arrival_stamps,
                live_accepted_stamps=live_a_side_stamps,
            )
            # The duplicate judgement is only conclusive on a drain that
            # FINISHED; otherwise the case must not report a PASS on it.
            judgement = drain_judgement(
                drained=drained,
                delivered_distinct=report["distinct"],
                expected_distinct=expected_distinct,
                bound_s=300.0,
                duplicate_arrivals=report["duplicate_arrivals"],
            )
            if not judgement["drain_finished"]:
                failures.append(judgement["reason"])
            payload = {
                "case": name,
                "pass": not failures,
                "failures": failures,
                "preconditions": pre,
                "verdict_rule": (
                    "backlog-with-live verdict, three fail-closed "
                    "conditions: every backlog and live message delivered "
                    "exactly once with zero duplicates; OVERLAP IN TIME - "
                    "at least one live message ADMITTED BY COMPANION A "
                    "(its own queue row's created_at, sampled while the "
                    "drain runs) before the last backlog delivery was "
                    "recorded at MEDRE, with a margin of at least 5 s "
                    "(overlap_seconds = last backlog arrival minus first "
                    "A-side live arrival), because the FIFO companion "
                    "queue makes live traffic overlap the drain in time, "
                    "never in the recorded order; ARRIVAL ORDER PRESERVED "
                    "- no live marker recorded at MEDRE before the last "
                    "backlog marker, since a live message delivered ahead "
                    "of an older backlog message is out-of-order delivery, "
                    "a defect, not a proof. The live batch is the "
                    "REQUESTED workload: a peer that accepted fewer than "
                    "it was asked to send fails the case rather than "
                    "shrinking the workload. The overlap is made "
                    "deterministic by this case's own mechanism: the "
                    "bridge MEDRE's client link runs through the fault "
                    "splice with a 250 ms per-chunk delay (far below the "
                    "2 s fetch timeout; latency-under passes at 900 ms), "
                    "stretching the pre-queued backlog's fetch-bound drain "
                    "to tens of seconds while the radio-side live traffic "
                    "is not delayed; the live batch is armed at the FIRST "
                    "observed backlog delivery. The A-side stamp rule "
                    "covers the live markers sent while the drain ran: a "
                    "marker sent after the last backlog delivery at MEDRE "
                    "cannot overlap the drain (the queue is empty, so its "
                    "row lives one fetch cycle, under the sampler's "
                    "cadence), and its delivery is judged by the "
                    "workload, order and duplicate legs instead"
                ),
                "backlog_requested": backlog,
                "backlog_persisted": persisted_count,
                "live_requested": live,
                "live_accepted": live_accepted,
                "live_armed_at": stamp_to_iso(live_armed_at),
                "drain_delay_ms": delay_ms,
                "combined_report": report,
                "live_only_report": live_report,
                "overlap_report": {
                    **overlap,
                    "live_a_side_arrival_stamps": [
                        stamp_to_iso(stamp) for stamp in live_a_side_stamps
                    ],
                    "peer_send_acknowledgement_stamps": [
                        stamp_to_iso(stamp) for stamp in peer_send_stamps
                    ],
                    "peer_send_acknowledgement_note": (
                        "the peer's send acknowledgement is recorded as "
                        "information only: it proves that companion B took "
                        "the packet, not that companion A admitted it, so "
                        "it is not the overlap evidence"
                    ),
                },
                "a_side_arrival_evidence": {
                    "markers_with_evidence": len(live_arrivals),
                    "missing_markers": missing,
                    "sent_after_drain_markers": sent_after_drain,
                    "arrival_stamps": {
                        marker: stamp_to_iso(stamp)
                        for marker, stamp in sorted(live_arrivals.items())
                    },
                },
                "duplicate_judgement": judgement["duplicate_judgement"],
                "drain_finished": judgement["drain_finished"],
                "backlog_drain_finished": backlog_drained,
                "live_arrival_samples": len(live_arrivals),
                "order_report": order,
                "backlog_send": back_send,
                "live_send": live_send,
            }
        except CaseNotRun as stop:
            payload = {
                "case": name,
                "pass": False,
                "status": "NOT RUN",
                "reason": stop.reason,
                **stop.extra,
            }
        except Exception as exc:  # pragma: no cover - defensive
            payload = {
                "case": name,
                "pass": False,
                "status": "NOT RUN",
                "reason": f"{type(exc).__name__}: {exc}",
            }
        finally:
            # Every cleanup duty runs on its own: a failure in one must not
            # skip the others, and the failures are reported together.
            duties: list[tuple[str, Callable[[], None]]] = []
            if sampler is not None:
                duties.append(("stop the A-side sampler", sampler.stop))
            if live_sender is not None:
                duties.append(("close the live sender", live_sender.close))
            if config_backup is not None:
                duties.append(
                    (
                        "restore the bridge config",
                        lambda: atomic_write_text(bridge_config, config_backup),
                    )
                )
            if splice_up:
                duties.append(("remove the fault splice", self.remove_splice))
            if restore_bridge:
                duties.append(
                    (
                        "restore the MEDRE bridge",
                        lambda: self._restore_bridge(config_backup is not None),
                    )
                )
            cleanup_failures = collect_cleanup_failures(duties)
            if cleanup_failures:
                payload = dict(payload)
                payload["cleanup_failures"] = cleanup_failures
                payload["pass"] = False
                payload["status"] = "FAIL"
                payload["failures"] = list(payload.get("failures") or []) + [
                    f"cleanup failed: {failure}" for failure in cleanup_failures
                ]
        self.write_case(name, payload)

    def _restore_bridge(self, config_was_patched: bool) -> None:
        """Bring the bridge MEDRE back the way the case found it.

        The config was repointed at the splice for this case, so the
        restored config only takes effect after a restart.
        """
        if not container_running(MEDRE_BRIDGE):
            checked_docker("start", MEDRE_BRIDGE)
            return
        if config_was_patched:
            checked_docker("restart", MEDRE_BRIDGE, timeout=300)

    def case_c3(self, count: int = 10) -> None:
        name = "c3-client-sync-during-persist"
        prefix = "p4c3"
        lock_proc = None
        try:
            if not container_running(MEDRE_BRIDGE):
                self.not_run(name, "the MEDRE bridge container is not running")
                return
            pre = self.preconditions(
                "MEDRE stays attached to companion A while the store is locked"
            )
            if not container_running(MEDRE_BRIDGE):
                self.not_run(name, "the MEDRE bridge container is not running")
                return
            # Hold an EXCLUSIVE lock on the repeater's SQLite store from
            # inside the repeater container: the persist path and the
            # client's sync path then contend for the same database.
            lock_started = time.monotonic()
            lock_started_wall = time.time()
            lock_proc = hold_exclusive_lock(45, release_on_close=True)
            if lock_proc is None:
                self.not_run(name, "the repeater's SQLite store could not be locked")
                return
            send = peer_send(self.profile, count, prefix, settle=3.0)
            mine = sent_markers(send)
            self.wait_for(
                lambda: len(self.medre_events(prefix, only=mine)) >= 1,
                timeout=60,
                interval=2.0,
            )
            events = self.medre_events(prefix, only=mine)
            markers = [
                marker
                for marker in (
                    nonce_marker(json.dumps(event, sort_keys=True)) for event in events
                )
                if marker is not None and marker in mine
            ]
            observed_while_locked = lock_proc.poll() is None and bool(markers)
            assert lock_proc.stdin is not None
            lock_proc.stdin.close()
            try:
                lock_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                lock_proc.kill()
                lock_proc.wait()
                raise
            lock_proc = None
            lock_released_wall = time.time()
            lock_hold_seconds = time.monotonic() - lock_started
            # The operations that actually contended, from the repeater's
            # own log inside the observed lock window: a persist the
            # locked store rejected, and a client sync whose persisted-
            # queue read failed. Without these the case could pass with
            # its premise false (a lock the store never noticed).
            repeater_log = container_logs(REPEATER_A, timestamps=True)
            contention = lock_window_contention(
                repeater_log, lock_started_wall, lock_released_wall
            )
            lock_errors = [
                line
                for line in repeater_log.splitlines()
                if "locked" in line.lower() or "database is locked" in line.lower()
            ][-5:]
            # Both stores at a COMMON settled boundary: reads repeat until
            # one observation pair covers the batch with no marker on both
            # sides on two consecutive reads, so a transfer in flight
            # between the two reads cannot classify a normal delivery as
            # a duplicate. The final observation keeps the existing
            # accounting when the boundary never settles.
            boundary = settled_store_boundary(
                lambda: [
                    marker
                    for event in self.medre_events(prefix, only=mine)
                    if (marker := nonce_marker(json.dumps(event, sort_keys=True)))
                    in mine
                ],
                lambda: count_nonce_rows(
                    self.repeater_queue(REPEATER_A, prefix)[0], only=mine
                )[1],
                mine,
            )
            markers = boundary["delivered"]
            persisted = boundary["preserved"]
            persisted_count = len(persisted)
            report = ordering_report(markers)
            failures: list[str] = []
            # The duplicate count is only conclusive on a boundary that
            # SETTLED: a boundary that never settled was read while the
            # transfer was still in flight.
            judgement = drain_judgement(
                drained=boundary["settled"],
                delivered_distinct=report["distinct"],
                expected_distinct=len(mine),
                bound_s=120.0,
                duplicate_arrivals=report["duplicate_arrivals"],
            )
            if not observed_while_locked:
                failures.append("no delivery was observed while the lock was held")
            if not contention["persist_rejections"]:
                failures.append(
                    "no companion persist operation was rejected by the "
                    "locked store inside the lock window"
                )
            if not boundary["settled"]:
                failures.append(
                    "the two stores did not reach a settled accounting boundary"
                )
            if len(persisted) != len(set(persisted)):
                failures.append("duplicate markers remained in the companion queue")
            if set(markers) | set(persisted) != mine:
                failures.append(
                    "delivered and preserved messages do not cover the accepted batch"
                )
            if judgement["drain_finished"] and report["duplicate_arrivals"]:
                failures.append(
                    "a marker was delivered twice or remained queued after delivery"
                )
            elif set(markers) & set(persisted):
                failures.append("a marker remained queued after delivery")
            if not send.get("accepted_count"):
                failures.append(
                    "the peer sent no accepted message while the store was locked"
                )
            # Use MEDRE's recorded arrival order across both queue tiers,
            # judged over the WHOLE sequence like c1's report: any newer
            # index ahead of an older one is out-of-order delivery, not
            # just an inversion among the first two.
            order = [nonce_index(marker) for marker in markers]
            ordering_verdict = (
                "PASS" if report["out_of_order_arrivals"] == 0 else "FAIL"
            )
            if report["out_of_order_arrivals"]:
                failures.append(
                    f"{report['out_of_order_arrivals']} arrival(s) were out of "
                    f"order: indices {order}"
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
                    "arrived_at_medre": report["arrivals"],
                    "distinct_at_medre": report["distinct"],
                    "duplicate_arrivals": report["duplicate_arrivals"],
                    "duplicate_judgement": judgement["duplicate_judgement"],
                    "drain_finished": judgement["drain_finished"],
                    "arrival_order_indices": order,
                    "out_of_order_arrivals": report["out_of_order_arrivals"],
                    "ordering_verdict": ordering_verdict,
                    "ordering_note": "Indices show the recorded arrival order.",
                    "persisted_after_unlock": persisted_count,
                    "lock_hold_seconds": lock_hold_seconds,
                    "lock_window": {
                        "started_at": lock_started_wall,
                        "released_at": lock_released_wall,
                    },
                    "store_contention": contention,
                    "store_boundary": {
                        "settled": boundary["settled"],
                        "observations": boundary["observations"],
                        "boundary_at": boundary["boundary_at"],
                        "boundary_note": (
                            "both stores were re-read until two consecutive "
                            "observations covered the batch with no marker on "
                            "both sides, so no transfer was in flight at the "
                            "accounting boundary"
                        ),
                    },
                    "repeater_lock_error_lines": lock_errors,
                    "probe": send,
                    "note": (
                        "The repeater's SQLite store was held under an EXCLUSIVE "
                        "lock for 45 s while the message arrived and the client "
                        "synced; the counts above are what survived that "
                        "contention. The contention evidence names the persist "
                        "attempts the locked store rejected and the syncs whose "
                        "persisted-queue read failed, with their observed "
                        "timestamps."
                    ),
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.not_run(name, f"{type(exc).__name__}: {exc}")
        finally:
            if lock_proc is not None:
                release_lock(lock_proc, 50)

    def case_c4(self) -> None:
        name = "c4-replaced-client"
        needle = f"p4c4{uuid.uuid4().hex[:8]}"
        restore_bridge = False
        try:
            if not all(container_running(name) for name in (REPEATER_A, REPEATER_B)):
                self.not_run(name, "both repeaters must be running")
                return
            restore_bridge = container_running(MEDRE_BRIDGE)
            if restore_bridge:
                checked_docker("stop", MEDRE_BRIDGE)
            baseline = container_logs(REPEATER_B).count("evicting previous connection")
            # A bounded SDK handshake takes up to 20 s. Allow another
            # 5 s for the one-shot container to launch and signal readiness.
            ready_bound_s = 25.0
            # Send one packet after the replacement handshake. Cover the
            # 20 s SDK send, 5 s sender launch, and 2 s fetch deadline;
            # the replaced listener ends as soon as its socket closes.
            observation_bound_s = 27.0
            command = [
                "docker",
                "compose",
                "--profile",
                self.profile,
                "run",
                "--rm",
                "--no-deps",
                "--user",
                f"{os.getuid()}:{os.getgid()}",
                "-v",
                f"{PEER_PROBE}:/opt/openhop-peer-probe/openhop_peer_probe.py:ro",
            ]
            listener = [
                "openhop-bridge-probe",
                "python3",
                "/opt/openhop-peer-probe/openhop_peer_probe.py",
                "--mode",
                "listen",
                "--host-b",
                "openhop-repeater-b",
                "--port-b",
                "5000",
                "--needle",
                needle,
            ]
            with tempfile.TemporaryDirectory(dir=self.dir) as directory:
                peers = []
                try:
                    for role in ("first", "second"):
                        ready = Path(directory).resolve() / role
                        peer = subprocess.Popen(
                            [
                                *command,
                                "-v",
                                f"{ready.parent}:/case-ready",
                                *listener,
                                "--window",
                                str(
                                    ready_bound_s + 5
                                    if role == "first"
                                    else observation_bound_s
                                ),
                                "--ready-file",
                                f"/case-ready/{role}",
                            ],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                        )
                        peers.append(peer)
                        if not self.wait_for(
                            lambda: ready.is_file(), ready_bound_s, interval=0.25
                        ):
                            self.not_run(
                                name, f"the {role} client did not finish its handshake"
                            )
                            return
                    send = peer_send(
                        self.profile, 1, needle, host="openhop-repeater-a", timeout=30
                    )
                    reports = []
                    for peer in peers:
                        output, _ = peer.communicate(timeout=observation_bound_s + 5)
                        start = output.find("{")
                        # The REPLACED client's probe exits nonzero by
                        # design: its window ended because the connection
                        # was evicted, which is the outcome this case
                        # proves.  The JSON carries the eviction evidence,
                        # so it is read whatever the exit status is, and
                        # the exit status is recorded beside it.
                        report = {}
                        if start >= 0:
                            try:
                                report = json.loads(output[start:])
                            except ValueError:
                                report = {}
                        if isinstance(report, dict):
                            report["exit_status"] = peer.returncode
                        reports.append(report)
                finally:
                    for peer in peers:
                        if peer.poll() is None:
                            peer.kill()
                            peer.communicate()
            first, second = reports
            b_log = container_logs(REPEATER_B)
            eviction_count = b_log.count("evicting previous connection") - baseline
            failures = replacement_failures(first, second, send, eviction_count)
            self.write(
                name,
                {
                    "case": name,
                    "pass": not failures,
                    "failures": failures,
                    "replacing_client": second,
                    "replaced_client": first,
                    "repeater_b_eviction_lines": [
                        line for line in b_log.splitlines() if "evict" in line.lower()
                    ][-5:],
                    "probe": send,
                    "evictions_during_case": eviction_count,
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.not_run(name, f"{type(exc).__name__}: {exc}")
        finally:
            if restore_bridge and not container_running(MEDRE_BRIDGE):
                try:
                    checked_docker("start", MEDRE_BRIDGE)
                except (RuntimeError, subprocess.SubprocessError) as exc:
                    self.not_run(name, f"could not restore the MEDRE bridge: {exc}")

    def case_c5(self, count: int = 30) -> None:
        name = "c5-kill-mid-drain-one-in-flight"
        # The prefix is unique per run: the hold-state accounting must only
        # see THIS run's messages, never the stale rows an earlier run left
        # in the companion or MEDRE stores.
        prefix = f"p4c5{uuid.uuid4().hex[:8]}"
        restore_bridge = False
        fault_owned = False
        first_connect = re.compile(
            r"started \(mode=tcp, connected=True\)|reconnected successfully",
            re.IGNORECASE,
        )
        try:
            if not container_running(REPEATER_A):
                self.not_run(
                    name,
                    "repeater A is not running (bring the bridge profile up first)",
                )
                return
            # The fault MEDRE owns companion A for this case through the
            # splice, so the bridge MEDRE is stopped first (the companion
            # serves ONE client at a time) and restored at the end.
            if container_running(MEDRE_BRIDGE):
                restore_bridge = True
                checked_docker("stop", MEDRE_BRIDGE)
                if container_running(MEDRE_BRIDGE):
                    raise RuntimeError("bridge did not stop before fault client attach")
            fault_owned = True
            # A fault MEDRE left behind by an earlier run would hold
            # companion A's single client slot.  This run did not create
            # it, so compose removes it - compose owns the service.
            self.remove_stale_fault_medre()
            self.start_splice({})
            if not self.wait_for(lambda: container_running(PROXY), 60, interval=1.0):
                self.not_run(name, "the fault splice did not start")
                return
            if not self.start_fault_medre():
                self.not_run(name, "the fault MEDRE container did not start")
                return
            if not self.wait_for(
                lambda: first_connect.search(container_logs(MEDRE_FAULT)) is not None,
                120,
                interval=2.0,
            ):
                self.not_run(name, "the fault MEDRE never completed its first connect")
                return
            phasing_started = time.monotonic()
            phasing_at = time.time()
            fresh_probe_phasing = self.wait_for(
                lambda: scoped_log_line(
                    container_logs(MEDRE_FAULT, timestamps=True), PROBE_LINE, phasing_at
                ),
                C5_PROBE_PHASE_BOUND_S,
                interval=0.25,
            )
            if not fresh_probe_phasing:
                self.not_run(name, "no answered idle probe was observed before arming")
                return
            probe_wait_seconds = time.monotonic() - phasing_started
            armed_at = time.time()
            write_fault(
                FAULT_STATE_DIR / "fault.json",
                {"stall_server_to_client_on_request": True},
            )
            send = peer_send(self.profile, count, prefix, settle=5.0)
            mine = sent_markers(send)
            accepted = int(send.get("accepted_count") or 0)
            if send.get("pass") is not True or accepted != count or len(mine) != count:
                self.not_run(name, "the complete requested C5 batch was not accepted")
                return
            # The hold: with the first fetch's reply withheld, the companion
            # has popped exactly one message whose frame never left the
            # splice.  Messages may still be propagating when peer_send
            # returns, so WAIT (bounded) for the held state - the queue
            # holding exactly accepted - 1 of this run's markers - before
            # the first sample; the pump parks after the fetch window (2 s)
            # elapses with no traffic, so the queue must hold still, and
            # four samples spanning 7.5 s prove it stopped shrinking for
            # longer than two fetch windows while that one message was
            # outstanding.
            hold_wait_started = time.monotonic()
            hold_wait_seconds = None
            hold_deadline = time.monotonic() + 30.0
            queue_samples: list[int] = []
            sample_times: list[float] = []
            while time.monotonic() < hold_deadline:
                rows, _state = self.repeater_queue(REPEATER_A, prefix)
                held, _markers = count_nonce_rows(rows, only=mine)
                if hold_state_reached(held, accepted):
                    hold_wait_seconds = time.monotonic() - hold_wait_started
                    break
                time.sleep(1.0)
            if hold_wait_seconds is None:
                # The held state never arrived: record what the queue held
                # and refuse to judge - sampling a state that was never
                # reached would say nothing about the fault.
                rows, _state = self.repeater_queue(REPEATER_A, prefix)
                held, _markers = count_nonce_rows(rows, only=mine)
                self.not_run(
                    name,
                    f"the companion's queue never held exactly {accepted - 1} "
                    "of this run's messages within 30 s of the last send; "
                    "the held state cannot be sampled",
                    {
                        "queue_samples": [held],
                        "hold_wait_seconds": None,
                        "probe": send,
                    },
                )
                return
            for index in range(4):
                if index:
                    time.sleep(2.5)
                rows, _state = self.repeater_queue(REPEATER_A, prefix)
                held, _markers = count_nonce_rows(rows, only=mine)
                queue_samples.append(held)
                sample_times.append(time.time())
            hold_seconds = (
                sample_times[-1] - sample_times[0] if len(sample_times) > 1 else None
            )
            delivered_before_kill = len(
                self.medre_events(prefix, only=mine, container=MEDRE_FAULT)
            )
            # Kill MEDRE inside the held state.  The restart policy is
            # pinned to "no" for the kill: an unless-stopped container is
            # restarted by the daemon on a kill, which would race the
            # controlled restart below.
            checked_docker("update", "--restart=no", MEDRE_FAULT, timeout=120)
            kill_requested_at = time.time()
            checked_docker("kill", MEDRE_FAULT, timeout=120)
            killed_at = time.time()
            if (
                checked_docker("inspect", "-f", "{{.State.Running}}", MEDRE_FAULT)
                != "false"
            ):
                raise RuntimeError("MEDRE did not stop at the controlled kill")
            write_fault(FAULT_STATE_DIR / "fault.json", {})
            checked_docker("start", MEDRE_FAULT)
            run(
                ["docker", "update", "--restart=unless-stopped", MEDRE_FAULT],
                timeout=120,
            )
            if not self.wait_for(
                lambda: (
                    len(self.medre_events(prefix, only=mine, container=MEDRE_FAULT))
                    >= accepted - 1
                    and empty_reply_after(
                        container_logs(PROXY, timestamps=True), killed_at
                    )
                ),
                C5_RESTART_DRAIN_BOUND_S,
                interval=0.5,
            ):
                # The drain did not finish within its bound, so the
                # duplicate count would be read from an unfinished drain:
                # the case must not judge it at all.
                delivered = len(
                    self.medre_events(prefix, only=mine, container=MEDRE_FAULT)
                )
                self.not_run(
                    name,
                    "the restarted receive pump did not finish the held backlog",
                    {
                        "delivered_at_medre": delivered,
                        "expected_distinct": accepted - 1,
                        "duplicate_judgement": "NOT RUN",
                        "drain_finished": False,
                        "probe": send,
                    },
                )
                return
            events = self.medre_events(prefix, only=mine, container=MEDRE_FAULT)
            markers = [
                marker
                for marker in (
                    nonce_marker(json.dumps(event, sort_keys=True)) for event in events
                )
                if marker is not None and marker in mine
            ]
            report = ordering_report(markers)
            rows, _state = self.repeater_queue(REPEATER_A, prefix)
            preserved_count, _ = count_nonce_rows(rows, only=mine)
            missing = missing_indices(markers, mine)
            failures = kill_mid_drain_failures(
                accepted=accepted,
                delivered_distinct=report["distinct"],
                duplicate_wakes=report["duplicate_arrivals"],
                preserved_distinct=preserved_count,
                missing=missing,
                delivered_before_kill=delivered_before_kill,
                queue_samples=queue_samples,
                hold_seconds=hold_seconds,
            )
            withheld = withheld_markers(
                container_logs(PROXY, timestamps=True),
                armed_at=armed_at,
                killed_at=kill_requested_at,
            )
            if len(missing) != 1 or withheld != missing:
                failures.append(
                    "the splice did not record exactly the missing message as withheld"
                )
            self.write(
                name,
                {
                    "case": name,
                    "pass": not failures,
                    "failures": failures,
                    "armed_at": time.strftime(
                        "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(armed_at)
                    ),
                    "killed_at": time.strftime(
                        "%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(killed_at)
                    ),
                    "hold_seconds": hold_seconds,
                    "hold_wait_seconds": hold_wait_seconds,
                    "requested_messages": count,
                    "peer_accepted_sends": accepted,
                    "queue_samples_during_hold": queue_samples,
                    "fresh_probe_phasing": fresh_probe_phasing,
                    "probe_wait_seconds": probe_wait_seconds,
                    "splice_log_tail": (
                        run(["docker", "logs", PROXY], timeout=60)[1][-1500:]
                        if container_running(PROXY)
                        else None
                    ),
                    "delivered_before_kill": delivered_before_kill,
                    "in_flight_at_kill": len(withheld),
                    "withheld_markers": withheld,
                    "kill_to_arm_seconds": (
                        killed_at - armed_at if accepted > 0 else None
                    ),
                    "drain_report": report,
                    "preserved_after_restart": preserved_count,
                    "missing_nonce_indices": missing_indices(markers, mine),
                    "probe": send,
                    "verdict_rule": (
                        "killed-with-one-in-flight verdict: the splice "
                        "withholds replies from the first client->server "
                        "request after the arm, so the companion pops exactly "
                        "one message whose frame never reaches MEDRE; the "
                        "queue must hold still across the hold (longer than "
                        "two 2 s fetch windows) with nothing delivered, then "
                        "MEDRE is killed inside that state and restarted; "
                        "exactly the backlog's first message is missing, "
                        "every other accepted message is delivered exactly "
                        "once, nothing is preserved at the companion "
                        "afterwards, and zero duplicates occur"
                    ),
                    "note": (
                        "The fault MEDRE ran behind the fault splice so the "
                        "drain could be held with one message outstanding. "
                        "MEDRE's store survives the kill (its state volume "
                        "persists), so the restarted process re-drains what "
                        "the companion still holds. The duplicate count is "
                        "over distinct canonical events, because MEDRE's "
                        "meshcore adapter dedups inbound packets by native "
                        "message id."
                    ),
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.not_run(name, f"{type(exc).__name__}: {exc}")
        finally:
            # Leave the rig as the case found it: the splice and its MEDRE
            # instance go, the fault file clears, and the bridge MEDRE
            # (stopped at the start of the case) runs again.
            cleanup = []
            if fault_owned:
                cleanup.append(
                    (
                        "clear fault",
                        lambda: write_fault(FAULT_STATE_DIR / "fault.json", {}),
                    )
                )
                if MEDRE_FAULT in self.owned_containers:
                    # The fault MEDRE this run started is removed by its
                    # recorded id, so a container that took the name
                    # afterwards is refused.
                    cleanup.append(("remove fault MEDRE", self.remove_fault_medre))
                else:
                    # This run never started one: compose removes the
                    # leftover, which owns the service.
                    cleanup.append(
                        ("remove stale fault MEDRE", self.remove_stale_fault_medre)
                    )
                cleanup.append(("remove splice", self.remove_splice))
            if restore_bridge:
                cleanup.append(
                    ("restore bridge", lambda: checked_docker("start", MEDRE_BRIDGE))
                )
            failures = collect_cleanup_failures(cleanup)
            if failures:
                # The case's own measurement must not be lost: the cleanup
                # failure is folded into the file the case already wrote.
                self.amend_case(
                    name,
                    {
                        "cleanup_failures": failures,
                        "reason": "cleanup failed: " + "; ".join(failures),
                    },
                )

    def case_c6(self, count: int = 20) -> None:
        name = "c6-repeater-restart-persisted-queue"
        prefix = "p4c6"
        restore_bridge = False
        try:
            if not container_running(MEDRE_BRIDGE):
                self.not_run(name, "the MEDRE bridge container is not running")
                return
            restore_bridge = True
            checked_docker("stop", MEDRE_BRIDGE)
            pre = self.preconditions(
                "MEDRE stopped, so companion A has no client attached"
            )
            if not pre["medre_stopped"]:
                self.not_run(
                    name,
                    "MEDRE did not stop, so no backlog could form",
                    {"preconditions": pre},
                )
                return
            if not pre["companion_a_client_free"]:
                self.not_run(
                    name,
                    "companion A still had a client attached, so no backlog could form",
                    {"preconditions": pre},
                )
                return
            send = peer_send(self.profile, count, prefix, settle=3.0)
            mine = sent_markers(send)
            rows, _ = self.repeater_queue(REPEATER_A, prefix)
            persisted_before, indices_before = count_nonce_rows(rows, only=mine)
            restart_repeater(REPEATER_A)
            time.sleep(3)
            rows_after, _ = self.repeater_queue(REPEATER_A, prefix)
            persisted_after, indices_after = count_nonce_rows(rows_after, only=mine)
            checked_docker("start", MEDRE_BRIDGE)
            self.wait_for(lambda: container_running(MEDRE_BRIDGE), 90)
            # The drain wait is bounded and its result is OBSERVED: a
            # duplicate count read from a snapshot taken while the drain
            # was still running would miss a late duplicate.
            drained = self.wait_for(
                lambda: len(self.medre_events(prefix, only=mine)) >= persisted_after,
                timeout=180,
                interval=3.0,
            )
            events = self.medre_events(prefix, only=mine)
            markers = [
                marker
                for marker in (
                    nonce_marker(json.dumps(event, sort_keys=True)) for event in events
                )
                if marker is not None and marker in mine
            ]
            report = ordering_report(markers)
            failures: list[str] = []
            judgement = drain_judgement(
                drained=drained,
                delivered_distinct=report["distinct"],
                expected_distinct=persisted_after,
                bound_s=180.0,
                duplicate_arrivals=report["duplicate_arrivals"],
            )
            if not judgement["drain_finished"]:
                failures.append(judgement["reason"])
            if (
                send.get("pass") is not True
                or len(mine) != count
                or persisted_before != count
                or set(indices_before) != mine
                or set(indices_after) != mine
                or set(markers) != mine
            ):
                failures.append(
                    "the accepted marker set must survive restart and reach MEDRE"
                )
            if persisted_after != persisted_before:
                failures.append(
                    f"the persisted queue changed across the restart: "
                    f"{persisted_before} -> {persisted_after}"
                )
            if report["distinct"] != persisted_after:
                failures.append(
                    f"MEDRE recorded {report['distinct']} of the "
                    f"{persisted_after} persisted nonces"
                )
            if report["duplicate_arrivals"]:
                failures.append(
                    f"{report['duplicate_arrivals']} duplicate "
                    f"arrivals after the restart"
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
                    "persisted_before_restart": persisted_before,
                    "persisted_after_restart": persisted_after,
                    "drain_report": report,
                    "drain_finished": judgement["drain_finished"],
                    "duplicate_judgement": judgement["duplicate_judgement"],
                    "missing_nonce_indices": missing_indices(
                        markers, sent_markers(send)
                    ),
                    "probe": send,
                },
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.not_run(name, f"{type(exc).__name__}: {exc}")
        finally:
            if restore_bridge and not container_running(MEDRE_BRIDGE):
                try:
                    checked_docker("start", MEDRE_BRIDGE)
                except (RuntimeError, subprocess.SubprocessError) as exc:
                    self.not_run(name, f"could not restore the MEDRE bridge: {exc}")


CASES = {
    "c1": "case_c1",
    "c2": "case_c2",
    "c3": "case_c3",
    "c4": "case_c4",
    "c5": "case_c5",
    "c6": "case_c6",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--evidence-dir", default=str(LAB_ROOT / "lab/logs/openhop-backlog")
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

    matrix = Matrix(Path(args.evidence_dir), args.profile)
    if args.summary_only:
        summary = case_summary.build_summary(
            matrix.dir,
            prefix="c",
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
    # The summary is built from the EVIDENCE DIRECTORY, not from the cases
    # this invocation ran: re-running one case must not drop the other
    # cases from the summary.
    summary = case_summary.build_summary(
        matrix.dir,
        prefix="c",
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
