"""Read completion evidence already emitted by the lab fault splice."""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path


def private_evidence_dir(path: Path) -> int:
    """Create the evidence directory so no other user can read it.

    The evidence holds this run's measurements and lives outside Git by
    repo policy, so it must not be readable by another user: the
    directory is created with a restrictive umask AND its own mode is
    set, because the umask only covers the entries created AFTER it is
    set - a directory that already existed would keep its old mode.

    The mode is returned so the caller can record it.
    """
    previous = os.umask(0o077)
    try:
        path.mkdir(parents=True, exist_ok=True)
    finally:
        os.umask(previous)
    path.chmod(0o700)
    return path.stat().st_mode & 0o777


def log_time(line: str) -> float | None:
    stamp, separator, _ = line.partition(" ")
    if not separator or "T" not in stamp:
        return None
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


def empty_reply_after(log: str, since: float) -> bool:
    """Observe NO_MORE_MSGS on the latest connection with no newer fetch.

    The empty reply must answer the LATEST fetch the client made on
    that connection: a reply to an EARLIER fetch can arrive after a
    newer one was sent, and it then says nothing about the state of
    the newer fetch.  The connection therefore counts the fetches it
    made and the replies that answered them, and the queue reads empty
    only when every fetch was answered and the LAST answer was the
    empty reply.
    """
    connection = 0
    pending = 0
    last_answer_empty = False
    last_empty_at: float | None = None
    for line in log.splitlines():
        _, separator, message = line.partition(" ")
        if not separator or not message.startswith("{"):
            continue
        at = log_time(line)
        if at is None:
            continue
        try:
            frame = json.loads(message)
        except ValueError:
            continue
        if not isinstance(frame, dict):
            continue
        number = frame.get("connection")
        if type(number) is not int or number < connection:
            continue
        if number > connection:
            # A new connection starts from an unknown queue state.
            connection = number
            pending = 0
            last_answer_empty = False
            last_empty_at = None
        event = frame.get("event")
        if event == "c2s_frame" and frame.get("command") == "0x0a":
            # The client's fetch: it is answered by the next reply.
            pending += 1
            last_answer_empty = False
        elif event == "frame_forwarded" and frame.get("packet_type") in {
            "0x0a",
            "0x07",
            "0x08",
            "0x10",
            "0x11",
        }:
            pending = max(0, pending - 1)
            if frame.get("packet_type") == "0x0a":
                last_answer_empty = True
                last_empty_at = at
            else:
                last_answer_empty = False
        elif event in {
            "closed_by_fault",
            "closed_by_fault_window",
            "connection_close",
        }:
            pending = 0
            last_answer_empty = False
            last_empty_at = None
    return (
        pending == 0
        and last_answer_empty
        and last_empty_at is not None
        and last_empty_at >= since
    )


def reconnect_after(log: str, since: float) -> bool:
    """Recognize successful recovery after the scoped fault ends."""
    return scoped_log_line(log, "reconnected successfully", since)


def scoped_log_line(log: str, text: str, since: float) -> bool:
    """Match protocol evidence emitted at or after an arm time."""
    return any(
        text in line and (at := log_time(line)) is not None and at >= since
        for line in log.splitlines()
    )


_deadline: ContextVar[float | None] = ContextVar("observation_deadline", default=None)


def command_budget(limit: float) -> float:
    """Keep nested Docker reads inside the active observation window."""
    deadline = _deadline.get()
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("observation deadline", limit)
    return min(limit, remaining)


def wait_until(predicate: Callable[[], bool], timeout: float, interval: float) -> bool:
    previous = _deadline.get()
    deadline = time.monotonic() + timeout
    if previous is not None:
        deadline = min(previous, deadline)
    token = _deadline.set(deadline)
    try:
        while time.monotonic() < deadline:
            try:
                if predicate():
                    return time.monotonic() <= deadline
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    return False
                raise
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
        return False
    finally:
        _deadline.reset(token)


def bridge_adapters_ready(log: str) -> bool:
    """Read each adapter's latest connection transition in process log order."""
    meshcore = meshtastic = False
    for line in log.splitlines():
        if "MeshCoreSession openhop-a" in line:
            if any(
                word in line
                for word in (
                    "SDK disconnected",
                    "retiring connection",
                    "reconnect attempt",
                    "connected=False",
                )
            ):
                meshcore = False
            elif "connected=True)" in line or "reconnected successfully" in line:
                meshcore = True
        if "MeshtasticSession radio-c" in line:
            # Any transition that ENDS the radio session invalidates the
            # ready flag, not only the two wordings that were known when
            # this helper was written: a radio adapter that drops without
            # one of them would otherwise leave a stale ready flag and
            # let the proof proceed without a live radio link.
            if any(
                word in line
                for word in (
                    "connection lost",
                    "reconnect attempt",
                    "SDK disconnected",
                    "retiring connection",
                    "connected=False",
                    "closed",
                )
            ):
                meshtastic = False
            elif any(
                word in line
                for word in (
                    "started (mode=tcp)",
                    "reconnected after",
                    "initial connection became ready",
                )
            ):
                meshtastic = True
    return meshcore and meshtastic


def withheld_markers(log: str, *, armed_at: float, killed_at: float) -> list[str]:
    """Return markers in fully withheld replies on a request-stalled connection.

    A marker counts when the stall was open on its connection at the
    moment the frame was withheld.  The connection may close afterwards -
    the kill that ends the held state closes it, and so does the client's
    own designed retirement of a stalled link (unanswered probes) - and
    neither un-withholds the frame: the record of the withhold is the
    evidence, not the connection's lifetime at the end of the window.
    """
    opened: set[int] = set()
    markers: list[str] = []
    for line in log.splitlines():
        at = log_time(line)
        if at is None or not armed_at <= at <= killed_at:
            continue
        try:
            frame = json.loads(line.partition(" ")[2])
        except ValueError:
            continue
        if not isinstance(frame, dict) or type(frame.get("connection")) is not int:
            continue
        connection = frame["connection"]
        kind = frame.get("event")
        if kind == "request_stall_opened":
            opened.add(connection)
        elif kind == "connection_close":
            opened.discard(connection)
        elif (
            kind == "request_stall_frame_withheld"
            and connection in opened
            and frame.get("packet_type") in {"0x07", "0x08", "0x10", "0x11"}
            and isinstance(frame.get("marker"), str)
        ):
            markers.append(frame["marker"])
    return markers
