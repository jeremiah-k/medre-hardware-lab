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
    # The Session prototype qualification lane's pinned checkout. It is
    # mounted into no rig container: the lane qualifies the pinned source's
    # SDK-free offline test suite in an isolated environment (see
    # docs/session-qualification.md).
    "medre-adapter-session": (
        "MEDRE_SESSION_SRC",
        "src/medre/adapters/session/adapter.py",
        "medre.adapters.session.adapter",
        "/src/session",
    ),
    # The SOGS lane's pinned PySOGS reference server. The sogs image bakes
    # it through a build context (mounted nowhere), so it is qualified by
    # the host-only source check like mmrelay (see docs/sogs-qualification.md).
    "session-pysogs": (
        "SESSION_PYSOGS_SRC",
        "sogs/web.py",
        "sogs.web",
        "/opt/sogs",
    ),
    # The adapter-at-head fake lanes: each pinned adapter checkout is
    # mounted into no rig container. The telegram fake (lab/fakes/telegram),
    # the discord fake (lab/fakes/discord) and the simplex fake native
    # library (lab/fakes/simplex) serve the adapters at their held heads;
    # scenario harnesses install the adapter from the checkout (see
    # lab/config/medre-adapter-telegram.yaml,
    # lab/config/medre-adapter-discord.yaml and
    # lab/config/medre-adapter-simplexchat.yaml for the instance
    # contracts).
    "medre-adapter-telegram": (
        "MEDRE_TELEGRAM_SRC",
        "src/medre/adapters/telegram/adapter.py",
        "medre.adapters.telegram.adapter",
        "/src/telegram",
    ),
    "medre-adapter-discord": (
        "MEDRE_DISCORD_SRC",
        "src/medre/adapters/discord/adapter.py",
        "medre.adapters.discord.adapter",
        "/src/discord",
    ),
    "medre-adapter-simplexchat": (
        "MEDRE_SIMPLEXCHAT_SRC",
        "src/medre/adapters/simplexchat/adapter.py",
        "medre.adapters.simplexchat.adapter",
        "/src/simplexchat",
    ),
}

# MMRelay's Matrix override installs from the copied Git repository. The
# other recipes install from exported files or copied package sources.
MATRIX_BAKE_SOURCE = "medre-adapter-matrix"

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
# The Session prototype lane qualifies its adapter from the pinned
# checkout directly; the checkout feeds no rig image, so it is its own
# qualification group outside both rig manifests.
SESSION_SOURCE_GROUP = ("medre-adapter-session",)
# The adapter-at-head fake lanes pin their telegram, discord and
# simplexchat adapters at held heads; the checkouts feed no rig image (the
# at-head scenarios install from the checkout), so they are their own
# qualification group outside both rig manifests.
FAKE_SOURCE_GROUP = (
    "medre-adapter-telegram",
    "medre-adapter-discord",
    "medre-adapter-simplexchat",
)
# The SOGS lane bakes the pinned PySOGS reference server into the
# medre-lab-sogs image through a build context; the checkout is mounted
# nowhere, so the host-only source check qualifies it (like mmrelay).
SOGS_SOURCE_GROUP = ("session-pysogs",)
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
# The paths each source checkout contributes to an image build. The
# recipes copy these paths out of the checkout, so only these paths are
# build inputs: a file anywhere else in the checkout never reaches an
# image. "." means the whole checkout, which the MMRelay recipe copies
# wholesale for its matrix adapter.
BUILD_INPUT_PATHS: dict[str, tuple[str, ...]] = {
    "medre": ("pyproject.toml", "README.md", "src"),
    "medre-adapter-matrix": (".",),
    "medre-adapter-meshtastic": ("pyproject.toml", "README.md", "src"),
    "medre-adapter-lxmf": ("pyproject.toml", "README.md", "src"),
    "mmrelay": (
        "LICENSE",
        "MANIFEST.in",
        "README.md",
        "pyproject.toml",
        "setup.py",
        "src",
    ),
    "medre-openhop": ("pyproject.toml", "README.md", "src"),
    "medre-adapter-meshcore": ("pyproject.toml", "README.md", "src"),
    "medre-adapter-meshtastic-openhop": ("pyproject.toml", "README.md", "src"),
    "openhop-core": ("LICENSE", "README.md", "pyproject.toml", "src"),
    "openhop-repeater": (
        "LICENSE",
        "README.md",
        "pyproject.toml",
        "radio-presets.json",
        "radio-settings.json",
        "repeater",
    ),
    # The session lane builds its qualification wheel from these paths of
    # the pinned checkout; no rig image consumes them.
    "medre-adapter-session": ("pyproject.toml", "README.md", "src"),
    # The adapter-at-head fake lanes build nothing from the pinned
    # checkouts today; the paths record what a future adapter image may
    # consume from them (checked for cleanliness like every other source).
    "medre-adapter-telegram": ("pyproject.toml", "README.md", "src"),
    "medre-adapter-discord": ("pyproject.toml", "README.md", "src"),
    "medre-adapter-simplexchat": ("pyproject.toml", "README.md", "src"),
    # The SOGS lane's image bakes the application tree of the pinned
    # checkout: the sogs package, whose directory also carries the web
    # templates and static files the Flask app serves.
    "session-pysogs": ("sogs",),
}
# Files of this repository that a Docker build consumes. Each one must
# match the committed tree: a build may not consume a moving working-tree
# file.
ROOT_BUILD_INPUTS = (
    "compose.yaml",
    "lab/medre/Dockerfile",
    "lab/medre-openhop/Dockerfile",
    "lab/mmrelay/Dockerfile",
    "lab/session/Dockerfile",
    "lab/openhop/Dockerfile",
    "lab/openhop/bake_pin.py",
    "lab/openhop/sources.sh",
)
# Runtime state that must never reach a build context.
RUNTIME_STATE_PATHS = (
    ".env",
    "evidence",
    "identities",
    "lab/logs",
    "lab/state",
    "profiles",
    "sources",
)
# The openHop recipe pins its base image by digest and its build tools by
# exact version. The digest below is the one a cold build verified: the
# APT sources of that image serve the git version below, so a fresh build
# installs it. Changing either one invalidates that verification, and the
# cold build must be run again.
COLD_BASE_IMAGE = (
    "python:3.15-slim-bookworm@sha256:"
    "703fe652e2a2e47adbeaad9e7513221004a80f013c7c2e01a5ddccf2854c43cc"
)
COLD_VERIFIED_APT_GIT = "git=1:2.39.5-0+deb12u2"
# The repeater starts its TCP modem radio from the radio layer of the
# openHop core, so the recipe must copy the pinned local checkout of that
# core. That modem path speaks over a socket and needs no hardware
# capability; the serial transport the sibling radio paths import is part
# of the runtime dependency set.
COLD_RADIO_SOURCE = "COPY --from=openhop-core-src src/ /app/core/src/"
COLD_RADIO_TRANSPORT = "pyserial>=3.5"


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


