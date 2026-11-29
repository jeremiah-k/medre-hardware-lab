"""One mutation authority for the lab's Docker project.

WHY THIS EXISTS
---------------
Every path that can change the rig's Docker state belongs to ONE project
(a Compose project, ``medre-lab`` by default). The preset transaction lock
was checkout-scoped, so an ordinary ``lab/up.sh``, ``lab/down.sh``,
``lab/reset.sh``, a preset load, a qualification teardown and a shell
bring-up in ANOTHER checkout could all mutate the same Docker project at
the same time: two runs fighting over one set of containers, volumes and
networks.

This module is that shared authority. It is deliberately independent of
the checkout: the lock file is named after the Compose project and the
invoking uid, so every checkout that drives the same project serializes
against every other one. The shell entry points take the SAME lock
(``lab/rig_lock.sh``); both sides derive the identical path, so the two
worlds exclude each other.

The lock is advisory and exclusive. It is held for the whole mutation
window - the bring-up, the teardown, the qualification run - and it is
released by the kernel if the holder dies, so a crashed run never leaves
the rig locked forever.

Nesting: a holder that starts a child process passes the authority on
through the ``MEDRE_LAB_RIG_LOCK_HELD`` environment variable, so the child
does not wait for a lock its parent already holds. A process that
acquires the lock twice (in-process) counts the acquisitions instead of
deadlocking on itself.
"""

from __future__ import annotations

import fcntl
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

# The Compose project this lock governs.
PROJECT_ENV = "COMPOSE_PROJECT_NAME"
DEFAULT_PROJECT = "medre-lab"
# The environment variable that tells a child process the authority is
# already held by an ancestor.
HELD_ENV = "MEDRE_LAB_RIG_LOCK_HELD"
# The environment variable that bounds how long a waiter blocks.
WAIT_ENV = "MEDRE_LAB_RIG_LOCK_WAIT"
DEFAULT_WAIT_SECONDS = 900.0
LOCK_PREFIX = "medre-lab-rig-"


def project_name() -> str:
    """The Compose project this checkout drives."""
    return os.environ.get(PROJECT_ENV) or DEFAULT_PROJECT


def safe_project(name: str) -> str:
    """A file-name-safe rendering of a project name."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def lock_path(project: str | None = None) -> Path:
    """The lock file for one Compose project and one invoking uid.

    The shell side derives the same path (``lab/rig_lock.sh``): the
    temporary directory, the project name and the uid are the only inputs.
    """
    name = safe_project(project or project_name())
    return (
        Path(tempfile.gettempdir())
        / f"{LOCK_PREFIX}{name}-{os.getuid()}.lock"
    )


def wait_seconds() -> float:
    """How long a waiter blocks before it refuses."""
    raw = os.environ.get(WAIT_ENV)
    if raw is None:
        return DEFAULT_WAIT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_WAIT_SECONDS
    return value if value >= 0 else DEFAULT_WAIT_SECONDS


class RigLocked(RuntimeError):
    """The rig is held by another run."""


# The process-wide state of the lock: the depth counts nested
# acquisitions, the handle is the open file description that carries the
# flock. flock belongs to the description, so a second open of the same
# path in the same process would deadlock against itself.
_depth = 0
_handle: int | None = None


@contextmanager
def hold(project: str | None = None):
    """Hold the project-wide rig authority for the duration of the block.

    Nested acquisitions in one process count instead of blocking. The
    authority is passed on to child processes through ``HELD_ENV``, so a
    bring-up started by a holder does not wait for itself.
    """
    global _depth, _handle
    _previous = None
    if _depth == 0:
        path = lock_path(project)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + wait_seconds()
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    os.close(handle)
                    raise RigLocked(
                        f"another lab run holds the rig authority for project "
                        f"{project_name()} ({path}); stop it or raise "
                        f"{WAIT_ENV} to wait longer"
                    ) from exc
                time.sleep(0.25)
        os.ftruncate(handle, 0)
        os.write(handle, f"{os.getpid()}\n".encode("utf-8"))
        os.fsync(handle)
        _handle = handle
        _previous = os.environ.get(HELD_ENV)
        os.environ[HELD_ENV] = "1"
    _depth += 1
    try:
        yield lock_path(project)
    finally:
        _depth -= 1
        if _depth == 0:
            handle = _handle
            _handle = None
            if _previous is None:
                os.environ.pop(HELD_ENV, None)
            else:
                os.environ[HELD_ENV] = _previous
            if handle is not None:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                finally:
                    os.close(handle)
