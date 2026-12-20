"""Committed quality tools and dependency discovery share one policy."""

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_pinact_only_accepts_diagnostic_exit_codes():
    trunk = yaml.safe_load((ROOT / ".trunk/trunk.yaml").read_text())
    pinact = next(
        item for item in trunk["lint"]["definitions"] if item["name"] == "pinact"
    )
    lint = next(command for command in pinact["commands"] if command["name"] == "lint")
    assert lint["success_codes"] == [0, 1, 2]
    assert lint["output"] == "sarif"
    assert "--no-api" in lint["run"]


def test_renovate_extracts_every_annotated_tool_pin():
    trunk = (ROOT / ".trunk/trunk.yaml").read_text()
    config = json.loads((ROOT / "renovate.json").read_text())
    manager = next(
        item
        for item in config["customManagers"]
        if item["managerFilePatterns"] == [r"/^\.trunk/trunk\.yaml$/"]
    )
    # The committed RE2 pattern uses ECMAScript named groups; translate only
    # the group syntax for this lightweight extraction regression.
    pattern = re.sub(r"\(\?<([a-zA-Z]+)>", r"(?P<\1>", manager["matchStrings"][0])
    annotated = [line for line in trunk.splitlines() if "# renovate:" in line]
    assert annotated
    extracted = []
    for line in annotated:
        match = re.search(pattern, line)
        assert match is not None, line
        extracted.append(match.groupdict())
    data = yaml.safe_load(trunk)
    versions = [
        data["cli"]["version"],
        *(source["ref"].removeprefix("v") for source in data["plugins"]["sources"]),
        *(entry.rsplit("@", 1)[1] for entry in data["lint"]["enabled"] if "@" in entry),
    ]
    assert sorted(item["currentValue"] for item in extracted) == sorted(versions)
    assert len({item["depName"] for item in extracted}) == len(versions)
    cli = next(item for item in extracted if item["depName"] == "trunk-cli")
    assert cli["datasource"] == "custom.trunk-cli"
    registry = config["customDatasources"]["trunk-cli"]["defaultRegistryUrlTemplate"]
    assert registry in (ROOT / ".trunk/trunk").read_text()
    assert config["customDatasources"]["trunk-cli"]["format"] == "yaml"


def test_local_native_wrappers_never_pull_and_skip_build_preflights():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    wrappers = {"medre-lab/synapse-lab:latest", "medre-lab/meshtasticd-lab:latest"}
    services = [
        service
        for service in compose["services"].values()
        if service.get("image") in wrappers
    ]
    assert {service["image"] for service in services} == wrappers
    assert all(service["pull_policy"] == "never" for service in services)
    script = (ROOT / "lab/up.sh").read_text()
    assert script.index('docker image inspect "${image}"') < script.index(
        "docker compose --profile medre stop"
    )


def test_meshtasticd_base_floats_on_the_alpha_tag_without_renovate():
    """The lab runs the firmware alpha channel by owner directive: the FROM
    stays the floating alpha tag — a digest pin froze on a build without
    the PhoneAPI WebSocket route — and Renovate must not manage the image
    back into a digest pin. Reproducibility is carried by the lab/VERSION
    bring-up record and the fallback digest line in lab/up.sh."""
    dockerfile = (ROOT / "lab/meshtasticd/Dockerfile").read_text()
    from_lines = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
    assert from_lines == ["FROM meshtastic/meshtasticd:alpha"]
    config = json.loads((ROOT / "renovate.json").read_text())
    rule = next(
        item
        for item in config["packageRules"]
        if "meshtastic/meshtasticd" in item.get("matchPackageNames", [])
    )
    assert rule.get("enabled") is False


def test_synapse_base_is_pinned_to_the_qualification_digest():
    """The wrapper must build on the exact Synapse tag@digest the
    qualification evidence and the core compose pin carry: qualification ran
    against that image, and a wrapper silently floating to another base
    would disconnect the lab's provenance from its evidence. Renovate tracks
    this digest, so a moved pin updates this assertion alongside the
    Dockerfile."""
    dockerfile = (ROOT / "lab/synapse/Dockerfile").read_text()
    from_lines = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
    assert from_lines == [
        "FROM matrixdotorg/synapse:v1.167.1@sha256:7349ce7195d8154b9aa1ba683cbae695d94b8eae172819bd3b372b94f2eb0550"
    ]
