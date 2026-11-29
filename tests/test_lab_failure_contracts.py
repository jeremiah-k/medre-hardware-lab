"""Contracts for the owned failure paths: release, restoration, access.

A failed bring-up must not leave a half-started rig behind, a failed
sender launch must not leave a sender behind, and an access decision
must fail closed: a tool that does not answer is a refusal, not a pass.

These tests are offline: the shell contracts are checked against the
committed scripts, the Python contracts against the real functions with
the Docker calls replaced.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "lab" / "tools"


def load(name: str):
    """A lab tool, loaded from its file."""
    path = TOOLS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"lab_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(TOOLS))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(TOOLS))
    return module


# --- bring-up failure: release and diagnostics --------------------------------


@pytest.mark.parametrize(
    "entry",
    ("lab/up.sh", "lab/openhop-bridge/bridge_up.sh"),
)
def test_a_failed_bring_up_releases_the_services_it_started(entry):
    """The services this run started are released; the rest are left alone."""
    script = (ROOT / entry).read_text(encoding="utf-8")
    assert "record_pre_existing_containers" in script
    assert "started_by_this_run" in script
    assert "capture_failure_diagnostics" in script
    # The release happens on the explicit failure path AND on an
    # unexpected command failure.
    assert "trap on_unexpected_failure ERR" in script
    assert "docker rm -f" in script
    # The logs of the released services are kept for the record.
    assert "docker logs" in script


@pytest.mark.parametrize(
    "entry",
    ("lab/up.sh", "lab/openhop-bridge/bridge_up.sh"),
)
def test_the_health_waits_run_within_an_exact_budget(entry):
    """No health wait can outrun the deadline it was given."""
    script = (ROOT / entry).read_text(encoding="utf-8")
    assert "wait_healthy()" in script
    assert 'timeout "${remaining}s" docker inspect' in script
    assert "deadline=$((SECONDS + limit))" in script


def test_the_bridge_bring_up_records_the_last_bringup():
    """'preset save' must see the bridge rig, not a stale record."""
    script = (ROOT / "lab/openhop-bridge/bridge_up.sh").read_text(encoding="utf-8")
    assert "lab/last_bringup.py --topology openhop-radio" in script
    assert "--expected-lock-sha256" in script


# --- the detached sender ------------------------------------------------------


def test_a_sender_launch_that_times_out_still_removes_its_container(monkeypatch):
    """The container may exist even when the launch timed out."""
    sender_module = load("openhop_peer_send")
    observed: list[list[str]] = []

    def docker(command, **kwargs):
        observed.append(command)
        if command[1] == "compose":
            raise subprocess.TimeoutExpired(command, kwargs.get("timeout"))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(sender_module.subprocess, "run", docker)
    sender = sender_module.PeerSender()
    with pytest.raises(subprocess.TimeoutExpired):
        sender.start(
            sender_module.peer_send_command("openhop-bridge", 1, "p", 1.0, "h")
        )
    assert ["docker", "rm", "-f", sender.name] in observed
    assert sender.started is False


def test_a_failing_removal_still_stops_the_sender(monkeypatch):
    """The cleanup is independent: a failed removal leaves no live sender."""
    sender_module = load("openhop_peer_send")
    observed: list[list[str]] = []

    def docker(command, **kwargs):
        observed.append(command)
        if command[1] == "rm":
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="busy")
        if command[1] == "stop":
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(sender_module.subprocess, "run", docker)
    sender = sender_module.PeerSender()
    sender.started = True
    outcome = sender.close()
    assert outcome["removed"] is False
    assert outcome["stopped"] is True
    assert outcome["errors"]
    assert ["docker", "stop", sender.name] in observed


def test_a_failing_removal_never_raises(monkeypatch):
    """The rig restoration that follows a sender must not be skipped."""
    sender_module = load("openhop_peer_send")

    def docker(command, **kwargs):
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="busy")

    monkeypatch.setattr(sender_module.subprocess, "run", docker)
    sender = sender_module.PeerSender()
    sender.started = True
    outcome = sender.close()
    assert outcome["removed"] is False
    assert sender.started is False


# --- access decisions ---------------------------------------------------------


def test_an_acl_tool_that_does_not_answer_is_a_refusal(monkeypatch, tmp_path):
    """A silent ACL tool must not make a file look readable."""
    access = load("openhop_config_access")
    config = tmp_path / "config.yaml"
    config.write_text("x: 1\n", encoding="utf-8")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("getfacl", 30)

    monkeypatch.setattr(access.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(access.subprocess, "run", timeout)
    assert access.acl_readable(config, 1000) is False

    monkeypatch.setattr(access, "uid_can_read", lambda path, uid=1000: False)
    with pytest.raises(access.AccessRefused):
        access.grant(config, 1000)


def test_a_missing_config_path_is_never_a_silent_pass(tmp_path, capsys):
    """The check refuses a path it never looked at."""
    access = load("openhop_config_access")
    missing = tmp_path / "absent.yaml"
    assert access.main(["check", str(missing)]) == 1
    assert "does not exist" in capsys.readouterr().err


def test_the_fault_settings_contract_names_the_proxy_identity(monkeypatch, tmp_path):
    """The fault settings file is checked against the proxy's identity."""
    access = load("openhop_config_access")
    monkeypatch.setenv("LAB_UID", "4242")
    assert access.fault_proxy_uid() == 4242
    settings = tmp_path / "fault.json"
    settings.write_text("{}", encoding="utf-8")
    settings.chmod(0o600)
    assert access.fault_settings_readable(settings, 4242) is False
    message = access.fault_settings_refusal(settings)
    assert "4242" in message
    assert "LAB_UID" in message


def test_the_fault_settings_are_published_readable(monkeypatch, tmp_path):
    """The published settings file goes through the access contract."""
    settings_module = load("openhop_fault_settings")
    seen: list[Path] = []

    def ensure(path, uid=None):
        seen.append(Path(path))

    monkeypatch.setattr(settings_module, "ensure_fault_settings_readable", ensure)
    target = tmp_path / "fault.json"
    settings_module.write_fault(target, {"drop": True})
    assert seen == [target]
    assert target.is_file()


def test_arming_a_fault_refuses_when_the_proxy_cannot_read_it(monkeypatch, tmp_path):
    """A case that cannot arm must not look like a case that ran."""
    settings_module = load("openhop_fault_settings")
    access = load("openhop_config_access")

    def refuse(path, uid=None):
        raise access.AccessRefused("the proxy cannot read the settings")

    monkeypatch.setattr(settings_module, "ensure_fault_settings_readable", refuse)
    with pytest.raises(access.AccessRefused):
        settings_module.write_fault(tmp_path / "fault.json", {"drop": True})
