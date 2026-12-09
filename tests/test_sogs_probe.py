"""Offline checks for the SOGS lane's health/poll probe.

The probe module must import with the standard library alone (the crypto
bindings it uses live only in the sogs image), so these checks load it in
the lab's own test environment and assert the lane's network and identity
contracts statically. The live round-trip proof is the one-shot
`sogs-probe` run in docs/sogs-qualification.md.
"""

from __future__ import annotations

import importlib.util
import inspect
import re
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "lab" / "session" / "probe.py"


@pytest.fixture(scope="module")
def probe_module():
    spec = importlib.util.spec_from_file_location("sogs_lane_probe", PROBE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def probe_source() -> str:
    return PROBE.read_text()


def test_probe_imports_with_stdlib_only(probe_source: str):
    """Module-level imports are standard library only: nacl and the oxen
    bindings live only in the sogs image, so they must be imported lazily
    inside the functions that need them."""
    top_imports = re.findall(r"^(?:import|from) (.+)$", probe_source, re.M)
    for name in top_imports:
        module = name.split(" ")[0].split(".")[0]
        assert module not in (
            "nacl",
            "session_util",
            "sogs",
        ), f"{module} must be imported lazily, not at module level"


def test_probe_targets_loopback_and_in_network_hosts_only(probe_module):
    """The probe's only permitted HTTP peer is the local SOGS server: the
    in-network service hostname and host loopback names. This is the
    offline guarantee: no Session or other remote host can be probed."""
    allowed = getattr(probe_module, "ALLOWED_HOSTS", None)
    assert allowed is not None, "the probe must declare an ALLOWED_HOSTS contract"
    assert allowed == {"sogs", "127.0.0.1", "localhost"}


def test_probe_refuses_off_contract_urls(probe_module):
    """An https URL or any host outside the allowlist is refused before any
    request is made."""
    for bad in (
        "https://sogs:3030",
        "http://example.com",
        "http://session.oxen.io",
        "http://10.1.2.3:3030",
        "ftp://sogs:3030",
    ):
        with pytest.raises(ValueError):
            probe_module.check_base_url(bad)
    for good in ("http://sogs:3030", "http://127.0.0.1:8010", "http://localhost:3030"):
        assert probe_module.check_base_url(good).startswith("http://")


def test_probe_checks_cover_the_qualification_sequence(probe_module):
    """The declared check sequence proves the seeded room through the
    client-facing API: the pinned source is active, unauthenticated
    capabilities and the room viewer answer, the blinded room and pollInfo
    APIs answer, and one posted message round-trips the message cursor."""
    names = [check.name for check in probe_module.CHECKS]
    assert names == [
        "pinned-source-active",
        "capabilities",
        "room-view",
        "blinded-room",
        "poll-info",
        "post-message",
        "poll-round-trip",
        "cursor-settled",
    ]


def test_probe_generates_an_ephemeral_identity(probe_module, probe_source: str):
    """The synthetic identity is generated at run time from the OS random
    source inside the probe process: no mnemonic, no committed seed, no
    key material in the source."""
    assert "mnemonic" not in probe_source.lower()
    assert not re.search(r"[0-9a-f]{64}", probe_source), "no committed key material"
    identity_src = inspect.getsource(probe_module.build_identity)
    assert "os.urandom" in identity_src or "secrets.token_bytes" in identity_src


def test_probe_never_prints_identity_material(probe_source: str):
    """Printed output records facts, never keys or signatures."""
    for m in re.finditer(r"print\(([^)]*)\)", probe_source, re.S):
        args = m.group(1)
        assert not re.search(r"\b(privkey|private_key|seed|sig)\b", args)
        assert "headers" not in args


def test_probe_never_follows_a_redirect(probe_module, probe_source: str):
    """The offline contract holds for every exchange, not only the first
    request: the shared opener refuses a redirect instead of following it,
    so an in-network peer cannot bounce the probe at a remote host."""
    handler = probe_module._RefuseRedirects()
    with pytest.raises(urllib.error.URLError):
        handler.redirect_request(
            None, None, 302, "Found", {}, "https://getsession.org/"
        )
    assert "_OPENER.open(" in probe_source
    assert "urllib.request.urlopen(" not in probe_source


def test_probe_derives_blinding_from_public_data_only(probe_module):
    """The blinded-domain factor needs the running server's public key; the
    probe reads it from the PUBLIC room viewer page (the join URL every
    visitor sees), never from server key material."""
    src = inspect.getsource(probe_module.fetch_server_pubkey)
    assert "/r/" in src, "the helper scrapes the public room viewer page"
    assert "public_key" in src
    assert "key_x25519" not in src and "sogs.crypto" not in src
