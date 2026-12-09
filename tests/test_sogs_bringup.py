"""Offline checks for the SOGS lane's bring-up path in lab/up.sh.

Structure assertions only: they read the committed bring-up script and
never start a rig. The live bring-up proof is docs/sogs-qualification.md's
evidence section.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UP = ROOT / "lab" / "up.sh"


@pytest.fixture(scope="module")
def up() -> str:
    return UP.read_text()


def test_up_sh_has_a_standalone_session_path(up: str):
    """Bring-up mirrors the other opt-in standalone profiles: a flag, a
    mutually exclusive standalone block, a health wait on the server, and
    a version record section."""
    assert "--session) WITH_SESSION=1" in up
    # The session profile is standalone like the websocket profile: the
    # mutual exclusion check names every other topology flag.
    exclusion = re.search(r"if \(\(WITH_SESSION\)\) &&", up)
    assert exclusion is not None, "mutual exclusion check present"
    assert re.search(r"topology=\"session\"", up), "last-bringup topology recorded"
    assert re.search(r"version_record.py set session_profile", up)
    assert "medre-lab/sogs-lab:latest" in up, "skip-build branch checks the image"


def test_session_block_builds_only_the_sogs_image(up: str):
    """The standalone session path must not build the default rig's images."""
    block = up.split(
        "if ((WITH_SESSION)); then\n\tCOMPOSE=(docker compose --profile session)", 1
    )[1].split('log "Building images (mmrelay dev', 1)[0]
    assert "build --pull sogs" in block
    for rig_image in ("mmrelay-a", "synapse", "meshtasticd-a", "medre-relay"):
        assert f"build {rig_image}" not in block


def test_session_block_records_the_declared_base_and_deb_closure(up: str):
    """The version record names the pinned source revision, the declared
    base digest, the built image id and the oxen deb versions actually
    installed, so the floating deb closure is recorded at each bring-up."""
    block = up.split(
        "if ((WITH_SESSION)); then\n\tCOMPOSE=(docker compose --profile session)", 1
    )[1].split('log "Building images (mmrelay dev', 1)[0]
    assert "pysogs_declared_source:" in block
    assert "sogs_declared_base:" in block
    assert "sogs_image_id:" in block
    assert "sogs_debs:" in block
    assert "dpkg-query" in block, "installed deb versions are recorded"


def test_session_block_publishes_loopback_only(up: str):
    """The bring-up summary prints the room URL on the host loopback
    publish; the rig topology names no public host or Session endpoint."""
    block = up.split(
        "if ((WITH_SESSION)); then\n\tCOMPOSE=(docker compose --profile session)", 1
    )[1].split('log "Building images (mmrelay dev', 1)[0]
    assert "127.0.0.1:${LAB_SOGS_PORT}->3030" in block
    for forbidden in ("https://", "session.oxen.io", "getsession.org"):
        assert forbidden not in block
