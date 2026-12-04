"""Tests for `lab/websocket/gen-certs.sh` reuse gate, permissions, and logging."""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GEN_CERTS = ROOT / "lab/websocket/gen-certs.sh"


def _setup_isolated_gen_certs(tmp_path: Path) -> tuple[Path, Path]:
    script_dir = tmp_path / "lab/websocket"
    script_dir.mkdir(parents=True)
    script = script_dir / "gen-certs.sh"
    shutil.copy2(GEN_CERTS, script)
    state_dir = tmp_path / "lab/state/websocket"
    return script, state_dir


def _run_gen_certs(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )


def _cert_serial(cert_path: Path) -> str:
    return subprocess.check_output(
        ["openssl", "x509", "-in", str(cert_path), "-noout", "-serial"],
        text=True,
    ).strip()


def test_gen_certs_logs_all_four_sans_and_sets_permissions(tmp_path: Path) -> None:
    script, state_dir = _setup_isolated_gen_certs(tmp_path)
    result = _run_gen_certs(script)

    for san in (
        "DNS:ws-tls-front",
        "DNS:meshtasticd-ws",
        "DNS:localhost",
        "IP:127.0.0.1",
    ):
        assert san in result.stdout, f"missing SAN {san!r} in output:\n{result.stdout}"

    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((state_dir / "ca.key").stat().st_mode) == 0o600
    assert stat.S_IMODE((state_dir / "server.key").stat().st_mode) == 0o600
    assert stat.S_IMODE((state_dir / "ca.pem").stat().st_mode) == 0o644
    assert stat.S_IMODE((state_dir / "server.pem").stat().st_mode) == 0o644

    # Script sets umask 077 before key generation so keys are never transiently readable.
    assert "umask 077" in GEN_CERTS.read_text(encoding="utf-8")

    # Idempotent rerun reuses valid chained material.
    serial_before = _cert_serial(state_dir / "server.pem")
    rerun = _run_gen_certs(script)
    assert "present and current" in rerun.stdout
    assert _cert_serial(state_dir / "server.pem") == serial_before


def test_gen_certs_regenerates_when_server_key_does_not_match_cert(
    tmp_path: Path,
) -> None:
    script, state_dir = _setup_isolated_gen_certs(tmp_path)
    _run_gen_certs(script)
    serial_before = _cert_serial(state_dir / "server.pem")

    # Replace server.key with an unrelated key; reuse gate must detect mismatch.
    subprocess.run(
        ["openssl", "genrsa", "-out", str(state_dir / "server.key"), "2048"],
        check=True,
        capture_output=True,
    )
    rerun = _run_gen_certs(script)
    assert "Generating the lab WebSocket CA" in rerun.stdout
    assert _cert_serial(state_dir / "server.pem") != serial_before

    # Regenerated server.pem and server.key must match.
    cert_pub = subprocess.check_output(
        ["openssl", "x509", "-in", str(state_dir / "server.pem"), "-pubkey", "-noout"],
        text=True,
    )
    key_pub = subprocess.check_output(
        ["openssl", "pkey", "-in", str(state_dir / "server.key"), "-pubout"],
        text=True,
    )
    assert cert_pub == key_pub


def test_gen_certs_regenerates_when_server_cert_does_not_chain_to_ca(
    tmp_path: Path,
) -> None:
    script_a, state_a = _setup_isolated_gen_certs(tmp_path / "a")
    script_b, state_b = _setup_isolated_gen_certs(tmp_path / "b")
    _run_gen_certs(script_a)
    _run_gen_certs(script_b)

    # Plant a valid CA from a different run alongside server.pem/server.key.
    shutil.copy2(state_b / "ca.pem", state_a / "ca.pem")
    serial_before = _cert_serial(state_a / "server.pem")

    rerun = _run_gen_certs(script_a)
    assert "Generating the lab WebSocket CA" in rerun.stdout
    assert _cert_serial(state_a / "server.pem") != serial_before

    subprocess.run(
        [
            "openssl",
            "verify",
            "-CAfile",
            str(state_a / "ca.pem"),
            str(state_a / "server.pem"),
        ],
        check=True,
        capture_output=True,
    )
