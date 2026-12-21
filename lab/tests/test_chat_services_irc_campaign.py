"""Offline contracts for the IRC chat-services qualification."""

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "chat-services"))
from irc_support import image_reference  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CHAT_SERVICES = ROOT / "lab" / "chat-services"

# The frozen negotiation set of the IRC adapter's first release; the
# counterpart fixture only needs a subset of it.
FROZEN_ADAPTER_CAPABILITIES = {
    "cap-notify",
    "echo-message",
    "extended-join",
    "message-tags",
    "multi-prefix",
    "sasl",
    "server-time",
}


@pytest.fixture(scope="module")
def qualify_source():
    return (CHAT_SERVICES / "qualify.py").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def boundaries_tree():
    return ast.parse((CHAT_SERVICES / "wire_boundaries.py").read_text(encoding="utf-8"))


def test_qualify_shell_ergo_gate_uses_the_exact_loop_key():
    """A reformatted subscript key silently skips the whole ergo bring-up.

    The formatter inserts spaces into a literal dash subscript
    ("--irc-wheel" becomes "--irc - wheel"), so the gate must read the
    associative array through a variable.
    """
    script = (CHAT_SERVICES / "qualify.sh").read_text(encoding="utf-8")
    assert 'irc_flag="--irc-wheel"' in script
    assert "${selected[$irc_flag]-}" in script
    assert "selected[--" not in script
    assert "--irc - wheel" not in script
    # bash spells the pipeline status array in capitals.
    assert "${PIPESTATUS[1]}" in script


def test_qualify_shell_scans_in_the_exit_finalization_path():
    script = (CHAT_SERVICES / "qualify.sh").read_text(encoding="utf-8")
    assert "scan-credentials" in script
    assert ".irc-scan-secret" in script
    # The scan runs even when the qualification failed.
    assert "runner_status" in script
    # The scan lives inside the EXIT handler, after both container logs
    # are collected: the logs the trap writes are inside the scan
    # contract, on failure paths too.
    cleanup = script[script.index("cleanup() {") :]
    scan_at = cleanup.index("scan-credentials")
    assert cleanup.index('>"$evidence/synapse.log"') < scan_at
    assert cleanup.index('>"$evidence/ergo.log"') < scan_at
    assert cleanup.index("exit") > scan_at
    # The scan-input file is written where the credential is minted,
    # before the first container call in the IRC branch, so a bring-up
    # failure still exits through the teardown scan.
    branch = script[script.index("if [[ -n ${selected[$irc_flag]-} ]]") :]
    write_at = branch.index('>"$evidence/.irc-scan-secret"')
    assert branch.index("docker ") > write_at
    assert 'chmod 0600 "$evidence/.irc-scan-secret"' in script
    # The runner consumes the shell-minted credential as the wire secret.
    assert "--irc-sasl-password" in script


def test_qualify_shell_pins_both_server_images_and_stays_valid_bash():
    script = (CHAT_SERVICES / "qualify.sh").read_text(encoding="utf-8")
    pins = re.findall(r"(?:SYNAPSE|ERGO)_IMAGE:-([^\s\"}]+)", script)
    assert len(pins) == 2, pins
    for pin in pins:
        image_reference(pin)
    subprocess.run(["bash", "-n", str(CHAT_SERVICES / "qualify.sh")], check=True)


