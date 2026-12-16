"""Offline contracts for the Session prototype qualification lane."""

import ast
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


GIT_IDENTITY = ("-c", "user.name=Lab Test", "-c", "user.email=lab@example.invalid")


def run_git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *GIT_IDENTITY, *args],
        text=True,
        stderr=subprocess.STDOUT,
    ).strip()


@pytest.fixture(scope="module")
def runner_script():
    return (SESSION_DIR / "qualify.sh").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def support_tree():
    return ast.parse((SESSION_DIR / "session_support.py").read_text(encoding="utf-8"))


def make_pinned_checkout(tmp_path: Path) -> tuple[Path, Path, str]:
    """A lab root whose lock pins a fabricated checkout's HEAD."""
    checkout = tmp_path / "medre-adapter-session"
    checkout.mkdir()
    (checkout / "src").mkdir()
    (checkout / "src" / "marker.py").write_text("# pinned bytes\n", encoding="utf-8")
    # The real adapter ignores pytest's own artifacts; the fixture mirrors
    # that so cache checks behave as they do in a fetched checkout.
    (checkout / ".gitignore").write_text(
        "__pycache__/\n.pytest_cache/\n", encoding="utf-8"
    )
    run_git(checkout, "init", "-q", "-b", "main")
    run_git(checkout, "add", "-A")
    run_git(checkout, "commit", "-q", "-m", "prototype")
    head = run_git(checkout, "rev-parse", "HEAD")
    root = tmp_path / "labroot"
    root.mkdir()
    (root / "sources.lock.json").write_text(
        json.dumps(
            {
                session_support.SOURCE_KEY: {
                    "url": "https://github.com/jeremiah-k/medre-adapter-session.git",
                    "ref": head,
                }
            }
        ),
        encoding="utf-8",
    )
    return root, checkout, head


