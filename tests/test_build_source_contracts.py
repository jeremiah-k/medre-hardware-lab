"""The build inputs of the lab are closed over immutable content.

The source checkouts are Docker build contexts and the recipes copy files
out of the repository itself, so a checkout that carries an untracked,
ignored or modified file would put content into an image that the
recorded selection does not describe. A checkout that sits on another
revision is moved onto the regenerated selection, and every refusal
names the exact command that fixes it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from medre_lab import docker as rig

GIT_IDENTITY = ("-c", "user.name=Lab Test", "-c", "user.email=lab@example.invalid")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *GIT_IDENTITY, *args],
        text=True,
        stderr=subprocess.STDOUT,
    ).strip()


def make_repo(path: Path, content: str) -> str:
    """A repository with one committed file; returns its HEAD."""
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / "module.py").write_text(content, encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "module")
    return git(path, "rev-parse", "HEAD")


def make_checkout(origin: Path, target: Path, ref: str) -> None:
    """A checkout of the origin at the named revision."""
    target.mkdir(parents=True)
    git(target, "init", "-q", "-b", "main")
    git(target, "fetch", "--no-tags", str(origin), ref)
    git(target, "checkout", "--detach", ref)


def test_reconcile_moves_a_checkout_onto_the_regenerated_pin(tmp_path: Path):
    """An existing checkout follows the regenerated selection."""
    origin = tmp_path / "origin"
    first = make_repo(origin, "one")
    (origin / "module.py").write_text("two", encoding="utf-8")
    git(origin, "commit", "-q", "-am", "two")
    second = git(origin, "rev-parse", "HEAD")

    checkout = tmp_path / "sources" / "medre"
    make_checkout(origin, checkout, first)
    assert git(checkout, "rev-parse", "HEAD") == first

    pins = {"medre": {"url": str(origin), "ref": second}}
    moved = rig.reconcile_checkouts(tmp_path, pins)

    assert moved == ["medre"]
    assert git(checkout, "rev-parse", "HEAD") == second


def test_reconcile_refuses_a_dirty_checkout_and_names_the_command(tmp_path: Path):
    """A checkout with local edits is left alone and says what to run."""
    origin = tmp_path / "origin"
    first = make_repo(origin, "one")
    (origin / "module.py").write_text("two", encoding="utf-8")
    git(origin, "commit", "-q", "-am", "two")
    second = git(origin, "rev-parse", "HEAD")

    checkout = tmp_path / "sources" / "medre"
    make_checkout(origin, checkout, first)
    (checkout / "module.py").write_text("edited", encoding="utf-8")

    pins = {"medre": {"url": str(origin), "ref": second}}
    with pytest.raises(RuntimeError) as excinfo:
        rig.reconcile_checkouts(tmp_path, pins)

    message = str(excinfo.value)
    assert "uncommitted changes" in message
    assert f"git -C {checkout} fetch --no-tags {origin} {second}" in message
    assert git(checkout, "rev-parse", "HEAD") == first


def test_reconcile_names_the_exact_command_when_the_pin_is_unreachable(
    tmp_path: Path,
):
    """A pin that cannot be fetched is reported with the command that moves it."""
    origin = tmp_path / "origin"
    first = make_repo(origin, "one")
    checkout = tmp_path / "sources" / "medre"
    make_checkout(origin, checkout, first)
    missing = "b" * 40

    pins = {"medre": {"url": str(origin), "ref": missing}}
    with pytest.raises(RuntimeError) as excinfo:
        rig.reconcile_checkouts(tmp_path, pins)

    message = str(excinfo.value)
    assert f"git -C {checkout} fetch --no-tags {origin} {missing}" in message
    assert f"checkout --detach {missing}" in message


def test_build_inputs_refuse_a_checkout_that_carries_extra_files(tmp_path: Path):
    """An untracked or ignored file under a build input path is refused."""
    origin = tmp_path / "origin"
    head = make_repo(origin, "one")
    (origin / "src").mkdir()
    (origin / "src" / "package").mkdir()
    (origin / "src" / "package" / "module.py").write_text("one\n", encoding="utf-8")
    (origin / ".gitignore").write_text("src/package/hidden/\n", encoding="utf-8")
    git(origin, "add", "-A")
    git(origin, "commit", "-q", "-m", "package")
    head = git(origin, "rev-parse", "HEAD")
    checkout = tmp_path / "sources" / "medre"
    make_checkout(origin, checkout, head)
    pins = {"medre": {"url": str(origin), "ref": head}}

    rig.check_build_inputs(tmp_path, pins)

    (checkout / "src" / "package" / "extra.py").write_text("extra\n", encoding="utf-8")
    with pytest.raises(RuntimeError) as excinfo:
        rig.check_build_inputs(tmp_path, pins)
    assert "extra.py" in str(excinfo.value)

    (checkout / "src" / "package" / "extra.py").unlink()
    (checkout / "src" / "package" / "hidden").mkdir()
    (checkout / "src" / "package" / "hidden" / "leak.py").write_text(
        "leak\n", encoding="utf-8"
    )
    with pytest.raises(RuntimeError) as excinfo:
        rig.check_build_inputs(tmp_path, pins)
    assert "leak.py" in str(excinfo.value)


def test_build_inputs_refuse_a_checkout_off_its_pin(tmp_path: Path):
    """A checkout that is not at the pin is not a build input."""
    origin = tmp_path / "origin"
    first = make_repo(origin, "one")
    (origin / "module.py").write_text("two", encoding="utf-8")
    git(origin, "commit", "-q", "-am", "two")
    second = git(origin, "rev-parse", "HEAD")

    checkout = tmp_path / "sources" / "medre"
    make_checkout(origin, checkout, first)
    pins = {"medre": {"url": str(origin), "ref": second}}

    with pytest.raises(RuntimeError) as excinfo:
        rig.check_build_inputs(tmp_path, pins)

    message = str(excinfo.value)
    assert second in message
    assert f"git -C {checkout} fetch --no-tags {origin} {second}" in message


def test_build_context_excludes_every_runtime_path(tmp_path: Path):
    """The build context must not carry the runtime state of the lab."""
    ignore = tmp_path / ".dockerignore"
    ignore.write_text(".env\nlab/state\nlab/logs\n", encoding="utf-8")
    with pytest.raises(RuntimeError) as excinfo:
        rig.check_context_exclusions(tmp_path)
    assert "sources" in str(excinfo.value)

    ignore.write_text(
        ".env\nevidence\nidentities\nlab/logs\nlab/state\nprofiles\nsources\n",
        encoding="utf-8",
    )
    rig.check_context_exclusions(tmp_path)