@pytest.mark.parametrize(
    "argv,exit_code",
    [
        ([], 0),
        (["--help"], 0),
        (["--irc-wheel"], 2),
        (["--irc-wheel", "/nonexistent wheel"], 2),
        (["--bogus"], 2),
    ],
)
def test_qualify_shell_checks_arguments_before_any_docker_call(argv, exit_code):
    result = subprocess.run(
        ["bash", str(CHAT_SERVICES / "qualify.sh"), *argv],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == exit_code


def test_qualify_runner_registers_the_irc_case(qualify_source):
    assert '"irc": ("pydle", irc_boundary)' in qualify_source
    for flag in (
        "--irc-wheel",
        "--irc-port",
        "--irc-oper-password",
        "--image-id-irc",
    ):
        assert flag in qualify_source
    # The reconnect leg kills the connection; docker restart would rebind
    # the ephemeral host port and the adapter would never find it again.
    assert "--irc-container" not in qualify_source
    assert "docker restart" not in (CHAT_SERVICES / "wire_boundaries.py").read_text(
        encoding="utf-8"
    )
    # The verdict record hashes every runner file, the new helper included.
    assert "irc_support.py" in qualify_source
    # The scan-input file belongs to the campaign script, not the runner:
    # a pre-runner failure must still exit through the teardown scan.
    assert ".irc-scan-secret" not in qualify_source
    assert "--irc-sasl-password" in qualify_source
    # DEBUG wire-log capture and the relay-ceiling measurement.
    assert "MEDRE_CHAT_QUALIFICATION_LOGLEVEL" in qualify_source
    assert "relay_ceiling" in qualify_source
    assert "(400, 440)" in qualify_source
    # The ceiling case is a real check: the expected relayed text is the
    # adapter's ceiling-truncated write, and the server relays it intact.
    assert "expected_relayed" in qualify_source
    assert "adapter_truncated_bytes" in qualify_source
    assert '"relayed_intact": received == expected_relayed' in qualify_source
    assert "assert received == expected_relayed" in qualify_source
    assert 'adapter_config["max_text_bytes"]' in qualify_source
    shell = (CHAT_SERVICES / "qualify.sh").read_text(encoding="utf-8")
    assert "genpasswd" in shell
    assert "--oper-password-hash" in shell
    # The IRC adapter's schema carries no bot_token field; the secret
    # environment field must be selected per provider.
    assert "SECRET_FIELD = {" in qualify_source
    assert '"irc": "SASL_PASSWORD"' in qualify_source


def test_irc_boundary_stays_off_the_runner_import_path(boundaries_tree):
    """pydle must stay a lazy import: the lab environment has no pydle."""
    imported = set()
    for node in ast.iter_child_nodes(boundaries_tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert "pydle" not in imported
    source = (CHAT_SERVICES / "wire_boundaries.py").read_text(encoding="utf-8")
    assert "async def irc_boundary" in source
    assert '"message-tags"' in source
    # The bridge account carries a long nick/user shape so the ceiling
    # measurement stresses the server's relay prefix.
    match = re.search(r'IRC_BRIDGE_NICKNAME = "([^"]+)"', source)
    assert match is not None and len(match.group(1)) >= 20
    assert "def observed" in source
    # The raw clients must leave cleanly: no auto-reconnect, and the
    # post-QUIT TLS teardown of the read loop is swallowed, so the
    # campaign log carries no rig-made ERROR lines.
    assert "RECONNECT_ON_ERROR = False" in source
    assert "except (ssl.SSLError, ConnectionError, OSError)" in source
    assert "wait_quit_done" in source
    # The counterpart never requests outside the adapter's frozen set.
    requested = ast.literal_eval(
        ast.parse(
            re.search(r"IRC_COUNTERPART_CAPABILITIES = (\{[^}]+\})", source).group(1)
        )
        .body[0]
        .value
    )
    assert requested <= FROZEN_ADAPTER_CAPABILITIES


def test_irc_boundary_signature_demands_the_server_coordinates(boundaries_tree):
    for node in ast.walk(boundaries_tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "irc_boundary":
            keywords = {arg.arg for arg in node.args.kwonlyargs}
            assert {"host", "port", "oper_name", "oper_password"} <= keywords
            # The campaign script hands in the minted SASL password so the
            # scanned secret is the credential the wire carries.
            assert "bridge_password" in keywords
            break
    else:
        raise AssertionError("irc_boundary fixture is missing")


def test_documentation_describes_the_irc_campaign():
    guide = (ROOT / "docs" / "chat-service-qualification.md").read_text(
        encoding="utf-8"
    )
    assert "--irc-wheel" in guide
    assert "ergochat/ergo@sha256:" in guide
    assert "SSL_CERT_FILE" in guide
    assert "MEDRE_CHAT_QUALIFICATION_LOGLEVEL" in guide
    assert "credential-scan.json" in guide
    assert "oper KILL" in guide
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "IRC" in readme
