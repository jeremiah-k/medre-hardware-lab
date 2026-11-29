"""Fixture coverage for the rig's health, state and credential contracts.

Three contracts had no fixture of their own:

* the health wait must read a container whose healthcheck is missing or
  shaped differently (the wait normalizes the variants);
* the state volume of a service must be mounted where the service writes
  it (the named volume is the service's own state);
* a credential field the committed template names must be substituted
  before the repeater ever reads the config.

These tests are offline: the shell contract runs against stub commands,
the compose and template contracts are read from the committed files.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "compose.yaml"
UP_SCRIPT = ROOT / "lab" / "up.sh"

WAIT_FUNCTION = re.compile(
    r"^wait_healthy_container\(\) \{\n.*?^\}\n", re.DOTALL | re.MULTILINE
)

# The state each openHop service keeps, and where it must be mounted.
STATE_MOUNTS = {
    "openhop-repeater": ("openhop-repeater-data", "/var/lib/openhop_repeater"),
    "openhop-repeater-a": ("openhop-radio-a-data", "/var/lib/openhop_repeater"),
    "openhop-repeater-b": ("openhop-radio-b-data", "/var/lib/openhop_repeater"),
    "medre-openhop": ("medre-openhop-state", "/data"),
    "medre-openhop-bridge": ("medre-openhop-bridge-state", "/data"),
}

# The credential fields the committed templates name.
TEMPLATES = (
    ROOT / "lab" / "config" / "openhop-repeater.yaml",
    ROOT / "lab" / "config" / "openhop-radio-repeater.yaml",
)


def compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))


def run_wait(state: str, limit: int = 5) -> tuple[int, str]:
    """Run the health wait against a stubbed Docker answer."""
    match = WAIT_FUNCTION.search(UP_SCRIPT.read_text(encoding="utf-8"))
    assert match is not None, "the health wait went missing from lab/up.sh"
    script = f"""
set -u
{match.group(0)}
docker() {{
	if [[ "$1" == "inspect" ]]; then
		printf '%s\\n' "{state}"
		return 0
	fi
	return 0
}}
timeout() {{
	shift
	"$@"
}}
sleep() {{ :; }}
wait_healthy_container medre-lab-demo {limit}
"""
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=60
    )
    return result.returncode, result.stdout


def test_a_healthy_container_is_accepted():
    """The ordinary answer ends the wait."""
    status, output = run_wait("healthy")
    assert status == 0
    assert "healthy" in output


def test_an_unhealthy_container_is_reported():
    """An unhealthy container never passes the wait."""
    status, _output = run_wait("unhealthy")
    assert status == 2


def test_a_missing_container_is_reported():
    """A container that is not there never passes the wait."""
    status, _output = run_wait("missing")
    assert status == 3


def test_a_container_without_a_healthcheck_keeps_waiting():
    """The wait normalizes the missing-healthcheck variant to 'starting'."""
    status, _output = run_wait("starting", limit=1)
    assert status == 1, "the wait must end in the timeout, not in a pass"


def test_every_state_volume_is_mounted_where_the_service_writes():
    """The named state volume is mounted at the service's own path."""
    services = compose()["services"]
    for name, (volume, target) in STATE_MOUNTS.items():
        mounts = services[name].get("volumes", [])
        found = False
        for mount in mounts:
            if isinstance(mount, dict):
                if mount.get("source") == volume and mount.get("target") == target:
                    found = True
            elif isinstance(mount, str) and mount == f"{volume}:{target}":
                found = True
        assert found, f"{name} does not mount {volume} at {target}"


def test_the_state_volumes_are_named_and_not_anonymous():
    """A state volume the compose file does not name is not a state volume."""
    services = compose()["services"]
    named = set((compose().get("volumes") or {}).keys())
    for name, (volume, _target) in STATE_MOUNTS.items():
        assert volume in named, f"{volume} is not a named volume"
        assert any(
            isinstance(mount, str) and mount.startswith(f"{volume}:")
            for mount in services[name].get("volumes", [])
        )


def test_every_credential_field_is_substituted():
    """A committed template names only fields the generator substitutes.

    The generator fills the placeholders of its own prefix family
    (``OPENHOP_`` for the companion rig, ``RADIO_`` for the radio rig);
    a field outside that family would reach the repeater literally.
    """
    prefixes = {
        "openhop-repeater.yaml": "OPENHOP_",
        "openhop-radio-repeater.yaml": "RADIO_",
    }
    for template in TEMPLATES:
        text = template.read_text(encoding="utf-8")
        placeholders = set(re.findall(r"__[A-Z0-9_]+__", text))
        assert placeholders, f"{template.name} names no credential field"
        prefix = prefixes[template.name]
        unknown = sorted(
            name for name in placeholders if not name.startswith(f"__{prefix}")
        )
        assert not unknown, (
            f"{template.name} names credential field(s) {unknown} that the "
            "generator does not substitute"
        )


def test_the_committed_templates_carry_no_credential_values():
    """A committed template holds placeholders, never a credential."""
    for template in TEMPLATES:
        text = template.read_text(encoding="utf-8")
        for line in text.splitlines():
            if "identity_key" not in line and "password" not in line:
                continue
            if "secret" not in line.lower() or "=" not in line:
                continue
            field = line.split("#", 1)[0]
            if "=" not in field:
                continue
            value = field.split("=", 1)[1].strip().strip('"').strip("'")
            assert value.startswith("__") or value == "", (
                f"{template.name} carries a credential value: {line.strip()}"
            )
