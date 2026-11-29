"""Every single-service compose stop up.sh runs must load a valid model.

Compose validates a project model that contains exactly the services the
active profiles enable, and refuses the whole command when any enabled
service depends on a service the profiles do not enable. The single-
instance cleanup stop commands run on every bring-up, so one invalid
profile set breaks every topology switch. These tests replicate that
rule offline, from the committed compose and up.sh alone.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "compose.yaml"
UP_SCRIPT = ROOT / "lab" / "up.sh"

STOP_LINE = re.compile(
    r"^docker compose(?P<profiles>(?:\s+--profile [a-z-]+)+)?\s+"
    r"stop\s+(?P<services>[\w-]+(?:\s+[\w-]+)*)\s*(?:>.*)?$"
)


def compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text())


def stop_lines() -> list[tuple[list[str], list[str]]]:
    """The (profiles, services) of every compose stop up.sh issues."""
    pairs: list[tuple[list[str], list[str]]] = []
    for line in UP_SCRIPT.read_text().splitlines():
        match = STOP_LINE.match(line.strip())
        if match is None:
            continue
        profiles = re.findall(r"--profile ([a-z-]+)", match.group("profiles") or "")
        pairs.append((profiles, match.group("services").split()))
    return pairs


def enabled_services(compose_model: dict, profiles: list[str]) -> set[str]:
    """The services compose would put in the model for a profile set.

    A service without a profiles key is always enabled; otherwise at
    least one of its profiles must be active.
    """
    enabled: set[str] = set()
    for name, service in compose_model["services"].items():
        service_profiles = service.get("profiles") or []
        if not service_profiles or set(service_profiles) & set(profiles):
            enabled.add(name)
    return enabled


def test_up_sh_issues_stop_commands():
    """The parse sees the real commands, not an empty list."""
    pairs = stop_lines()
    assert len(pairs) >= 7
    assert any("openhop-fault" in profiles for profiles, _ in pairs)


def test_every_stop_line_names_only_enabled_services():
    model = compose()
    for profiles, services in stop_lines():
        enabled = enabled_services(model, profiles)
        missing = [name for name in services if name not in enabled]
        assert not missing, f"profiles {profiles} do not enable {missing}"


def test_every_stop_line_loads_a_model_compose_can_validate():
    """Each enabled service's depends_on targets must be enabled too.

    Compose refuses the whole command otherwise - the failure that
    stopped every bring-up when the fault profile was activated alone
    while the fault services depend on openhop-repeater-a, which only
    the bridge/radio profiles enable.
    """
    model = compose()
    for profiles, _services in stop_lines():
        enabled = enabled_services(model, profiles)
        dangling: list[str] = []
        for name in enabled:
            depends = model["services"][name].get("depends_on") or {}
            dangling.extend(
                f"{name} -> {target}" for target in depends if target not in enabled
            )
        assert not dangling, (
            f"profiles {profiles} enable services with unresolved "
            f"depends_on: {dangling}"
        )


def test_the_fault_cleanup_stop_pairs_the_bridge_profile():
    """The fault profile is never activated alone.

    The fault rig only ever runs alongside the bridge rig: the fault
    driver starts its MEDRE with both profiles, so the cleanup stop
    must use the same pair - a model compose can actually load.
    """
    fault_stops = [
        (profiles, services)
        for profiles, services in stop_lines()
        if "openhop-fault" in profiles
    ]
    assert fault_stops, "the fault cleanup stop went missing"
    for profiles, services in fault_stops:
        assert services in (["medre-openhop-fault"], ["openhop-fault-proxy"])
        assert "openhop-bridge" in profiles, (
            f"the fault stop activates {profiles} without the bridge "
            "profile: the fault services depend on openhop-repeater-a, "
            "so the model cannot validate"
        )
