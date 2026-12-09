"""Offline checks for the opt-in Session Communities (SOGS) profile.

Topology and wiring assertions only: they read the committed compose file
and never contact Docker or a network. The live bring-up proof is
docs/sogs-qualification.md's evidence section.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "compose.yaml"

SOGS_SERVICES = ("sogs", "sogs-probe")
SOGS_LOOPBACK_PUBLISH = "127.0.0.1:${LAB_SOGS_PORT:-8010}:3030"


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text())


def _services(compose: dict) -> dict:
    return compose["services"]


def test_sogs_services_exist_in_a_session_profile(compose):
    services = _services(compose)
    for name in SOGS_SERVICES:
        assert name in services, f"{name} missing from compose"
        assert services[name]["profiles"] == ["session"]


def test_default_topology_is_untouched(compose):
    """The SOGS lane must not move any default-profile service."""
    services = _services(compose)
    assert services["synapse"]["ports"] == ["127.0.0.1:${LAB_MATRIX_PORT:-8008}:8008"]
    assert services["meshtasticd-a"]["ports"] == ["127.0.0.1:4403:4403"]
    # The session rig shares no service with the existing rigs: neither
    # sogs service joins a mesh or matrix network.
    for name in SOGS_SERVICES:
        networks = services[name]["networks"]
        assert networks == ["session"]


def test_sogs_publishes_loopback_only(compose):
    """The SOGS server must never be exposed beyond the host loopback; the
    probe publishes nothing."""
    services = _services(compose)
    assert services["sogs"]["ports"] == [SOGS_LOOPBACK_PUBLISH]
    assert "ports" not in services["sogs-probe"]


def test_sogs_services_have_no_hardware_capabilities(compose):
    services = _services(compose)
    for name in SOGS_SERVICES:
        service = services[name]
        assert "devices" not in service
        assert "cap_add" not in service
        assert "privileged" not in service


def test_sogs_runs_unprivileged(compose):
    """Both services run as the rig's fixed non-root runtime identity, the
    same one the relay containers use."""
    services = _services(compose)
    assert services["sogs"]["user"] == "1000:1000"
    assert services["sogs-probe"]["user"] == "1000:1000"


def test_sogs_state_is_a_named_volume(compose):
    """Server state (db, key, uploads) lives on the named lab volume, not a
    host path: teardown keeps it, reset.sh wipes it."""
    services = _services(compose)
    volumes = services["sogs"]["volumes"]
    assert "sogs-data:/data" in volumes
    named = compose["volumes"]
    assert named["sogs-data"]["name"] == "medre-lab-sogs-data"


def test_sogs_network_is_the_private_session_network(compose):
    services = _services(compose)
    for name in SOGS_SERVICES:
        assert "session" in services[name]["networks"]
    assert compose["networks"]["session"]["name"] == "medre-lab-session"


def test_sogs_healthcheck_polls_the_capabilities_endpoint(compose):
    healthcheck = _services(compose)["sogs"]["healthcheck"]
    shell = "".join(healthcheck["test"])
    assert "urllib" in shell
    assert "http://127.0.0.1:3030/capabilities" in shell


def test_probe_is_a_one_shot_service_on_the_sogs_image(compose):
    """The probe reuses the sogs image (it needs the oxen crypto bindings
    for blinded requests) and runs one-shot like the other lab probes."""
    services = _services(compose)
    probe = services["sogs-probe"]
    assert probe["image"] == "medre-lab/sogs-lab:latest"
    assert probe["pull_policy"] == "never"
    assert probe["restart"] == "no"
    assert "container_name" not in probe
    assert probe["entrypoint"] == ["python3"]
    assert any("probe.py" in part for part in probe["command"])
    assert probe["depends_on"] == {"sogs": {"condition": "service_healthy"}}


def test_sogs_build_consumes_the_pinned_source_context(compose):
    """The sogs image build context comes from the sources.lock checkout
    via docker prepare, the same additional-context pattern the other
    source-baked images use."""
    services = _services(compose)
    build = services["sogs"]["build"]
    assert build["dockerfile"] == "lab/session/Dockerfile"
    assert (
        build["additional_contexts"]["session-pysogs-src"]
        == "${SESSION_PYSOGS_SRC:?run medre-lab docker prepare}"
    )
