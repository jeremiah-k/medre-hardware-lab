"""Offline contracts for the Session SDK qualification lane."""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "session"))
import session_support  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SESSION_DIR = ROOT / "lab" / "session"

SDK_PIN = "session-python==1.0.5"


@pytest.fixture(scope="module")
def runner_script():
    return (SESSION_DIR / "qualify-sdk.sh").read_text(encoding="utf-8")


def test_sdk_runner_checks_arguments_before_any_lane_work(runner_script):
    assert 'echo "Usage: $0 --evidence-dir DIR' in runner_script
    assert 'echo "Unknown argument: $1" >&2' in runner_script
    assert '"--evidence-dir is required" >&2' in runner_script


@pytest.mark.parametrize(
    "argv,exit_code",
    [
        ([], 0),
        (["--help"], 0),
        (["--bogus"], 2),
        (["--checkout"], 2),
        (["--medre-version", "0.3"], 2),
        (["--evidence-dir"], 2),
    ],
)
def test_sdk_runner_argument_gate_exit_codes(tmp_path, argv, exit_code):
    result = subprocess.run(
        ["bash", str(SESSION_DIR / "qualify-sdk.sh"), *argv],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == exit_code, result.stderr


def test_sdk_runner_refuses_an_existing_evidence_directory(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    result = subprocess.run(
        ["bash", str(SESSION_DIR / "qualify-sdk.sh"), "--evidence-dir", str(evidence)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 2
    assert "fresh evidence directory" in result.stderr


def test_sdk_runner_is_docker_free_and_installs_the_declared_sdk(runner_script):
    """The SDK lane installs the adapter's declared session-python pin; the
    version comes from the pinned checkout's metadata, never a lab-side
    copy that can drift from what the adapter declares."""
    assert "docker" not in runner_script
    assert "declared-sdk" in runner_script
    installs = re.findall(r"pip install [^\n]*", runner_script)
    assert any("$sdk_requirement" in line for line in installs), installs
    assert not any(
        re.search(r"session-python==\d", line) for line in installs
    ), installs
    # The wheel rides --no-deps, so pip cannot re-resolve core or SDK.
    assert "--no-deps" in runner_script


def test_sdk_runner_gates_the_sdk_before_the_suite(runner_script):
    """A missing or off-version SDK is a different evidence class: the
    runner refuses it before pytest, and the verdict rechecks it again."""
    assert "assert-sdk" in runner_script
    assert runner_script.index("assert-sdk") < runner_script.index("-m pytest")


def test_sdk_runner_selects_the_adapter_s_sdk_suite(runner_script):
    assert 'sdk_args=(-m "sdk")' in runner_script
    assert "write-sdk-verdict" in runner_script
    # The suite status survives the tee into the evidence log, and a failed
    # suite still fails the script after the verdict is recorded.
    assert 'pipeline_status=("${PIPESTATUS[@]}")' in runner_script
    assert '"${pipeline_status[1]}" -ne 0' in runner_script
    assert '[ "$suite_status" -eq 0 ]' in runner_script


def test_sdk_runner_qualifies_the_pinned_checkout(runner_script):
    assert runner_script.count("verify-checkout") >= 2
    subprocess.run(["bash", "-n", str(SESSION_DIR / "qualify-sdk.sh")], check=True)


def test_sdk_runner_uses_an_isolated_temporary_environment(runner_script):
    """The campaign venv lives in a mktemp directory removed at exit, not
    inside the evidence directory."""
    assert "mktemp -d" in runner_script
    assert "trap 'rm -rf" in runner_script
    assert '"$campaign_dir/venv"' in runner_script
    assert "$evidence/venv" not in runner_script


def test_declared_sdk_requirement_comes_from_the_adapter_metadata(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\n"
        "name = 'medre-adapter-session'\n"
        "dependencies = ['medre>=0.3.2', 'session-python==1.0.5']\n",
        encoding="utf-8",
    )
    assert session_support.declared_sdk_requirement(pyproject) == SDK_PIN


def test_declared_sdk_requirement_matches_normalized_names(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\ndependencies = ['Session_Python==1.0.5']\n",
        encoding="utf-8",
    )
    assert (
        session_support.declared_sdk_requirement(pyproject) == "Session_Python==1.0.5"
    )


@pytest.mark.parametrize(
    "dependencies",
    [
        "[]",
        "['medre>=0.3.2']",
        "['session-python==1.0.5', 'session-python==1.0.4']",
        "['session-python>=1.0.5']",
    ],
)
def test_declared_sdk_requirement_refuses_malformed_metadata(tmp_path, dependencies):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        f"[project]\nname = 'medre-adapter-session'\ndependencies = {dependencies}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="session-python"):
        session_support.declared_sdk_requirement(pyproject)


def test_declared_sdk_requirement_refuses_unreadable_metadata(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("this is not toml\n", encoding="utf-8")
    with pytest.raises(ValueError):
        session_support.declared_sdk_requirement(pyproject)


@pytest.mark.parametrize(
    "requirement,expected",
    [
        (SDK_PIN, "1.0.5"),
        ("session-python==1.0.5\n", "1.0.5"),
    ],
)
def test_sdk_pin_version_reads_the_declared_version(requirement, expected):
    assert session_support.sdk_pin_version(requirement) == expected


@pytest.mark.parametrize(
    "requirement",
    [
        "session-python",
        "session-python>=1.0.5",
        "session-python~=1.0",
        "other==1.0.5",
        "",
    ],
)
def test_sdk_pin_version_refuses_non_exact_pins(requirement):
    with pytest.raises(ValueError, match="exact"):
        session_support.sdk_pin_version(requirement)


def test_sdk_presence_gate_requires_the_declared_version(monkeypatch):
    monkeypatch.setattr(
        session_support,
        "installed_versions",
        lambda names: {"session-python": "1.0.5"},
    )
    session_support.assert_sdk_present(SDK_PIN)
    monkeypatch.setattr(
        session_support,
        "installed_versions",
        lambda names: {"session-python": None},
    )
    with pytest.raises(RuntimeError, match="requires session-python==1.0.5"):
        session_support.assert_sdk_present(SDK_PIN)
    monkeypatch.setattr(
        session_support,
        "installed_versions",
        lambda names: {"session-python": "1.0.4"},
    )
    with pytest.raises(RuntimeError, match="requires session-python==1.0.5"):
        session_support.assert_sdk_present(SDK_PIN)


def make_wheel(tmp_path):
    wheel = tmp_path / "medre_adapter_session-0.3.0-py3-none-any.whl"
    wheel.write_bytes(b"synthetic sdk wheel")
    return wheel


def install_fake_environment(monkeypatch, *, sdk, core, wheel_matches=True):
    versions = {
        "medre": core,
        "session-python": sdk,
    }
    monkeypatch.setattr(
        session_support,
        "installed_versions",
        lambda names: {name: versions.get(name, "test") for name in names},
    )
    monkeypatch.setattr(
        session_support, "installed_wheel_matches", lambda digest: wheel_matches
    )


def test_sdk_verdict_passes_when_every_gate_holds(tmp_path, monkeypatch):
    wheel = make_wheel(tmp_path)
    install_fake_environment(monkeypatch, sdk="1.0.5", core="0.3.9")
    document = session_support.write_sdk_verdict(
        tmp_path,
        adapter_ref="a" * 40,
        medre_version="0.3.9",
        status=0,
        wheel=wheel,
        checkout_pinned=True,
        sdk_requirement=SDK_PIN,
    )
    assert document["qualification"] == "session_sdk_prototype"
    assert document["lane"] == "sdk"
    assert document["sdk_requirement"] == SDK_PIN
    assert document["pytest_args"] == ["-m", "sdk"]
    assert document["packages"]["session-python"] == "1.0.5"
    assert set(document["runner_sha256"]) == set(session_support.SDK_RUNNER_FILES)
    assert all(document["checks"].values())
    assert document["verdict"] == "pass"
    stored = json.loads((tmp_path / "verdict.json").read_text(encoding="utf-8"))
    assert stored == document


@pytest.mark.parametrize(
    "sdk_version,installed_core,pinned,suite_status,expected",
    [
        ("1.0.5", "0.3.9", True, 0, "pass"),
        (None, "0.3.9", True, 0, "failed"),
        ("1.0.4", "0.3.9", True, 0, "failed"),
        ("1.0.5", "0.3.4", True, 0, "failed"),
        ("1.0.5", None, True, 0, "failed"),
        ("1.0.5", "0.3.9", False, 0, "failed"),
        ("1.0.5", "0.3.9", True, 1, "failed"),
    ],
)
def test_sdk_verdict_rechecks_the_environment_at_verdict_time(
    tmp_path, monkeypatch, sdk_version, installed_core, pinned, suite_status, expected
):
    """The run-time gates saw one environment; the verdict only blesses the
    one still installed. A missing or off-version SDK, a wrong core, a
    checkout drift, or a failed suite each fail the verdict closed."""
    wheel = make_wheel(tmp_path)
    install_fake_environment(monkeypatch, sdk=sdk_version, core=installed_core)
    document = session_support.write_sdk_verdict(
        tmp_path,
        adapter_ref="a" * 40,
        medre_version="0.3.9",
        status=suite_status,
        wheel=wheel,
        checkout_pinned=pinned,
        sdk_requirement=SDK_PIN,
    )
    assert document["checks"]["sdk_environment"] == (sdk_version == "1.0.5")
    assert document["checks"]["released_core_version"] == (installed_core == "0.3.9")
    assert document["checks"]["pinned_checkout"] is pinned
    assert document["verdict"] == expected


def test_sdk_verdict_refuses_a_wheel_provenance_mismatch(tmp_path, monkeypatch):
    wheel = make_wheel(tmp_path)
    install_fake_environment(
        monkeypatch, sdk="1.0.5", core="0.3.9", wheel_matches=False
    )
    document = session_support.write_sdk_verdict(
        tmp_path,
        adapter_ref="a" * 40,
        medre_version="0.3.9",
        status=0,
        wheel=wheel,
        checkout_pinned=True,
        sdk_requirement=SDK_PIN,
    )
    assert document["checks"]["wheel_provenance"] is False
    assert document["verdict"] == "failed"


def test_sdk_verdict_fails_closed_on_a_missing_wheel(tmp_path, monkeypatch):
    """Without the built wheel there is no provenance to record: no verdict
    is written rather than a pass without evidence."""
    install_fake_environment(monkeypatch, sdk="1.0.5", core="0.3.9")
    with pytest.raises(OSError):
        session_support.write_sdk_verdict(
            tmp_path,
            adapter_ref="a" * 40,
            medre_version="0.3.9",
            status=0,
            wheel=tmp_path / "absent.whl",
            checkout_pinned=True,
            sdk_requirement=SDK_PIN,
        )
    assert not (tmp_path / "verdict.json").exists()


def test_sdk_verdict_fails_closed_on_a_malformed_requirement(tmp_path, monkeypatch):
    install_fake_environment(monkeypatch, sdk="1.0.5", core="0.3.9")
    with pytest.raises(ValueError, match="exact"):
        session_support.write_sdk_verdict(
            tmp_path,
            adapter_ref="a" * 40,
            medre_version="0.3.9",
            status=0,
            wheel=make_wheel(tmp_path),
            checkout_pinned=True,
            sdk_requirement="session-python>=1.0.5",
        )
    assert not (tmp_path / "verdict.json").exists()


def test_sdk_documentation_describes_the_lane():
    guide = (ROOT / "docs" / "session-qualification.md").read_text(encoding="utf-8")
    assert "qualify-sdk.sh" in guide
    assert "session_sdk_prototype" in guide
    assert '"sdk"' in guide
    assert "package metadata" in guide
    # The SDK lane is still a fake-swarm lane: no Session network, no real
    # keys, and no release metadata.
    assert "no Session network" in guide
    assert "no real keys" in guide


@pytest.mark.parametrize(
    "payload",
    ["not JSON", "[]", '{"archive_info": null}', '{"archive_info": {"hashes": []}}'],
)
def test_malformed_wheel_metadata_is_not_provenance(monkeypatch, payload):
    from types import SimpleNamespace

    monkeypatch.setattr(
        session_support,
        "distribution",
        lambda name: SimpleNamespace(read_text=lambda path: payload),
    )
    assert not session_support.installed_wheel_matches("a" * 64)


@pytest.mark.parametrize("runner", ["qualify.sh", "qualify-sdk.sh"])
@pytest.mark.parametrize(
    "suite,log,expected", [(0, 0, 0), (5, 0, 5), (0, 1, 1), (5, 1, 1)]
)
def test_pipeline_outcome_requires_log_capture(runner, suite, log, expected):
    text = (SESSION_DIR / runner).read_text(encoding="utf-8")
    start = text.index('pipeline_status=("${PIPESTATUS[@]}")')
    end = text.index("set -e", start)
    script = (
        f"(exit {suite}) | (exit {log})\n"
        + text[start:end]
        + '\nexit "$suite_status"\n'
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, timeout=5)
    assert result.returncode == expected


@pytest.mark.parametrize("runner", ["qualify.sh", "qualify-sdk.sh"])
def test_campaign_does_not_inherit_python_or_pytest_overrides(runner):
    import os

    text = (SESSION_DIR / runner).read_text(encoding="utf-8")
    line = next(
        line for line in text.splitlines() if line.startswith("unset PYTHONPATH")
    )
    variables = (
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    )
    env = {**os.environ, **dict.fromkeys(variables, "caller-override")}
    result = subprocess.run(
        ["bash", "-c", line + "\nenv"],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0
    assert not any(f"{name}=" in result.stdout for name in variables)
    assert text.index(line) < text.index(" -m venv ")


@pytest.mark.parametrize("runner", ["qualify.sh", "qualify-sdk.sh"])
def test_campaign_propagates_dependency_reader_failure(runner):
    text = (SESSION_DIR / runner).read_text(encoding="utf-8")
    start = text.index('test_requirements="$(')
    end = text.index("mapfile -t test_deps", start)
    snippet = text[start:end]
    result = subprocess.run(
        [
            "bash",
            "-c",
            "set -euo pipefail\ncampaign_python=false\nroot=.\ncheckout=.\n"
            + snippet
            + "\necho continued",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "continued" not in result.stdout
