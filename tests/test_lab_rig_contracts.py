"""Contracts for the project-wide rig mutation authority.

The lab has ONE Docker project. Every path that can change it - the
bring-up, the teardown, the reset, the bridge bring-up, the scenario
runner, a preset load, the qualification driver - must serialize against
every other one, in every checkout that drives the same project.

These tests are offline: they exercise the lock itself, the agreement
between the shell and the Python derivations of the lock file, and the
wiring of each entry point. No Docker daemon is involved.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from medre_lab import docker as rig
from medre_lab import presets, rig_lock

ROOT = Path(__file__).resolve().parents[1]


def scenario_family(name: str) -> str | None:
    """The topology family a scenario belongs to (presets.py authority)."""
    return next(
        (
            belongs_to
            for marker, belongs_to in presets.SCENARIO_FAMILY.items()
            if name.startswith(marker)
        ),
        None,
    )

# Every shell entry point that can change the rig's Docker state.
RIG_ENTRY_POINTS = (
    "lab/up.sh",
    "lab/down.sh",
    "lab/reset.sh",
    "lab/openhop-bridge/bridge_up.sh",
    "lab/run-scenarios.sh",
)

LOCK_FUNCTION = re.compile(r"^rig_lock_path\(\) \{\n.*?^\}\n", re.DOTALL | re.MULTILINE)


def lock_block(script: str) -> str:
    """The lock block a shell entry point carries."""
    match = LOCK_FUNCTION.search(script)
    assert match is not None, "the entry point has no rig_lock_path function"
    return match.group(0)


def shell_lock_path(script: str, project: str) -> str:
    """The lock file path the shell derives for one Compose project."""
    env = {**os.environ, "COMPOSE_PROJECT_NAME": project}
    result = subprocess.run(
        ["bash", "-c", f"{lock_block(script)}\nrig_lock_path"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return result.stdout.strip()


def test_every_rig_entry_point_takes_the_authority():
    """Each entry point derives the lock path and takes the lock."""
    blocks = set()
    for entry in RIG_ENTRY_POINTS:
        script = (ROOT / entry).read_text(encoding="utf-8")
        assert "rig_lock_acquire" in script, f"{entry} never takes the authority"
        blocks.add(lock_block(script))
    assert len(blocks) == 1, "the entry points derive the lock file differently"


def test_the_shell_and_the_python_derive_the_same_lock_file():
    """The shell and the CLI must exclude each other, not just themselves."""
    for entry in RIG_ENTRY_POINTS:
        script = (ROOT / entry).read_text(encoding="utf-8")
        for project in ("medre-lab", "other-project"):
            assert shell_lock_path(script, project) == str(
                rig_lock.lock_path(project)
            ), f"{entry} derives a different lock file for {project}"


def test_the_lock_file_is_private_to_the_invoking_identity():
    """The lock file names the invoking uid: two identities never share it."""
    path = rig_lock.lock_path("medre-lab")
    assert path.name.endswith(f"-{os.getuid()}.lock")
    assert path.name.startswith("medre-lab-rig-")


def test_the_authority_excludes_a_second_holder(monkeypatch):
    """A second process cannot take the authority while the first holds it."""
    monkeypatch.setenv(rig_lock.WAIT_ENV, "0")
    script = (
        "import os,sys,time\n"
        "sys.path.insert(0, %r)\n"
        "from medre_lab import rig_lock\n"
        "with rig_lock.hold():\n"
        "    print('held', flush=True)\n"
        "    time.sleep(20)\n" % str(ROOT)
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "MEDRE_LAB_RIG_LOCK_WAIT": "0"},
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(rig_lock.RigLocked):
            with rig_lock.hold():
                pass
    finally:
        holder.kill()
        holder.wait(timeout=10)


def test_the_authority_is_taken_again_after_it_is_released():
    """A released authority is available to the next holder."""
    with rig_lock.hold():
        pass
    with rig_lock.hold():
        pass


def test_a_nested_acquisition_does_not_wait_for_itself():
    """One process may hold the authority more than once."""
    with rig_lock.hold():
        with rig_lock.hold():
            pass


def test_the_authority_is_passed_to_the_children():
    """A child of a holder must not wait for the lock its parent holds."""
    with rig_lock.hold():
        assert os.environ[rig_lock.HELD_ENV] == "1"
        result = subprocess.run(
            [sys.executable, "-c", "import os;print(os.environ.get('X'))"],
            capture_output=True,
            text=True,
            env={**os.environ, "X": os.environ[rig_lock.HELD_ENV]},
            check=True,
        )
        assert result.stdout.strip() == "1"
    assert rig_lock.HELD_ENV not in os.environ


def test_a_preset_load_takes_the_project_wide_authority():
    """A preset load brings the rig up, so it serializes with every mutator."""
    calls: list[str] = []
    original = presets.rig_lock.hold

    def recording_hold(*args, **kwargs):
        calls.append("held")
        return original(*args, **kwargs)

    presets.rig_lock.hold = recording_hold
    try:
        with pytest.raises(Exception):
            # The fixture root has no preset library, so the load fails
            # AFTER the authority was taken.
            presets.load_preset(ROOT, "no-such-preset")
    finally:
        presets.rig_lock.hold = original
    assert calls == ["held"]


def test_the_ownership_check_inspects_every_project_container():
    """A running openHop rig has no Synapse container, and still counts."""

    def fake_run(command, **kwargs):
        class Result:
            returncode = 0
            stdout = "medre-lab-openhop-repeater\n"

        if command[:2] == ["docker", "ps"]:
            return Result()
        if command[:2] == ["docker", "inspect"]:
            other = Result()
            other.stdout = "/somewhere/else\n"
            return other
        raise AssertionError(f"unexpected command: {command}")

    original = rig.subprocess.run
    rig.subprocess.run = fake_run
    try:
        with pytest.raises(RuntimeError, match="another checkout owns"):
            rig.assert_no_other_rig(ROOT)
    finally:
        rig.subprocess.run = original


def load_qualify_driver():
    """The qualification driver, loaded from its file."""
    import importlib.util

    path = ROOT / "lab" / "tools" / "openhop_qualify.py"
    spec = importlib.util.spec_from_file_location("lab_openhop_qualify", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_qualification_driver_holds_the_authority_for_the_whole_run(
    monkeypatch, tmp_path
):
    """The bring-ups, the matrices and the teardown share one authority."""
    driver = load_qualify_driver()
    seen: list[tuple[str, str | None]] = []

    monkeypatch.setattr(driver, "assert_rig_down", lambda: None)
    monkeypatch.setattr(
        driver,
        "run_stage",
        lambda evidence, name, command: seen.append(
            (name, os.environ.get(driver.RIG_LOCK_HELD_ENV))
        )
        or 0,
    )
    monkeypatch.setattr(
        driver, "acquire_qualification_lock", lambda path=None: open(os.devnull, "a+")
    )
    assert driver.qualify(tmp_path / "run", skip_build=True) == 0
    assert seen, "the driver ran no stage"
    assert all(
        held == "1" for _, held in seen
    ), "a stage ran without the project-wide authority"
    assert str(driver.rig_lock_path()) == str(rig_lock.lock_path())


def test_the_base_preset_records_the_scenarios_its_rig_can_run():
    """The plain rig records its own scenarios, not the whole suite."""
    base = presets.read_preset(ROOT, "base")
    names = presets.scenario_names(ROOT)
    assert base["suite"] == [
        f"scenario:{name}"
        for name in names
        if scenario_family(name) in (None, "base")
    ]
    assert "scenarios" not in base["suite"]
