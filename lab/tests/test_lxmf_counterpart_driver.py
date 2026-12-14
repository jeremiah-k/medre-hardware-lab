"""The LXMF counterpart driver converges under stamp-enforcing Reticulum.

The pinned SDK (lxmf 1.3.2 / rns 1.6.2) defers announce emission until a
destination's proof-of-work stamp exists, so the driver must re-request
announces until the relay observes one, report when its own stamp is
persisted (the ARMED observable the bring-up gate waits on), and keep a
bounded time reserve for the outbound leg even when the inbound leg's
expectation never arrives.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import lxmf_counterpart  # noqa: E402


class FakeClock:
    """Monotonic clock advanced explicitly by tests."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def msgpack_announce_blob(display_name: bytes) -> bytes:
    """Hand-packed LXMF peer data: [name, None, [0x00], None]."""
    name_len = len(display_name)
    if name_len < 32:
        header = (
            bytes([0xA0 + name_len]) if name_len < 16 else b"\xd9" + bytes([name_len])
        )
    else:
        header = b"\xda" + name_len.to_bytes(2, "big")
    return (
        bytes([0x94]) + header + display_name + b"\xc0" + bytes([0x91, 0x00]) + b"\xc0"
    )


# ---------------------------------------------------------------------------
# Display name decoding
# ---------------------------------------------------------------------------


def test_sdk_parser_result_is_normalized():
    blob = msgpack_announce_blob("medre-lab".encode())
    name = lxmf_counterpart.display_name_from_app_data(
        blob, parser=lambda data: "relay\x00name "
    )
    assert name == "relayname"


def test_parser_failure_falls_back_to_legacy_decode():
    blob = msgpack_announce_blob("medre-lab".encode())
    name = lxmf_counterpart.display_name_from_app_data(blob, parser=lambda data: None)
    assert "medre-lab" in name
    assert name == name.strip()


def test_plain_text_app_data_decodes_without_a_parser():
    assert (
        lxmf_counterpart.display_name_from_app_data(b"medre-lab\x00\x07", parser=None)
        == "medre-lab"
    )


def test_non_byte_app_data_yields_empty_name():
    assert lxmf_counterpart.display_name_from_app_data(None) == ""
    assert lxmf_counterpart.display_name_from_app_data(42) == ""


# ---------------------------------------------------------------------------
# Announce collector retention
# ---------------------------------------------------------------------------


def test_collector_keeps_first_seen_and_updates_names():
    collector = lxmf_counterpart.AnnounceCollector()
    collector.received_announce(b"\x01" * 16, None, b"first-name")
    assert collector.first_seen_at is not None
    collector.received_announce(b"\x01" * 16, None, b"second-name")
    collector.received_announce(b"\x01" * 16, None, b"")
    assert collector.announces["01" * 16]["display_name"] == "second-name"
    collector.received_announce(b"\x02" * 16, None, "peer-str")
    assert collector.announces["02" * 16]["display_name"] == "peer-str"


# ---------------------------------------------------------------------------
# Announce until observed
# ---------------------------------------------------------------------------


def test_announce_until_seen_requests_immediately_then_each_interval():
    clock = FakeClock()
    requested: list[float] = []
    seen_at = 25.0

    def announce() -> None:
        requested.append(clock.now)

    def seen() -> bool:
        return clock.now >= seen_at

    count = lxmf_counterpart.announce_until_seen(
        announce, seen, lambda: 100.0 - clock.now, clock=clock, sleep=clock.sleep
    )
    assert count == len(requested) == 3  # t=0, t=10, t=20; seen at 25
    assert requested == [0.0, 10.0, 20.0]


def test_announce_until_seen_stops_when_budget_expires():
    clock = FakeClock()
    requested: list[float] = []

    def announce() -> None:
        requested.append(clock.now)

    count = lxmf_counterpart.announce_until_seen(
        announce,
        lambda: False,
        lambda: 12.0 - clock.now,
        clock=clock,
        sleep=clock.sleep,
    )
    assert requested == [0.0, 10.0]
    assert count == 2


def test_announce_until_seen_never_sleeps_past_expiry():
    clock = FakeClock()
    lxmf_counterpart.announce_until_seen(
        lambda: None,
        lambda: False,
        lambda: 0.4 - clock.now,
        clock=clock,
        sleep=clock.sleep,
    )
    assert all(span <= 0.5 for span in clock.sleeps)


# ---------------------------------------------------------------------------
# Destination stamp (ARMED observable)
# ---------------------------------------------------------------------------


def test_stamp_wait_reports_armed_as_soon_as_the_stamp_exists():
    clock = FakeClock()
    stamp_state = {"present": False}

    def present() -> bool:
        return stamp_state["present"]

    def arm_later() -> None:
        if clock.now >= 1.5:
            stamp_state["present"] = True

    armed = lxmf_counterpart.wait_for_destination_stamp(
        present, lambda: 100.0 - clock.now, sleep=clock.sleep, on_poll=arm_later
    )
    assert armed is True
    assert clock.now == 2.0


def test_stamp_wait_returns_false_at_deadline():
    clock = FakeClock()
    armed = lxmf_counterpart.wait_for_destination_stamp(
        lambda: False, lambda: 1.0 - clock.now, sleep=clock.sleep
    )
    assert armed is False


# ---------------------------------------------------------------------------
# Leg windows: bounded opportunity in both directions
# ---------------------------------------------------------------------------


def test_wait_until_returns_true_without_oversleeping_when_condition_holds():
    clock = FakeClock()
    done = lxmf_counterpart.wait_until(
        lambda: clock.now >= 1.2,
        until_monotonic=10.0,
        clock=clock,
        sleep=clock.sleep,
    )
    assert done is True
    assert clock.now <= 2.0


def test_wait_until_stops_at_the_reserve_shortened_deadline():
    clock = FakeClock()
    done = lxmf_counterpart.wait_until(
        lambda: False, until_monotonic=3.0, clock=clock, sleep=clock.sleep
    )
    assert done is False
    assert clock.now >= 3.0
    assert clock.now < 3.0 + 1.0


def test_outbound_reserve_is_only_applied_when_the_send_leg_exists():
    assert lxmf_counterpart.outbound_reserve_seconds(send_text=True) > 0
    assert lxmf_counterpart.outbound_reserve_seconds(send_text=False) == 0.0


def test_reserve_keeps_a_bounded_share_of_the_window():
    reserve = lxmf_counterpart.outbound_reserve_seconds(send_text=True)
    assert reserve < lxmf_counterpart.OUTBOUND_LEG_RESERVE_SECONDS + 1e-9
    # A 240s counterpart window keeps most of its budget for the inbound leg
    # while the outbound leg still receives a real delivery opportunity.
    assert 240.0 - reserve >= 120.0