def clone_command(name, url, target):
    """Clone Matrix with the Git objects required by the image build."""
    command = ["git", "clone", "--no-checkout"]
    if name != MATRIX_BAKE_SOURCE:
        command.append("--filter=blob:none")
    return [*command, url, str(target)]


def materialize(target):
    """Complete the object store before a checkout can serve an image bake.

    Retain the partial-clone marker until the unfiltered fetch succeeds and
    the checked-out revision has a complete local closure. A failed fetch
    must not leave the next invocation believing the store is complete.
    """
    dotgit = target / ".git"
    if (
        not dotgit.is_dir()
        or dotgit.is_symlink()
        or (dotgit / "objects/info/alternates").exists()
    ):
        raise RuntimeError(
            f"Use an independent Git clone for the Matrix build source: {target}"
        )
    git = ["git", "-C", str(target)]
    partial = subprocess.run(
        [*git, "config", "--get", "remote.origin.partialclonefilter"],
        capture_output=True,
        text=True,
    )
    if partial.returncode not in (0, 1):
        partial.check_returncode()
    filtered = partial.returncode == 0
    if filtered:
        subprocess.run(
            [*git, "fetch", "--refetch", "--no-filter", "origin"], check=True
        )
    # Check physical availability, not merely the checkout's HEAD or the
    # remote configuration. Detached candidate commits may not be reachable
    # from any remote ref, and a previously interrupted repair may already
    # have removed the filter. Do not silently lazy-fetch during this check.
    closure = subprocess.run(
        [*git, "rev-list", "--objects", "--missing=print", "HEAD"],
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        capture_output=True,
        text=True,
        check=True,
    )
    if any(line.startswith("?") for line in closure.stdout.splitlines()):
        raise RuntimeError(f"Incomplete baked source object closure: {target}")
    if filtered:
        subprocess.run(
            [*git, "config", "--unset", "remote.origin.partialclonefilter"],
            check=True,
        )


def fetch_checkouts(root, pins):
    for name, entry in pins.items():
        target = root / "sources" / name
        if not target.exists():
            subprocess.run(clone_command(name, entry["url"], target), check=True)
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


def check_cold_build_inputs(root: Path) -> None:
    """Fail closed unless the openHop recipe still matches its cold build.

    A cold build installs the pinned build tools from the APT sources of
    the pinned base image and starts the TCP modem radio, which needs the
    serial transport. The recorded facts are the ones a cold build
    verified against the digest below; a recipe that moves either of them
    invalidates that verification, so the cold build must be run again.
    """
    recipe = root / "lab/openhop/Dockerfile"
    if not recipe.exists():
        raise RuntimeError(
            f"{recipe} is missing: the openHop image cannot be built, so the "
            f"cold build facts cannot be checked"
        )
    text = recipe.read_text(encoding="utf-8")
    if COLD_BASE_IMAGE not in text:
        raise RuntimeError(
            f"{recipe}: the base image is not the digest whose APT sources "
            f"served {COLD_VERIFIED_APT_GIT}; run the cold build again and "
            f"record the digest that works"
        )
    if COLD_VERIFIED_APT_GIT not in text:
        raise RuntimeError(
            f"{recipe}: the git version is not the one the cold build "
            f"installed ({COLD_VERIFIED_APT_GIT}); run the cold build again "
            f"and record the version that installs"
        )
    if COLD_RADIO_SOURCE not in text:
        raise RuntimeError(
            f"{recipe}: the radio layer the TCP modem radio starts from is "
            f"not copied from the pinned openHop core"
        )
    if COLD_RADIO_TRANSPORT not in text:
        raise RuntimeError(
            f"{recipe}: the serial transport the radio layer imports "
            f"({COLD_RADIO_TRANSPORT}) is not installed"
        )


