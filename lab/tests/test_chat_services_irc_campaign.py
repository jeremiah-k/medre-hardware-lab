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
        "--irc-container",
        "--image-id-irc",
    ):
        assert flag in qualify_source
    # The verdict record hashes every runner file, the new helper included.
    assert "irc_support.py" in qualify_source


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
            assert {"host", "port", "container"} <= keywords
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
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "IRC" in readme
