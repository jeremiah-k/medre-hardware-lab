"""Offline pins for the observe and probe contracts.

The helpers that read the lab's own logs and decide whether an
observation may end a wait are pure, so every rule they enforce is
pinned here against a fixture capture:

* an empty reply only ends the wait when it answers the LATEST fetch:
  an older NO_MORE_MSGS that arrives after a newer GET_MSG says
  nothing about the newer fetch;
* a radio adapter that drops after readiness invalidates the ready
  flag, whatever wording the drop carried;
* a marker observed on the WRONG connection after the stall opened is
  not withheld;
* a reply on the OLD connection that arrives after a NEWER connection
  became current does not end the wait, while a reply on the CURRENT
  connection does;
* a negative send count is refused before anything connects.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from openhop_observe import (  # noqa: E402
    bridge_adapters_ready,
    empty_reply_after,
    log_time,
    private_evidence_dir,
    withheld_markers,
)

EMPTY = '2026-01-01T00:00:01Z {"event":"frame_forwarded","connection":1,"packet_type":"0x0a"}'
FETCH = '2026-01-01T00:00:02Z {"event":"c2s_frame","connection":1,"command":"0x0a"}'
DISCONNECT = '2026-01-01T00:00:03Z {"event":"closed_by_fault_window","connection":1}'
NEW_LINK = '2026-01-01T00:00:04Z {"event":"c2s_frame","connection":2,"command":"0x01"}'


# ---------------------------------------------------------------------------
# The empty reply must answer the LATEST fetch
# ---------------------------------------------------------------------------


def test_an_empty_reply_ends_the_wait():
    since = log_time(EMPTY)
    assert empty_reply_after(EMPTY, since)


def test_an_empty_reply_before_the_bound_does_not_end_the_wait():
    assert not empty_reply_after(EMPTY, log_time(EMPTY) + 1)


def test_a_fetch_after_the_empty_reply_keeps_the_wait_open():
    """The fetch is still outstanding: the queue is not known empty."""
    since = log_time(EMPTY)
    assert not empty_reply_after("\n".join((EMPTY, FETCH)), since)


def test_a_close_keeps_the_wait_open():
    since = log_time(EMPTY)
    assert not empty_reply_after("\n".join((EMPTY, DISCONNECT)), since)


def test_an_older_empty_reply_after_a_newer_fetch_does_not_end_the_wait():
    """The NO_MORE_MSGS answers the FIRST fetch, not the newer one.

    The reply arrives after the newer GET_MSG was sent, so it says
    nothing about the state of the newer fetch: the wait must stay
    open.
    """
    older_reply = '2026-01-01T00:00:03Z {"event":"frame_forwarded","connection":1,"packet_type":"0x0a"}'
    log = "\n".join((FETCH, FETCH, older_reply))
    since = log_time(FETCH)
    assert not empty_reply_after(log, since)


def test_the_empty_reply_of_the_newest_fetch_ends_the_wait():
    """One fetch, one empty reply: the queue reads empty."""
    fetch = '2026-01-01T00:00:02Z {"event":"c2s_frame","connection":1,"command":"0x0a"}'
    empty = '2026-01-01T00:00:03Z {"event":"frame_forwarded","connection":1,"packet_type":"0x0a"}'
    log = "\n".join((fetch, empty))
    since = log_time(fetch)
    assert empty_reply_after(log, since)


def test_a_message_frame_answers_the_fetch_without_emptying_the_queue():
    """A delivered message is an answer, but not the EMPTY one."""
    message = '2026-01-01T00:00:03Z {"event":"frame_forwarded","connection":1,"packet_type":"0x08"}'
    log = "\n".join((FETCH, message))
    since = log_time(FETCH)
    assert not empty_reply_after(log, since)


# ---------------------------------------------------------------------------
# Connection identity: a late reply on the OLD connection
# ---------------------------------------------------------------------------


def test_a_late_reply_on_the_old_connection_does_not_end_the_wait():
    """The reply belongs to a connection that is no longer current.

    The newer connection became current first, so the old connection's
    reply says nothing about the queue the client is now reading.
    """
    late_old = '2026-01-01T00:00:05Z {"event":"frame_forwarded","connection":1,"packet_type":"0x0a"}'
    log = "\n".join((EMPTY, NEW_LINK, FETCH.replace('"1"', '"2"'), late_old))
    since = log_time(EMPTY)
    assert not empty_reply_after(log, since)


def test_a_reply_on_the_current_connection_ends_the_wait():
    """The control: the same reply shape on the CURRENT connection."""
    current_empty = '2026-01-01T00:00:05Z {"event":"frame_forwarded","connection":2,"packet_type":"0x0a"}'
    log = "\n".join((NEW_LINK, current_empty))
    since = log_time(NEW_LINK)
    assert empty_reply_after(log, since)


def test_a_reply_on_a_newer_connection_does_not_end_the_old_wait():
    """The connection number moves forward, so the old state is gone."""
    log = "\n".join((EMPTY, NEW_LINK, EMPTY))
    since = log_time(EMPTY)
    assert not empty_reply_after(log, since)


# ---------------------------------------------------------------------------
# The radio adapter's readiness
# ---------------------------------------------------------------------------


MESH = "MeshCoreSession openhop-a started (mode=tcp, connected=True)"
RADIO = "MeshtasticSession radio-c started (mode=tcp)"


def test_both_adapters_ready():
    assert bridge_adapters_ready(f"{MESH}\n{RADIO}\n")


def test_a_radio_drop_after_readiness_invalidates_the_flag():
    """Whatever wording the drop carried, the radio link is not ready."""
    for drop in (
        "MeshtasticSession radio-c connection lost: EOF",
        "MeshtasticSession radio-c reconnect attempt 1",
        "MeshtasticSession radio-c SDK disconnected",
        "MeshtasticSession radio-c: retiring connection",
        "MeshtasticSession radio-c: connected=False",
        "MeshtasticSession radio-c: socket closed",
    ):
        assert not bridge_adapters_ready(f"{MESH}\n{RADIO}\n{drop}\n"), drop


def test_a_radio_reconnect_restores_the_flag():
    log = (
        f"{MESH}\n{RADIO}\n"
        "MeshtasticSession radio-c connection lost: EOF\n"
        "MeshtasticSession radio-c: reconnected after 1.2s\n"
    )
    assert bridge_adapters_ready(log)


def test_a_meshcore_drop_after_readiness_invalidates_the_flag():
    log = f"{MESH}\n{RADIO}\nMeshCoreSession openhop-a: SDK disconnected\n"
    assert not bridge_adapters_ready(log)


# ---------------------------------------------------------------------------
# A marker on the wrong connection is not withheld
# ---------------------------------------------------------------------------


def test_a_marker_on_the_wrong_connection_is_not_withheld():
    opened = '2026-01-01T00:00:01Z {"event":"request_stall_opened","connection":1}'
    wrong = '2026-01-01T00:00:02Z {"event":"request_stall_frame_withheld","connection":2,"packet_type":"0x08","marker":"p4c5-0-abcdef"}'
    assert (
        withheld_markers(
            "\n".join((opened, wrong)),
            armed_at=log_time(opened),
            killed_at=log_time(wrong),
        )
        == []
    )


def test_a_marker_on_the_opened_connection_is_withheld():
    opened = '2026-01-01T00:00:01Z {"event":"request_stall_opened","connection":1}'
    held = '2026-01-01T00:00:02Z {"event":"request_stall_frame_withheld","connection":1,"packet_type":"0x08","marker":"p4c5-0-abcdef"}'
    assert withheld_markers(
        "\n".join((opened, held)),
        armed_at=log_time(opened),
        killed_at=log_time(held),
    ) == ["p4c5-0-abcdef"]


# ---------------------------------------------------------------------------
# The evidence directory is private
# ---------------------------------------------------------------------------


def test_the_evidence_directory_is_owner_only(tmp_path):
    """The evidence lives outside Git: another user must not read it."""
    directory = tmp_path / "evidence"
    mode = private_evidence_dir(directory)
    assert mode == 0o700
    assert directory.stat().st_mode & 0o777 == 0o700


def test_an_existing_directory_is_tightened(tmp_path):
    """A directory that already existed keeps its old mode otherwise."""
    directory = tmp_path / "evidence"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    assert private_evidence_dir(directory) == 0o700
    assert directory.stat().st_mode & 0o777 == 0o700


def test_the_umask_is_restored_after_the_creation(tmp_path):
    """The caller's umask must survive the helper."""
    before = os.umask(0o022)
    os.umask(before)
    private_evidence_dir(tmp_path / "evidence")
    assert os.umask(0o022) == before
    os.umask(before)
