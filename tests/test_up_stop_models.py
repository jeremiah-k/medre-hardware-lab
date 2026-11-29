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


COMPOSE_ASSIGNMENT = re.compile(
    r"^COMPOSE=\(docker compose((?: --profile [a-z-]+)*)\)$"
)
ARRAY_STOP = re.compile(
    r'^"\$\{COMPOSE\[@\]\}" stop (?P<services>[\w-]+(?:\s+[\w-]+)*)'
)
IF_BLOCK = re.compile(r"^if \(\((?P<flag>WITH_[A-Z_]+)\)\); then$")

# Which profile each conditional block activates.
FLAG_PROFILE = {
    "WITH_MEDRE": "medre",
    "WITH_NORMAL": "normal",
    "WITH_OPENHOP": "openhop",
    "WITH_OPENHOP_RADIO": "openhop-radio",
}


def array_stop_lines() -> list[tuple[list[str], list[str]]]:
    """The (profiles, services) of every compose stop the COMPOSE array runs.

    The array-based stops are the ones the bring-up issues once the
    topology is known: the profile set is the one the COMPOSE array holds
    at that point. A stop inside a topology block runs under that
    topology's profile set; a stop outside one runs under every profile
    set the bring-up can arrive with.
    """
    lines = UP_SCRIPT.read_text().splitlines()
    root = {"condition": None, "assignments": [], "exits": []}
    stack = [root]
    records: list[dict] = []
    stops: list[tuple[list[str], list[str]]] = []
    for number, line in enumerate(lines, start=1):
        stripped = line.strip()
        match = IF_BLOCK.match(stripped)
        if match is not None:
            stack.append(
                {"condition": match.group("flag"), "assignments": [], "exits": []}
            )
            continue
        if stripped == "fi" and len(stack) > 1:
            stack.pop()
            continue
        match = COMPOSE_ASSIGNMENT.match(stripped)
        if match is not None:
            profiles = re.findall(r"--profile ([a-z-]+)", match.group(1))
            block = stack[-1]
            block["assignments"].append((number, profiles))
            records.append(
                {
                    "line": number,
                    "profiles": profiles,
                    "condition": block["condition"],
                    "exits": block["exits"],
                }
            )
            continue
        if stripped.startswith("exit "):
            stack[-1]["exits"].append(number)
            continue
        match = ARRAY_STOP.match(stripped)
        if match is None:
            continue
        condition = stack[-1]["condition"]
        services = match.group("services").split()
        if condition is not None:
            # The block's own profile set: the last assignment made in it.
            own = [
                record
                for record in records
                if record["condition"] == condition and record["line"] < number
            ]
            if own:
                stops.append((own[-1]["profiles"], services))
                continue
        reachable = [
            record
            for record in records
            if record["line"] < number
            and record["condition"] in (None, *FLAG_PROFILE)
            and not any(
                record["line"] < exit_line < number for exit_line in record["exits"]
            )
        ]
        for record in reachable:
            stops.append((record["profiles"], services))
    return stops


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


def test_the_array_based_stops_are_seen():
    """The parse sees the COMPOSE-array stops, not just the literal ones."""
    stops = array_stop_lines()
    assert stops, "the COMPOSE-array stops went unseen"
    assert any("mmrelay-a" in services for _, services in stops)


def test_every_array_stop_names_only_enabled_services():
    """The array-based stops may only stop what their profile set enables."""
    model = compose()
    for profiles, services in array_stop_lines():
        enabled = enabled_services(model, profiles)
        missing = [name for name in services if name not in enabled]
        assert not missing, f"profiles {profiles} do not enable {missing}"


def test_every_array_stop_loads_a_model_compose_can_validate():
    """Each profile set the array-based stops run under must validate."""
    model = compose()
    for profiles, _services in array_stop_lines():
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


def test_the_conditional_stops_run_under_their_own_profile():
    """A stop gated on a profile runs under that profile, not under another."""
    stops = array_stop_lines()
    medre_relay = [
        profiles for profiles, services in stops if "medre-relay" in services
    ]
    assert medre_relay, "the medre-relay stop went unseen"
    assert all("medre" in profiles for profiles in medre_relay)
    normal = [profiles for profiles, services in stops if "medre-normal" in services]
    assert normal, "the medre-normal stop went unseen"
    assert all("normal" in profiles for profiles in normal)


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
