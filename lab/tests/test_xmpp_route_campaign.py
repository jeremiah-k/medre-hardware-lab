"""Offline contracts for the XMPP lab-route campaign."""

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "xmpp"))

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "chat-services"))
from irc_support import image_reference  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
XMPP = ROOT / "lab" / "xmpp"


@pytest.fixture(scope="module")
def shell_source():
    return (XMPP / "qualify.sh").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def runner_source():
    return (XMPP / "qualify.py").read_text(encoding="utf-8")


def test_qualify_shell_pins_both_server_images_and_stays_valid_bash(shell_source):
    pins = re.findall(r"(?:SYNAPSE|PROSODY)_IMAGE:-([^\s\"}]+)", shell_source)
    assert len(pins) == 2, pins
    for pin in pins:
        image_reference(pin)
    subprocess.run(["bash", "-n", str(XMPP / "qualify.sh")], check=True)


@pytest.mark.parametrize(
    "argv,exit_code",
    [
        ([], 0),
        (["--help"], 0),
        (["-h"], 0),
        (["--xmpp-wheel"], 2),
        (["--xmpp-wheel", "/nonexistent wheel"], 2),
        (["--bogus"], 2),
    ],
)
def test_qualify_shell_checks_arguments_before_any_docker_call(argv, exit_code):
    result = subprocess.run(
        ["bash", str(XMPP / "qualify.sh"), *argv],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == exit_code


def test_qualify_shell_preallocates_the_upload_port_mapping(shell_source):
    # http_external_url is written into the server config before the
    # container exists, so the host-mapped port cannot be ephemeral.
    assert "preallocate_loopback_port" in shell_source
    assert re.search(
        r'-p "?127\.0\.0\.1:\$http_port:5280"?', shell_source
    ), shell_source
    assert "render-prosody-config" in shell_source
    # The c2s mapping stays ephemeral: no configuration needs it in advance.
    assert "-p 127.0.0.1::5222" in shell_source


def test_qualify_shell_provisions_accounts_and_trusts_the_chain(shell_source):
    # Disposable accounts are registered through prosodyctl before the
    # server starts; the route process trusts the runtime CA chain through
    # the IRC pattern's environment variable.
    assert "prosodyctl" in shell_source
    assert "register" in shell_source
    assert "SSL_CERT_FILE" in shell_source
    assert "openssl req -x509" in shell_source
    assert "DNS:conference.localhost" in shell_source


def test_negative_case_controls_the_refused_source(runner_source):
    # A plain client without the guard must download the rewritten URL
    # byte-identically, so the recorded fetch_exhausted can only be the
    # guard's decision, not a dead or mismatched source.
    assert "fetch_bytes(lookalike)" in runner_source
    # The room timeline is re-read after a settle window, so a late
    # downstream write cannot escape the exactly-one assertion; the
    # recheck compares event identity, never whole events, because the
    # timeline carries per-request delivery metadata.
    assert "MEDIA_SETTLE_SECONDS" in runner_source
    assert "for event in recheck" in runner_source
    assert '["event_id"] for event in events' in runner_source


def test_runner_downloads_media_authenticated_only(runner_source):
    # The pinned Synapse serves the authenticated download endpoint only,
    # and reading the case bytes through the legacy unauthenticated route
    # would let a misconfigured server pass the byte-identity case.
    assert "_matrix/client/v1/media/download" in runner_source
    assert "_matrix/media/v3/download" not in runner_source


def test_qualify_shell_teardown_and_scan_run_after_the_runner(shell_source):
    assert "teardown.json" in shell_source
    assert "prosody.cid" in shell_source
    assert "container.cid" in shell_source
    assert "scan-credentials" in shell_source
    assert ".xmpp-scan-secret" in shell_source
    # The scan runs even when the qualification failed.
    assert "runner_status" in shell_source
    assert "${PIPESTATUS[1]}" in shell_source
    # Both CA key representations are scan needles.
    assert "lab_ca_key_pem" in shell_source
    # The scan is part of EXIT finalization: it runs after the container
    # logs are collected, so every file the campaign wrote is inside the
    # scan, on the failure paths too.
    finalization = shell_source[
        shell_source.index("cleanup() {") : shell_source.index("trap cleanup EXIT")
    ]
    assert "docker logs" in finalization
    assert "scan-credentials" in finalization
    assert finalization.index("docker logs") < finalization.index("scan-credentials")
    # A failed scan cannot masquerade as a passing campaign: the EXIT
    # handler flips the preserved status it exits with.
    assert "status=1" in finalization


def test_qualify_shell_passes_paths_as_data_not_source(shell_source):
    # A checkout path carrying a quote must survive the port allocator's
    # interpreter: the path travels as argv data, never as Python source.
    assert "'$xmpp_support'" not in shell_source
    assert "sys.argv[1]" in shell_source


def test_qualify_shell_writes_the_scan_input_before_any_container(shell_source):
    # A bring-up failure must leave the scan needles on disk for the
    # EXIT scan, so the input file is written right where the disposable
    # passwords are generated, before the XMPP accounts and containers
    # that hold them exist.
    assert shell_source.index('>"$evidence/.xmpp-scan-secret"') < shell_source.index(
        "prosody_run=("
    )


def test_counterpart_imports_slixmpp_lazily():
    source = (XMPP / "counterpart.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    # Module-level imports only: slixmpp must stay a lazy import inside
    # the campaign functions, exactly like pydle in the IRC campaign.
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    # The lab environment has no slixmpp: the counterpart is campaign-only.
    assert "slixmpp" not in imported
    # TLS verification stays on, with the campaign CA honored like the
    # adapter's own binding does.
    assert "create_default_context" in source
    assert "urn:xmpp:sid:0" in source


def test_runner_reuses_the_chat_services_matrix_plumbing(runner_source):
    # The lane imports the shared Synapse/Matrix plumbing under a distinct
    # module name instead of copying it.
    assert "spec_from_file_location" in runner_source
    assert "write_credentials_json" in runner_source
    assert "RuntimeBuilder" in runner_source
    assert "MEDRE_ADAPTER__XMPP_BRIDGE__PASSWORD" in runner_source
    # The sanctioned knob, never a weakened guard.
    assert "ALLOWED_ATTACHMENT_HOST" in runner_source
    # Evidence stays inside the private fence.
    assert "runner_sha256" in runner_source
    assert "wheel_sha256" in runner_source


def test_runner_cases_cover_the_five_legs(runner_source):
    for case in (
        "text_muc",
        "text_direct",
        "attachment_inbound",
        "attachment_outbound",
        "ssrf_refused",
    ):
        assert f'"{case}"' in runner_source
    # The negative case is the corrected shape: an allowlisted host's
    # name that resolves to loopback, refused at fetch resolution.
    assert "rewrite_upload_host" in runner_source
    assert "localhost" in runner_source
    assert "fetch_exhausted" in runner_source


def test_runner_checks_the_store_not_just_the_wire(runner_source):
    assert "message.file" in runner_source
    assert "unavailable_reason" in runner_source
    assert "attachment_blobs" in runner_source
    assert "delivery_receipts" in runner_source
    # Every receipt row is validated in full: the fixed columns and the
    # attempt number on the attachment legs too, not only the native id.
    assert "rows[2][:3]" in runner_source
    assert "rows[2][4]" in runner_source
    assert "trusted_rooms" in runner_source or "urn:xmpp:sid:0" in runner_source


def test_documentation_describes_the_xmpp_campaign():
    guide = (ROOT / "docs" / "xmpp-qualification.md").read_text(encoding="utf-8")
    assert "prosodyim/prosody@sha256:" in guide
    assert "SSL_CERT_FILE" in guide
    assert "preallocated" in guide
    assert "credential-scan.json" in guide
    assert "teardown.json" in guide
    assert "allowed_attachment_hosts" in guide
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "XMPP" in readme
    assert "xmpp-qualification" in readme