def test_runner_checks_arguments_before_any_lane_work(runner_script):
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
def test_runner_argument_gate_exit_codes(tmp_path, argv, exit_code):
    result = subprocess.run(
        ["bash", str(SESSION_DIR / "qualify.sh"), *argv],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == exit_code, result.stderr


def test_runner_refuses_an_existing_evidence_directory(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    result = subprocess.run(
        ["bash", str(SESSION_DIR / "qualify.sh"), "--evidence-dir", str(evidence)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 2
    assert "fresh evidence directory" in result.stderr


def test_runner_stays_docker_free_and_sdk_free(runner_script):
    """The prototype lane is an isolated-environment lane: no Docker, and
    no pip line may install the SDK."""
    assert "docker" not in runner_script
    installs = re.findall(r"pip install [^\n]*", runner_script)
    assert installs, "the runner must install its campaign environment"
    assert all("session" not in line for line in installs), installs
    # The wheel rides --no-deps, so the SDK never arrives transitively.
    assert "--no-deps" in runner_script


def test_runner_selects_the_adapter_s_own_sdk_free_lane(runner_script):
    assert 'sdk_free_args=(-m "not sdk")' in runner_script
    assert "assert-sdk-free" in runner_script
    # The suite status survives the tee into the evidence log.
    assert 'pipeline_status=("${PIPESTATUS[@]}")' in runner_script
    assert '"${pipeline_status[1]}" -ne 0' in runner_script
    # The verdict is recorded even after a failed suite, then the status
    # propagates as the script's own.
    assert "write-verdict" in runner_script
    assert '[ "$suite_status" -eq 0 ]' in runner_script


def test_runner_qualifies_the_pinned_checkout(runner_script):
    assert "verify-checkout" in runner_script
    # The checkout is verified before the suite and again before the
    # verdict records the pinned_checkout fact.
    assert runner_script.count("verify-checkout") >= 2
    subprocess.run(["bash", "-n", str(SESSION_DIR / "qualify.sh")], check=True)
    # The runner surfaces the helper's recovery hint: a checkout off its
    # pin tells the operator exactly which command moves it back.
    support_source = (SESSION_DIR / "session_support.py").read_text(encoding="utf-8")
    assert "medre-lab sources fetch" in support_source


def test_runner_resolves_a_relative_evidence_directory(runner_script):
    """A relative --evidence-dir must survive the suite's cd into the
    checkout: the runner resolves it to an absolute path."""
    assert 'evidence="$(cd "$evidence" && pwd -P)"' in runner_script


def test_support_module_stays_standard_library_only(support_tree):
    """The lab environment has no medre and no SDK; the helper must not
    need either."""
    imported = set()
    for node in ast.walk(support_tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert not imported & {"medre", "session_python", "pytest", "yaml", "aiohttp"}


def test_verify_checkout_requires_the_pinned_head(tmp_path):
    root, checkout, head = make_pinned_checkout(tmp_path)
    assert session_support.verify_checkout(root, checkout) == head
    moved = json.loads((root / "sources.lock.json").read_text(encoding="utf-8"))
    moved[session_support.SOURCE_KEY]["ref"] = "a" * 40
    (root / "sources.lock.json").write_text(json.dumps(moved), encoding="utf-8")
    with pytest.raises(ValueError, match="medre-lab sources fetch"):
        session_support.verify_checkout(root, checkout)


def test_verify_checkout_refuses_a_modified_checkout(tmp_path):
    root, checkout, head = make_pinned_checkout(tmp_path)
    (checkout / "src" / "marker.py").write_text("# edited\n", encoding="utf-8")
    with pytest.raises(ValueError, match="modified or untracked files"):
        session_support.verify_checkout(root, checkout)


def test_verify_checkout_refuses_untracked_files(tmp_path):
    root, checkout, head = make_pinned_checkout(tmp_path)
    (checkout / "tests").mkdir()
    (checkout / "tests" / "test_probe.py").write_text(
        "def test_probe():\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="modified or untracked files"):
        session_support.verify_checkout(root, checkout)


def test_verify_checkout_passes_pytest_caches_but_refuses_hidden_python(tmp_path):
    """Pytest artifacts the suite itself creates never trip the check;
    a test file hidden behind an ignore rule still does."""
    root, checkout, head = make_pinned_checkout(tmp_path)
    caches = checkout / "tests" / "__pycache__"
    caches.mkdir(parents=True)
    (caches / "probe.cpython-312.pyc").write_bytes(b"")
    (checkout / ".pytest_cache").mkdir()
    assert session_support.verify_checkout(root, checkout) == head
    hidden = checkout / "tests" / "test_probe.py"
    hidden.write_text("def test_probe():\n", encoding="utf-8")
    exclude = checkout / ".git" / "info" / "exclude"
    exclude.write_text("tests/test_probe.py\n", encoding="utf-8")
    with pytest.raises(ValueError, match="ignored Python files"):
        session_support.verify_checkout(root, checkout)


def test_verify_checkout_requires_a_lock_pin(tmp_path):
    root = tmp_path / "labroot"
    root.mkdir()
    (root / "sources.lock.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="does not pin"):
        session_support.verify_checkout(root, tmp_path)


def test_sdk_absence_gate_refuses_an_importable_sdk(monkeypatch):
    monkeypatch.setattr(session_support, "find_spec", lambda name: None)
    session_support.assert_sdk_free()
    monkeypatch.setattr(session_support, "find_spec", lambda name: object())
    with pytest.raises(RuntimeError, match="no session-python install"):
        session_support.assert_sdk_free()


def test_lane_test_dependencies_come_from_the_pinned_checkout(tmp_path):
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\n"
        "name = 'medre-adapter-session'\n"
        "[project.optional-dependencies]\n"
        "test = ['pytest-timeout==2.4.0', 'pytest==9.2.0', 'pytest-asyncio==1.5.0']\n",
        encoding="utf-8",
    )
    assert session_support.lane_test_dependencies(pyproject) == [
        "pytest-asyncio==1.5.0",
        "pytest-timeout==2.4.0",
        "pytest==9.2.0",
    ]


def test_verdict_records_the_lane_facts(tmp_path, monkeypatch):
    root, checkout, head = make_pinned_checkout(tmp_path)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    wheel = evidence / "medre_adapter_session-0.3.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel bytes")
    monkeypatch.setattr(
        session_support, "installed_versions", lambda names: {"medre": "0.3.4"}
    )
    monkeypatch.setattr(session_support, "installed_wheel_matches", lambda digest: True)
    document = session_support.write_verdict(
        evidence,
        adapter_ref=head,
        medre_version="0.3.4",
        status=0,
        wheel=wheel,
        checkout_pinned=True,
    )
    assert document["qualification"] == "session_sdk_free_prototype"
    assert document["adapter_ref"] == head
    assert document["pytest_args"] == ["-m", "not sdk"]
    assert document["verdict"] == "pass"
    assert all(document["checks"].values())
    assert set(document["runner_sha256"]) == set(session_support.RUNNER_FILES)
    stored = json.loads((evidence / "verdict.json").read_text(encoding="utf-8"))
    assert stored == document

    # The runner creates each evidence directory before the run; the
    # verdict is still written after a failed suite.
    (evidence / "failed").mkdir()
    failed = session_support.write_verdict(
        evidence / "failed",
        adapter_ref=head,
        medre_version="0.3.4",
        status=1,
        wheel=wheel,
        checkout_pinned=True,
    )
    assert failed["verdict"] == "failed"

    # A checkout that drifted off the pin while the suite ran keeps the
    # verdict honest: the check reads false and the run fails.
    (evidence / "drifted").mkdir()
    drifted = session_support.write_verdict(
        evidence / "drifted",
        adapter_ref=head,
        medre_version="0.3.4",
        status=0,
        wheel=wheel,
        checkout_pinned=False,
    )
    assert drifted["checks"]["pinned_checkout"] is False
    assert drifted["verdict"] == "failed"


def test_documentation_describes_the_prototype_lane():
    guide = (ROOT / "docs" / "session-qualification.md").read_text(encoding="utf-8")
    assert "prototype" in guide
    assert '"not sdk"' in guide
    assert "fake swarm" in guide
    # The lane's boundary statement: offline SDK-free behavior only.
    assert "no Session network" in guide
    # The pin authority is the lock, not a roting ref in prose.
    assert "sources.lock.json" in guide
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Session prototype" in readme