def check_build_inputs(root: Path, pins: dict) -> None:
    """Fail closed unless every build input is the committed tree at its pin.

    A Docker build consumes the source checkouts as build contexts and
    copies the allowlisted paths out of them, so a file under one of those
    paths that is untracked, ignored or modified would put content into an
    image that the recorded selection does not describe. Such a checkout
    is refused. The repository files the recipes read and copy must match
    the committed tree as well, and the build context must not carry
    runtime state.
    """
    for name, entry in pins.items():
        target = root / "sources" / name
        if not (target / ".git").exists():
            continue
        if _git(target, "rev-parse", "HEAD") != entry["ref"]:
            raise RuntimeError(
                f"{name}: checkout {target} is not at the selected pin "
                f"{entry['ref']}; move it with: "
                f"{_move_command(target, entry)}"
            )
        paths = list(BUILD_INPUT_PATHS[name])
        extra = set()
        for command in (
            # Modified and untracked files under the build input paths.
            ("status", "--porcelain", "--"),
            # Ignored files under them: package discovery and the source
            # bind mounts read those, so they are build inputs too.
            ("ls-files", "--others", "--ignored", "--exclude-standard", "--"),
        ):
            extra.update(
                line
                for line in _git(target, *command, *paths).splitlines()
                if line.strip()
            )
        if extra:
            listed = "\n  ".join(sorted(extra))
            raise RuntimeError(
                f"{name}: checkout {target} carries files that are not the "
                f"committed tree at {entry['ref']}:\n  {listed}\n"
                f"  remove them, or move the checkout with: "
                f"{_move_command(target, entry)}"
            )
    if (root / ".git").exists():
        check_root_build_inputs(root)
        check_context_exclusions(root)


def check_root_build_inputs(root: Path) -> None:
    """Fail closed unless the repository build inputs are the committed tree.

    The recipes read the Dockerfiles and copy the bake-pin stamp out of
    the repository itself. A modified copy of one of them changes what an
    image contains, so they must match the committed tree.
    """
    if not (root / ".git").exists():
        return
    for path in ROOT_BUILD_INPUTS:
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--", path],
            capture_output=True,
            text=True,
        )
        if status.returncode != 0:
            raise RuntimeError(
                f"{path}: the committed state could not be read; the build "
                f"inputs cannot be closed"
            )
        if status.stdout.strip():
            raise RuntimeError(
                f"{path}: the build input differs from the committed tree; "
                f"commit or discard the change before building"
            )


def check_context_exclusions(root: Path) -> None:
    """Fail closed unless the build context excludes every runtime path.

    The repository root is the build context of the images. Runtime state
    (the generated environment, the lab state, the logs, the evidence, the
    operator profiles and the source checkouts) is ignored by git but must
    be ignored by the build context as well, or it travels with the build.
    """
    ignore = root / ".dockerignore"
    if not ignore.exists():
        raise RuntimeError(
            f"{ignore} is missing: the build context would carry the whole "
            f"working tree"
        )
    patterns = [
        line.strip()
        for line in ignore.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    leaking = [path for path in RUNTIME_STATE_PATHS if not _excluded(patterns, path)]
    if leaking:
        listed = "\n  ".join(leaking)
        raise RuntimeError(
            f"the build context would carry runtime state:\n  {listed}\n"
            f"  exclude them in {ignore}"
        )


def _excluded(patterns: list[str], path: str) -> bool:
    """Whether a .dockerignore pattern set keeps one path out of a context."""
    import fnmatch

    clean = path.rstrip("/")
    for pattern in patterns:
        trimmed = pattern.rstrip("/")
        if not trimmed:
            continue
        if clean == trimmed or clean.startswith(trimmed + "/"):
            return True
        if "/" not in trimmed and fnmatch.fnmatch(clean.split("/")[-1], trimmed):
            return True
        if fnmatch.fnmatch(clean, trimmed):
            return True
    return False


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
    check_build_inputs(root, pins)
    matrix_checkout = root / "sources" / MATRIX_BAKE_SOURCE
    if (matrix_checkout / ".git").exists():
        materialize(matrix_checkout)
    if (root / ".git").exists():
        check_cold_build_inputs(root)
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
