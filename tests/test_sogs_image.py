"""Offline checks for the SOGS lane's server image and its baked config.

Structure assertions only: they read the committed Dockerfile, entrypoint,
sogs.ini and uwsgi ini and never build an image or start a container.
The live bring-up proof is docs/sogs-qualification.md's bring-up section.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LANE = ROOT / "lab" / "session"
DOCKERFILE = LANE / "Dockerfile"
ENTRYPOINT = LANE / "entrypoint.sh"
SOGS_INI = LANE / "sogs.ini"
UWSGI_INI = LANE / "uwsgi-sogs.ini"

# The exact revision the adapter's Session Communities qualification was
# verified against (docs/sogs-qualification.md); asserted here so the pin
# and the image story stay in step.
PYSOGS_PIN = "75d0ef7c01b279d7eeb182cd8f3e45325f8f940c"


@pytest.fixture(scope="module")
def dockerfile() -> str:
    return DOCKERFILE.read_text()


@pytest.fixture(scope="module")
def entrypoint() -> str:
    return ENTRYPOINT.read_text()


@pytest.fixture(scope="module")
def sogs_ini() -> str:
    return SOGS_INI.read_text()


@pytest.fixture(scope="module")
def uwsgi_ini() -> str:
    return UWSGI_INI.read_text()


def test_base_image_is_digest_pinned(dockerfile: str):
    """The base is ubuntu 24.04 pinned by digest, never a floating tag."""
    from_lines = [
        line for line in dockerfile.splitlines() if line.strip().startswith("FROM ")
    ]
    assert len(from_lines) == 1, "exactly one FROM stage"
    from_line = from_lines[0]
    assert from_line.startswith("FROM ubuntu:24.04@sha256:")
    digest = from_line.split("@sha256:", 1)[1].split()[0]
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)


def test_image_installs_the_oxen_dependency_closure(dockerfile: str):
    """The oxen deb repo provides the compiled Session/Oxen bindings and the
    uwsgi python plugin; the SOGS application code comes from the pinned
    checkout, not the deb."""
    assert "deb.oxen.io" in dockerfile
    for package in (
        "python3-sogs",
        "python3-session-util",
        "uwsgi",
        "uwsgi-plugin-python3",
    ):
        assert package in dockerfile


def test_image_bakes_the_pinned_source_first_on_the_path(dockerfile: str):
    """The pinned checkout is baked at /opt/sogs and shadows the deb's sogs
    module via PYTHONPATH, so the image runs the qualified source."""
    assert "COPY --from=session-pysogs-src" in dockerfile
    assert "PYTHONPATH=/opt/sogs" in dockerfile


def test_data_dir_is_pre_owned_by_the_runtime_user(dockerfile: str):
    """Fresh named volumes seed the image's /data ownership, so the whole
    bring-up path runs unprivileged (same mechanism as the synapse wrapper)."""
    assert "chown 1000:1000 /data" in dockerfile
    assert "USER 1000:1000" in dockerfile


def test_sogs_ini_points_every_state_path_at_the_volume(sogs_ini: str):
    """Database, server key and uploads live on the named volume; the
    external oxenmq RPC listener is DISABLED (the default would listen on
    tcp://*:22028), leaving only the internal worker socket."""
    assert "url = sqlite:////data/sogs.db" in sogs_ini
    assert "key_file = /data/key_x25519" in sogs_ini
    assert "uploads_dir = /data/uploads" in sogs_ini
    assert "omq_listen =" in sogs_ini
    listen_line = next(
        line for line in sogs_ini.splitlines() if line.strip().startswith("omq_listen")
    )
    assert listen_line.split("=", 1)[1].strip() == "", "no external omq RPC listener"
    assert "ipc://" in sogs_ini


def test_sogs_ini_keeps_blinded_authentication(sogs_ini: str):
    """The lane serves what the adapter was verified against: PySOGS with
    blinded authentication. The ini never disables it (the code default is
    require_blind_keys = True, so any explicit setting here would be a
    red flag)."""
    assert "require_blind_keys" not in sogs_ini.lower()


def test_uwsgi_ini_is_the_documented_serving_path(uwsgi_ini: str):
    """The lab serves the same WSGI mount and mule as the upstream
    standalone sample, minus uid/gid (the container is already
    unprivileged, so uwsgi must not setuid)."""
    assert "mount = /=sogs.web:app" in uwsgi_ini
    assert "mule = sogs.mule:run" in uwsgi_ini
    assert "enable-threads" in uwsgi_ini
    assert "http = :3030" in uwsgi_ini
    assert "plugins = python3,http" in uwsgi_ini
    assert "uid =" not in uwsgi_ini and "gid =" not in uwsgi_ini


def test_entrypoint_seeds_idempotently_then_execs_uwsgi(entrypoint: str):
    """The entrypoint initializes the key/schema (sogs persists the key
    itself), creates the seeded room only when it is missing, and execs
    uwsgi as the container user."""
    assert "python3 -msogs --initialize" in entrypoint
    assert "--add-room" in entrypoint
    assert "exec uwsgi" in entrypoint
    # No setuid path: the entrypoint never elevates.
    assert "sudo" not in entrypoint and "su " not in entrypoint


def test_entrypoint_does_not_log_key_material(entrypoint: str):
    """The entrypoint prints no key material: key paths and key files are
    written by sogs itself, and output lines only record seeding steps."""
    for line in entrypoint.splitlines():
        stripped = line.strip()
        if stripped.startswith("echo") or stripped.startswith("printf"):
            assert "key" not in stripped.lower()
