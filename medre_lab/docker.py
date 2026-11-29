"""Prepare exact source selection for the existing Docker scenario suite."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import secrets
import shlex
import subprocess
from pathlib import Path

SOURCES = {
    "medre": (
        "MEDRE_CORE_SRC",
        "src/medre/core/rendering/text_helpers.py",
        "medre.core.rendering.text_helpers",
        "/src/core",
    ),
    "medre-adapter-matrix": (
        "MEDRE_MATRIX_SRC",
        "src/medre/adapters/matrix/renderer.py",
        "medre.adapters.matrix.renderer",
        "/src/matrix",
    ),
    "medre-adapter-meshtastic": (
        "MEDRE_MESHTASTIC_SRC",
        "src/medre/adapters/meshtastic/renderer.py",
        "medre.adapters.meshtastic.renderer",
        "/src/meshtastic",
    ),
    "medre-adapter-lxmf": (
        "MEDRE_LXMF_SRC",
        "src/medre/adapters/lxmf/renderer.py",
        "medre.adapters.lxmf.renderer",
        "/src/lxmf",
    ),
    "mmrelay": ("MMRELAY_SRC", "src/mmrelay/main.py", "mmrelay.main", "/src"),
    # openHop profile sources. The medre 0.1.0 pin above is incompatible with
    # the meshcore adapter (it requires medre>=0.2.0), so the openHop profile
    # carries its OWN medre/adapter pins in separate checkouts. The default
    # lab rig keeps using the five original pins unchanged.
    "medre-openhop": (
        "MEDRE_OPENHOP_SRC",
        "src/medre/core/rendering/text_helpers.py",
        "medre.core.rendering.text_helpers",
        "/src/core",
    ),
    "medre-adapter-meshcore": (
        "MEDRE_MESHCORE_SRC",
        "src/medre/adapters/meshcore/renderer.py",
        "medre.adapters.meshcore.renderer",
        "/src/meshcore",
    ),
    "medre-adapter-meshtastic-openhop": (
        "MEDRE_MESHTASTIC_OPENHOP_SRC",
        "src/medre/adapters/meshtastic/renderer.py",
        "medre.adapters.meshtastic.renderer",
        "/src/meshtastic",
    ),
    "openhop-core": (
        "OPENHOP_CORE_SRC",
        "src/openhop_core/__init__.py",
        "openhop_core",
        "/src/openhop-core",
    ),
    "openhop-repeater": (
        "OPENHOP_REPEATER_SRC",
        "repeater/config.py",
        "repeater.config",
        "/src/openhop-repeater",
    ),
}

# Source groups are the sources each rig qualifies. The default rig keeps
# the original five sources untouched; the openHop profile adds its own five
# (a second medre/adapter stack plus the two openHop checkouts).
DEFAULT_SOURCE_GROUP = (
    "medre",
    "medre-adapter-matrix",
    "medre-adapter-meshtastic",
    "medre-adapter-lxmf",
    "mmrelay",
)
OPENHOP_SOURCE_GROUP = (
    "medre-openhop",
    "medre-adapter-meshcore",
    "medre-adapter-meshtastic-openhop",
    "openhop-core",
    "openhop-repeater",
)
# The default rig's manifest (checked with live container inspection by
# lab/run-scenarios.sh) and the openHop rig's manifest (checked separately
# while the openHop profile is up) are separate files: see prepare().
# Each names the sources MOUNTED read-only into that container: mmrelay is
# baked into the relay images and mounted nowhere, so it is qualified by
# the host-only source check, not by a container mount.
DEFAULT_MANIFEST = {
    "medre-lab-medre-normal": DEFAULT_SOURCE_GROUP[:4],
}
OPENHOP_MANIFEST = {
    "medre-lab-medre-openhop": OPENHOP_SOURCE_GROUP[:3],
    "medre-lab-openhop-repeater": OPENHOP_SOURCE_GROUP[3:],
}

# Public HTTPS GitHub URLs without credentials; shared with the preset
# schema (medre_lab.presets) so both validate pins identically.
SOURCE_URL_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+(?:\.git)?")


# The seeding script owns the local-candidate materialisation for the
# revisions under qualification. Its candidate keys are the openHop
# profile's sources that live on named local branches; the remaining
# pins are published and are fetched straight from their lock URL.
SEED_SCRIPT = "lab/openhop-bridge/seed_candidate_sources.sh"
SEED_CANDIDATE_KEYS = (
    "medre-adapter-meshcore",
    "openhop-core",
    "openhop-repeater",
    "medre-openhop",
)
def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def parse_lock(raw):
    data = json.loads(raw, object_pairs_hook=unique_json_object)
    if not isinstance(data, dict) or set(data) != set(SOURCES):
        raise ValueError("source lock must name the Docker dependencies for both rigs")
    for name, entry in data.items():
        if (
            not isinstance(entry, dict)
            or set(entry) != {"url", "ref"}
            or not isinstance(entry["ref"], str)
            or not re.fullmatch(r"[0-9a-f]{40}", entry["ref"])
        ):
            raise ValueError(f"{name}: exact full commit SHA required")
        if not isinstance(entry["url"], str) or not SOURCE_URL_RE.fullmatch(
            entry["url"]
        ):
            raise ValueError(
                "source URLs must be public HTTPS GitHub URLs without credentials"
            )
    return data


def lock(root):
    return parse_lock((root / "sources.lock.json").read_bytes())


def fetch_checkouts(root, pins):
    for name, entry in pins.items():
        target = root / "sources" / name
        if not target.exists():
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--no-checkout",
                    "--filter=blob:none",
                    entry["url"],
                    str(target),
                ],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(target), "checkout", "--detach", entry["ref"]],
                check=True,
            )
        # Existing checkouts are deliberately never reset/rebased/cleaned.


def fetch(root):
    fetch_checkouts(root, lock(root))
    prepare(root)


def _git(source: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(source), *args],
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


def _move_command(target: Path, entry: dict) -> str:
    """The exact command that puts one checkout onto its selected pin."""
    return (
        f"git -C {target} fetch --no-tags {entry['url']} {entry['ref']} && "
        f"git -C {target} checkout --detach {entry['ref']}"
    )


def reconcile_checkouts(root: Path, pins: dict) -> list[str]:
    """Move existing checkouts onto the regenerated pin selection.

    A checkout whose HEAD is not the selected pin is moved onto it. A
    source that is seeded from a local candidate is moved through the seed
    path, the same mechanism the seed script uses on its own; the other
    sources are moved by fetching the exact revision from their lock URL
    and checking it out detached.

    A checkout with local edits is never moved. Every refusal names the
    exact command that fixes it.

    Returns the names that moved.
    """
    moved: list[str] = []
    for name, entry in pins.items():
        target = root / "sources" / name
        if not (target / ".git").exists():
            continue
        if _git(target, "rev-parse", "HEAD") == entry["ref"]:
            continue
        if _git(target, "status", "--porcelain"):
            raise RuntimeError(
                f"{name}: checkout {target} has uncommitted changes and was "
                f"left where it is; commit or discard them, then move it "
                f"with: {_move_command(target, entry)}"
            )
        if not _move_to_pin(root, name, entry, target):
            raise RuntimeError(
                f"{name}: checkout {target} could not be moved onto "
                f"{entry['ref']}; move it with: {_move_command(target, entry)}"
            )
        if _git(target, "rev-parse", "HEAD") != entry["ref"]:
            raise RuntimeError(
                f"{name}: checkout {target} is not at {entry['ref']}; move it "
                f"with: {_move_command(target, entry)}"
            )
        moved.append(name)
    return moved


def _move_to_pin(root: Path, name: str, entry: dict, target: Path) -> bool:
    """Put one checkout onto its pinned revision. False when it cannot."""
    seed = root / SEED_SCRIPT
    if name in SEED_CANDIDATE_KEYS and seed.exists():
        # The seed path takes the exact revision from the local candidate
        # repository or bundle, without creating a remote-tracking ref.
        seeded = subprocess.run(
            ["bash", str(seed), "--reconcile", name],
            cwd=root,
            capture_output=True,
            text=True,
        )
        if seeded.returncode == 0:
            return True
    fetch = subprocess.run(
        [
            "git",
            "-C",
            str(target),
            "fetch",
            "--no-tags",
            entry["url"],
            entry["ref"],
        ],
        capture_output=True,
        text=True,
    )
    if fetch.returncode != 0:
        return False
    checkout = subprocess.run(
        [
            "git",
            "-C",
            str(target),
            "checkout",
            "--no-overwrite-ignore",
            "--detach",
            entry["ref"],
        ],
        capture_output=True,
        text=True,
    )
    return checkout.returncode == 0


def entries(root, pins):
    return [
        {
            "source": str(root / "sources" / name),
            "ref": pins[name]["ref"],
            "file": info[1],
            "module": info[2],
            "target": info[3],
        }
        for name, info in SOURCES.items()
    ]


def prepare(root):
    root = root.resolve()
    raw = (root / "sources.lock.json").read_bytes()
    pins = parse_lock(raw)
    # An existing checkout that sits on another revision is moved onto the
    # regenerated selection, so the prepared selection always describes the
    # bytes the build will consume.
    reconcile_checkouts(root, pins)
    selected = entries(root, pins)
    spec = importlib.util.spec_from_file_location(
        "source_guard", root / "lab/check_source_mounts.py"
    )
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    for name, entry in zip(SOURCES, selected, strict=True):
        # The openHop launchers validate their manifest before using these pins.
        if name in DEFAULT_SOURCE_GROUP:
            guard.check_source(entry)
    state = root / "lab/state"
    state.mkdir(parents=True, exist_ok=True)
    by_name = {entry["source"]: entry for entry in selected}

    def selection(names):
        return [by_name[str(root / "sources" / name)] for name in names]

    # TWO manifests, one per rig. The default manifest names ONLY the
    # default rig's container: lab/run-scenarios.sh checks it with live
    # container inspection (no --host-only), so adding the openHop
    # containers here would demand they be running during the default
    # scenario suite. The openHop manifest is checked separately, and only
    # while the openHop profile is up.
    manifest = state / "sources.json"
    manifest.write_text(
        json.dumps(
            {
                container: selection(names)
                for container, names in DEFAULT_MANIFEST.items()
            },
            indent=2,
        )
        + "\n"
    )
    openhop_manifest = state / "sources-openhop.json"
    openhop_manifest.write_text(
        json.dumps(
            {
                container: selection(names)
                for container, names in OPENHOP_MANIFEST.items()
            },
            indent=2,
        )
        + "\n"
    )
    env = {
        "LAB_ROOT": str(root),
        "LAB_SOURCE_LOCK_SHA256": hashlib.sha256(raw).hexdigest(),
        "LAB_UID": str(os.getuid()),
        "LAB_GID": str(os.getgid()),
        "LAB_SOURCE_MANIFEST": str(manifest),
        "LAB_SOURCE_MANIFEST_OPENHOP": str(openhop_manifest),
    }
    for name, info in SOURCES.items():
        env[info[0]] = str(root / "sources" / name)
    env["MMRELAY_BAKE_CORE_SRC"] = env["MEDRE_CORE_SRC"]
    env["MEDRE_CORE_REF"] = pins["medre"]["ref"]
    env["MMRELAY_BAKE_CORE_REF"] = env["MEDRE_CORE_REF"]
    env["MEDRE_MATRIX_REF"] = pins["medre-adapter-matrix"]["ref"]
    # The openHop profile carries its own pins; the build args record the
    # exact commits the images were baked from.
    env["OPENHOP_CORE_REF"] = pins["openhop-core"]["ref"]
    env["OPENHOP_REPEATER_REF"] = pins["openhop-repeater"]["ref"]
    env["MEDRE_OPENHOP_REF"] = pins["medre-openhop"]["ref"]
    env["MEDRE_MESHCORE_REF"] = pins["medre-adapter-meshcore"]["ref"]
    env["MEDRE_MESHTASTIC_OPENHOP_REF"] = pins["medre-adapter-meshtastic-openhop"][
        "ref"
    ]
    # This generated file is authoritative; user hardware config is separate.
    target = root / ".env"
    target.write_text(
        "# Generated by medre-lab docker prepare from sources.lock.json\n"
        + "".join(f"{key}={shlex.quote(value)}\n" for key, value in env.items())
    )
    target.chmod(0o600)
    mesh = root / "lab/config/meshnet.env"
    if not mesh.exists():
        lines = ["# Private synthetic-radio keys generated for this installation."]
        for side in "ABC":
            lines += [
                f'MESH_{side}_PRIMARY_NAME="LabPrim{side}"',
                f'MESH_{side}_PRIMARY_PSK="0x{secrets.token_hex(32)}"',
                f"MESH_{side}_SECONDARY_INDEX=2",
                f'MESH_{side}_SECONDARY_NAME="LabSec{side}"',
                f'MESH_{side}_SECONDARY_PSK="0x{secrets.token_hex(32)}"',
            ]
        mesh.write_text("\n".join(lines) + "\n")
        mesh.chmod(0o600)
    return env


def project_containers(project: str) -> list[str]:
    """Every container that belongs to one Compose project.

    The list is empty when Docker cannot answer: a missing daemon is not
    evidence of another rig, it is simply no information.
    """
    result = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return []
    return [name for name in result.stdout.split() if name]


def assert_no_other_rig(root, project: str | None = None):
    """Refuse to touch a project another checkout brought up.

    EVERY container of the project is inspected, not one of them: the
    openHop rigs are standalone (no Synapse container at all), so a check
    that only looks at the default rig's Synapse container would let a
    second checkout take over a running openHop rig.
    """
    project = project or os.environ.get("COMPOSE_PROJECT_NAME") or "medre-lab"
    names = project_containers(project)
    if not names:
        return
    result = subprocess.run(
        [
            "docker",
            "inspect",
            "--format",
            '{{index .Config.Labels "com.docker.compose.project.working_dir"}}',
            *names,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return
    for name, working in zip(names, result.stdout.splitlines(), strict=False):
        if not working:
            continue
        if Path(working).resolve() != Path(root).resolve():
            raise RuntimeError(
                f"another checkout owns this Docker topology (container {name} "
                f"was created from {working}); stop it before switching"
            )
