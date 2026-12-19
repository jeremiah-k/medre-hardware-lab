"""Offline checks for the opt-in WebSocket qualification profile.

Topology and wiring assertions only: they read the committed compose,
config, up and scenario files and never contact Docker, a radio or a
network.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "compose.yaml"

WEBSOCKET_SERVICES = (
    "meshtasticd-ws",
    "meshtasticd-ws-peer",
    "ws-tls-front",
    "ws-probe",
)
# Ports that reach the radio's single WebSocket slot (or the TLS front to
# it): no healthcheck, readiness probe or published port may touch them.
SLOT_PORTS = ("4403", "4404", "8443", "9443")


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text())


def _services(compose: dict) -> dict:
    return compose["services"]


def test_websocket_profile_exists(compose):
    services = _services(compose)
    for name in WEBSOCKET_SERVICES:
        assert name in services, f"{name} missing from compose"
        assert services[name]["profiles"] == ["websocket"]


def test_default_topology_is_untouched(compose):
    """The websocket work must not move any default-profile service."""
    services = _services(compose)
    assert "ports" not in services["mmrelay-a"]
    assert services["meshtasticd-a"]["ports"] == ["127.0.0.1:4403:4403"]
    assert services["medre-relay"]["profiles"] == ["medre"]
    assert services["medre-normal"]["profiles"] == ["normal"]
    assert (
        "websocket" not in compose["services"]["lab-tools"].get("profiles", [])
        and services["lab-tools"].get("profiles") is None
    )
    # The websocket rig's nodes are additions, not edits of existing nodes.
    for name in ("meshtasticd-a", "meshtasticd-b", "meshtasticd-c-medre"):
        assert "mesh-ws" not in services[name]["networks"]


def test_websocket_services_publish_no_ports(compose):
    """A stray host-side client would evict the single WebSocket slot."""
    services = _services(compose)
    for name in WEBSOCKET_SERVICES:
        assert "ports" not in services[name], f"{name} publishes host ports"


def test_websocket_services_have_no_hardware_capabilities(compose):
    services = _services(compose)
    for name in WEBSOCKET_SERVICES:
        service = services[name]
        assert "devices" not in service
        assert "cap_add" not in service
        assert "privileged" not in service


def test_websocket_healthchecks_are_process_liveness_only(compose):
    """No healthcheck may probe the slot ports: a probe evicts or occupies."""
    services = _services(compose)
    for name, service in services.items():
        healthcheck = service.get("healthcheck")
        if not healthcheck:
            continue
        rendered = " ".join(healthcheck["test"])
        if name in WEBSOCKET_SERVICES:
            assert "/proc/" in rendered, f"{name} healthcheck is not a /proc scan"
        if name == "ws-tls-front":
            # The front's own healthcheck: the exact-line match keeps the
            # healthcheck shell's cmdline from matching its own pattern.
            assert "grep -qx" in rendered
        for port in SLOT_PORTS:
            assert (
                port not in rendered
            ), f"{name} healthcheck references slot port {port}"


def test_websocket_network_is_private(compose):
    networks = compose["networks"]
    assert networks["mesh-ws"]["name"] == "medre-lab-mesh-ws"
    services = _services(compose)
    for name in WEBSOCKET_SERVICES:
        assert services[name]["networks"] == ["mesh-ws"], f"{name} networks"
    for name in WEBSOCKET_SERVICES:
        assert "ports" not in services[name]


def test_ws_node_config_enables_the_webserver_without_touching_the_shared_config():
    ws_config = yaml.safe_load((ROOT / "lab/config/meshtasticd-ws.yaml").read_text())
    webserver = ws_config["Webserver"]
    assert webserver["Port"] == 0
    assert webserver["HTTPPort"] == 4404
    assert webserver["HTTPBindAll"] is True
    assert ws_config["Lora"]["Module"] == "sim"
    assert ws_config["Config"]["EnableUDP"] is True
    shared = yaml.safe_load((ROOT / "lab/config/meshtasticd-config.yaml").read_text())
    assert "Webserver" not in shared, "every lab node would gain a webserver"
    assert shared["Lora"]["Module"] == "sim"
    assert shared["Config"]["EnableUDP"] is True


def test_certificate_material_is_mounted_read_only_from_private_state(compose):
    services = _services(compose)

    front_mounts = {
        volume["target"]: volume
        for volume in services["ws-tls-front"]["volumes"]
        if isinstance(volume, dict)
    }
    assert set(front_mounts) == {
        "/etc/websocket-front/server.pem",
        "/etc/websocket-front/server.key",
    }
    for filename in ("server.pem", "server.key"):
        mount = front_mounts[f"/etc/websocket-front/{filename}"]
        assert mount["read_only"] is True
        assert mount["source"] == f"./lab/state/websocket/{filename}"
        assert mount["bind"]["create_host_path"] is False

    probe_mounts = {
        volume["target"]: volume
        for volume in services["ws-probe"]["volumes"]
        if isinstance(volume, dict)
    }
    assert "/certs/ca.pem" in probe_mounts
    assert "/certs" not in probe_mounts
    ca_mount = probe_mounts["/certs/ca.pem"]
    assert ca_mount["read_only"] is True
    assert ca_mount["source"] == "./lab/state/websocket/ca.pem"
    assert ca_mount["bind"]["create_host_path"] is False

    for name in WEBSOCKET_SERVICES:
        for volume in services[name].get("volumes", []):
            source = (
                volume["source"]
                if isinstance(volume, dict)
                else str(volume).split(":", 1)[0]
            )
            assert (
                source.rstrip("/") != "./lab/state/websocket"
            ), f"{name} mounts entire websocket state directory"
            assert "ca.key" not in source, f"{name} mounts ca.key"
            if name != "ws-tls-front":
                assert "server.key" not in source, f"{name} mounts server.key"


def test_ws_probe_is_a_read_only_one_shot_client(compose):
    service = _services(compose)["ws-probe"]
    assert service["restart"] == "no"
    assert "container_name" not in service, "compose run cannot use one"
    assert service["image"] == "medre-lab/lab-tools:latest"
    assert service["pull_policy"] == "never"
    scenario_mount = {
        volume["target"]: volume
        for volume in service["volumes"]
        if isinstance(volume, dict)
    }["/scenarios"]
    assert scenario_mount["read_only"] is True


def test_front_is_a_plain_splice_into_the_node(compose):
    command = " ".join(_services(compose)["ws-tls-front"]["command"])
    assert "/app/tls_front.py" in command
    assert "--upstream-host meshtasticd-ws" in command
    assert "--upstream-port 4404" in command
    assert "--cert /etc/websocket-front/server.pem" in command
    assert "--key /etc/websocket-front/server.key" in command


def test_websocket_cert_consumers_honor_lab_uid_and_gid(compose):
    services = _services(compose)
    expected_user = "${LAB_UID:-1000}:${LAB_GID:-1000}"
    assert services["ws-tls-front"]["user"] == expected_user
    assert services["ws-probe"]["user"] == expected_user


def test_no_install_step_references_an_mtjk_extra():
    """websockets is a base dependency of the transport-carrying mtjk: no
    tracked install step may reference an mtjk extra. The scan reads
    tracked files only, so untracked campaign state (venv dist-info under
    .local/ and evidence/) cannot trip the guard."""
    needle_a = "mtjk" + "["
    needle_b = "meshtastic" + "[websocket]"
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.splitlines()
    offenders = []
    for relative in tracked:
        path = ROOT / relative
        if path == Path(__file__) or not path.is_file():
            continue
        if path.suffix not in {
            "",
            ".sh",
            ".py",
            ".yml",
            ".yaml",
            ".toml",
            ".md",
            ".cfg",
        } and path.name not in {"Dockerfile"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if needle_a in text or needle_b in text:
            offenders.append(relative)
    assert offenders == []


def test_websocket_scenarios_are_opt_in():
    runner = (ROOT / "lab/run-scenarios.sh").read_text()
    all_scenarios = runner.split("ALL_SCENARIOS=(", 1)[1].split(")", 1)[0]
    assert "websocket" not in all_scenarios
    for name in (
        "websocket-roundtrip",
        "websocket-4001-reconnect",
        "websocket-soak",
    ):
        assert (ROOT / f"scenarios/scenario-{name}.sh").is_file()


def test_scenario_skips_when_the_profile_is_absent(tmp_path):
    """The scenario SKIPs (exit 2) when the websocket profile is not up."""
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(
        "name: medre-lab-empty\n"
        "services:\n"
        "  unrelated:\n"
        "    image: busybox\n"
        "    command: ['true']\n"
    )
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nprintf 'unrelated\\n'\n")
    docker.chmod(0o755)
    scenario = ROOT / "scenarios/scenario-websocket-roundtrip.sh"
    result = subprocess.run(
        ["bash", str(scenario)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120,
        check=False,
        env={
            **os.environ,
            "LAB_COMPOSE_FILE": str(compose_file),
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
        },
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "SKIP" in (result.stdout + result.stderr)


def test_up_sh_rejects_websocket_with_other_topologies():
    for other in ("--normal", "--with-medre", "--openhop", "--openhop-radio"):
        result = subprocess.run(
            ["bash", str(ROOT / "lab/up.sh"), "--websocket", other],
            capture_output=True,
            text=True,
            cwd=ROOT,
            timeout=30,
            check=False,
        )
        assert result.returncode == 2, other
        assert "mutually exclusive" in result.stderr


def test_cli_exposes_the_websocket_topology():
    result = subprocess.run(
        ["python3", "-m", "medre_lab", "docker", "up", "--help"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60,
        check=True,
    )
    assert "websocket" in result.stdout


def test_ci_validates_the_websocket_model():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    assert re.search(r"docker compose --profile websocket config --quiet", workflow)
