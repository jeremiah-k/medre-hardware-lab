"""Normal-profile LXMF stamp-convergence contracts.

A stamp-enforcing Reticulum defers announce emission until the destination's
proof-of-work stamp is generated (observed from ~1s warm to minutes under
load). The isolated normal profile must therefore (a) schedule bounded
retries for the lxmf-bridge route so a send to a freshly started peer can
converge inside the smoke window, (b) run the retry worker that executes
those schedules, and (c) gate the first room marker on the counterpart's
stamped-announce observable instead of firing it at READY. Delivery proofs
on both legs are unchanged and must stay receipt-backed.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
NORMAL_CONFIG = ROOT / "lab" / "config" / "medre-normal.yaml"
UP_SCRIPT = ROOT / "lab" / "up.sh"


def normal_config() -> dict:
    return yaml.safe_load(NORMAL_CONFIG.read_text(encoding="utf-8"))


def test_lxmf_bridge_route_declares_bounded_retry():
    retry = normal_config()["routes"]["lxmf-bridge"]["retry"]
    assert retry["enabled"] is True
    # The bounded schedule must span minutes of cold stamp generation without
    # running unbounded: at least eight attempts, seconds-scale backoff.
    assert retry["max_attempts"] >= 8
    assert retry["backoff_base"] >= 1.0
    assert retry["max_delay_seconds"] >= 5.0


def test_global_retry_worker_is_enabled_for_the_normal_profile():
    retry = normal_config()["retry"]
    assert retry["enabled"] is True


def test_other_normal_routes_keep_single_attempt_behavior():
    routes = normal_config()["routes"]
    for route_id, route in routes.items():
        if route_id == "lxmf-bridge":
            continue
        assert route.get("retry") is None, route_id


def test_up_sh_gates_the_first_marker_on_the_armed_observable():
    script = UP_SCRIPT.read_text(encoding="utf-8")
    armed_gate = script.find("LXMF_COUNTERPART_ARMED=")
    marker_send = script.find("PYLXMFSEND")
    assert armed_gate != -1, "the armed gate went missing from lab/up.sh"
    assert marker_send != -1
    assert armed_gate < marker_send, "the marker must be sent after the armed gate"


def test_up_sh_arm_gate_is_bounded_and_proceeds_without_armed():
    script = UP_SCRIPT.read_text(encoding="utf-8")
    gate_block = re.search(r"ARMED_WAIT=0.*?(?=PYLXMFSEND)", script, re.DOTALL)
    assert gate_block is not None, "the bounded armed-wait block went missing"
    block = gate_block.group(0)
    assert "grep -q" in block and "sleep 2" in block, "gate must poll the log"
    assert "proceeding" in block, "gate must proceed when the stamp is late"
