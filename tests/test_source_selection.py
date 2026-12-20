import json
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from medre_lab import docker as rig
from medre_lab import presets
from medre_lab.docker import (
    DEFAULT_MANIFEST,
    DEFAULT_SOURCE_GROUP,
    FAKE_SOURCE_GROUP,
    OPENHOP_MANIFEST,
    OPENHOP_SOURCE_GROUP,
    SESSION_SOURCE_GROUP,
    SOGS_SOURCE_GROUP,
    SOURCES,
    lock,
)

ROOT = Path(__file__).resolve().parents[1]


def _scenario_family(name: str) -> str | None:
    """The topology family a scenario belongs to (presets.py authority)."""
    return next(
        (
            belongs_to
            for marker, belongs_to in presets.SCENARIO_FAMILY.items()
            if name.startswith(marker)
        ),
        None,
    )


def test_committed_sources_are_complete_and_exact():
    """The lock names every Docker dependency plus the qualification-lane
    sources, and no more.

    The five original pins (the default rig) are unchanged; the openHop
    profile adds five MORE keys, the Session prototype lane pins its own
    checkout, the SOGS lane pins the PySOGS reference server, and the
    adapter-at-head fake lanes pin their telegram, discord and simplexchat
    adapters at their held heads, so the lock has fifteen entries.
    """
    assert len(lock(ROOT)) == 15
    assert len(SOURCES) == 15


FAMILY_REPOS = frozenset(
    f"https://github.com/jeremiah-k/{repo}.git"
    for repo in (
        "medre",
        "medre-adapter-matrix",
        "medre-adapter-meshtastic",
        "medre-adapter-lxmf",
        "medre-adapter-meshcore",
    )
)


def _renovate_config() -> dict:
    return json.loads((ROOT / "renovate.json").read_text())


def _source_pin_manager() -> dict:
    return next(
        manager
        for manager in _renovate_config()["customManagers"]
        if any("presets" in p for p in manager["managerFilePatterns"])
    )


def _js_named_groups(pattern: str) -> str:
    """Renovate patterns use JS group syntax; python's re wants ?P<...>."""
    return re.sub(r"\(\?<([A-Za-z][A-Za-z0-9_]*)>", r"(?P<\1>", pattern)


def test_family_pins_move_with_one_grouped_update():
    """The family entries are managed data: the grouped Renovate update
    moves them, so the guard asserts invariants, not frozen heads. Every
    family ref is a full commit id, the paired meshtastic entries share
    one digest, and the lock's family is exactly the family the renovate
    config names. medre and medre-openhop may deliberately diverge: the
    openhop qualification pair holds its own medre fork pin
    (docs/openhop-qualification.md), so their equality is not an
    invariant."""
    data = lock(ROOT)
    rule = next(
        r
        for r in _renovate_config()["packageRules"]
        if r.get("groupName") == "medre family"
    )
    grouped = {
        f"https://github.com/{name}.git"
        for name in rule["matchDepNames"]
        if name.startswith("jeremiah-k/")
    }
    assert grouped == FAMILY_REPOS
    family = {k: v for k, v in data.items() if v["url"] in grouped}
    assert len(family) == 7
    assert all(re.fullmatch(r"[0-9a-f]{40}", v["ref"]) for v in family.values())
    assert data["medre-adapter-meshtastic"]["ref"] == (
        data["medre-adapter-meshtastic-openhop"]["ref"]
    )


def test_installed_family_distributions_stay_in_the_family_group():
    """The published distributions the lab installs belong to the same
    requalification set as the source pins, so they must travel in the
    family pull request instead of opening one of their own."""
    rule = next(
        r
        for r in _renovate_config()["packageRules"]
        if r.get("groupName") == "medre family"
    )
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    declared = {
        re.split(r"[<>=!\[\s]", requirement, maxsplit=1)[0]
        for group in project.get("optional-dependencies", {}).values()
        for requirement in group
    }
    family = {
        name
        for name in declared
        if name == "medre" or name.startswith("medre-adapter-")
    }
    assert family
    assert family <= set(rule["matchDepNames"])


def test_the_source_pin_manager_extracts_exactly_the_family():
    """The committed regex runs against all three pinned files: it must
    surface the seven family entries and nothing else, so the relay and
    the qualified openHop core/repeater pins stay outside the grouped
    update by construction, not by convention."""
    pattern = _js_named_groups(_source_pin_manager()["matchStrings"][0])
    expected = sorted(
        [
            "jeremiah-k/medre",
            "jeremiah-k/medre",
            "jeremiah-k/medre-adapter-matrix",
            "jeremiah-k/medre-adapter-meshtastic",
            "jeremiah-k/medre-adapter-meshtastic",
            "jeremiah-k/medre-adapter-lxmf",
            "jeremiah-k/medre-adapter-meshcore",
        ]
    )
    for rel in (
        "sources.lock.json",
        "lab/presets/base.json",
        "lab/presets/openhop-companion.json",
    ):
        text = (ROOT / rel).read_text()
        found = sorted(m.group("depName") for m in re.finditer(pattern, text))
        assert found == expected, rel


def test_qualified_pins_move_only_with_a_requalification_round():
    """The relay, the openHop core/repeater, the Session prototype, the
    PySOGS server and the adapter-at-head fake lanes' adapter pins are
    qualification pins: the exact revisions the rig or the lane was
    qualified against, asserted literally so nothing but a requalification
    round moves them."""
    data = lock(ROOT)
    assert data["mmrelay"]["ref"] == "cde8f5227c1d471ef4b815c3ceef9017d21251a2"
    assert data["openhop-core"]["ref"] == ("7eb2b9ea44de6ae2b7a02993a93e75d7cb8c49a6")
    assert data["openhop-repeater"]["ref"] == (
        "a261da7d834fe6ea8f638772654b25b98828d9b1"
    )
    assert data["medre-adapter-session"]["ref"] == (
        "836695d263cf6cb818a62b25167537045fc5e362"
    )
    assert data["session-pysogs"]["ref"] == ("75d0ef7c01b279d7eeb182cd8f3e45325f8f940c")
    assert data["medre-adapter-telegram"]["ref"] == (
        "a22245417d54d1439c05cf2e7a182eadb60950c1"
    )
    assert data["medre-adapter-discord"]["ref"] == (
        "cb589e94e550a04ec86b5eecfe4f4bf423786f23"
    )
    assert data["medre-adapter-simplexchat"]["ref"] == (
        "c4c78e0bad75846965d0480c6a72e1b3a9d3f2a6"
    )


def test_openhop_candidate_pins_use_the_publishing_forks():
    for rel in (
        "sources.lock.json",
        "lab/presets/base.json",
        "lab/presets/openhop-companion.json",
    ):
        data = json.loads((ROOT / rel).read_text())
        sources = data.get("sources", data)
        assert sources["openhop-core"]["url"] == (
            "https://github.com/jeremiah-k/openhop_core.git"
        )
        assert sources["openhop-repeater"]["url"] == (
            "https://github.com/jeremiah-k/openhop_repeater.git"
        )


def test_openhop_urls_are_public_https():
    data = lock(ROOT)
    for name in OPENHOP_SOURCE_GROUP:
        assert data[name]["url"].startswith("https://github.com/")
        assert "@" not in data[name]["url"]


def test_source_groups_are_disjoint_and_complete():
    """The two rig groups and the three lane groups partition the sources."""
    default = set(DEFAULT_SOURCE_GROUP)
    openhop = set(OPENHOP_SOURCE_GROUP)
    lane = set(SESSION_SOURCE_GROUP)
    fake = set(FAKE_SOURCE_GROUP)
    sogs = set(SOGS_SOURCE_GROUP)
    assert (
        not default & openhop
        and not default & lane
        and not default & fake
        and not default & sogs
        and not openhop & lane
        and not openhop & fake
        and not openhop & sogs
        and not lane & fake
        and not lane & sogs
        and not fake & sogs
    )
    assert default | openhop | lane | fake | sogs == set(SOURCES)


def test_manifests_cover_their_groups():
    """Each manifest names exactly the MOUNTED sources of its rig.

    mmrelay is baked into the relay images and mounted nowhere, so it is
    qualified by the host-only source check, not by a container mount.
    The SOGS lane's PySOGS checkout is baked into the medre-lab-sogs image
    the same way: it is qualified by the host-only source check.
    """
    default_names = {name for names in DEFAULT_MANIFEST.values() for name in names}
    openhop_names = {name for names in OPENHOP_MANIFEST.values() for name in names}
    assert default_names == set(DEFAULT_SOURCE_GROUP) - {"mmrelay"}
    assert openhop_names == set(OPENHOP_SOURCE_GROUP)
    # The Session lane group feeds no rig container: its checkout is
    # qualified directly, mounted nowhere.
    assert not set(SESSION_SOURCE_GROUP) & (default_names | openhop_names)
    # The SOGS group feeds no mount either: the sogs image bakes its
    # checkout through a build context, so the host-only check covers it.
    assert not set(SOGS_SOURCE_GROUP) & (default_names | openhop_names)
    # The fake-lane group feeds no mount either: the at-head scenarios
    # install the adapter from the checkout, so the host-only check
    # covers it.
    assert not set(FAKE_SOURCE_GROUP) & (default_names | openhop_names)
    # The default manifest must NOT name the openHop containers: the
    # default scenario suite checks it with live container inspection.
    assert "medre-lab-medre-openhop" not in DEFAULT_MANIFEST
    assert "medre-lab-openhop-repeater" not in DEFAULT_MANIFEST


@pytest.mark.parametrize("change", ["missing", "moving", "credential"])
def test_invalid_source_plan_rejected(tmp_path, change):
    root = Path(__file__).resolve().parents[1]
    data = json.loads((root / "sources.lock.json").read_text())
    if change == "missing":
        del data["medre"]
    if change == "moving":
        data["medre"]["ref"] = "main"
    if change == "credential":
        data["medre"]["url"] = "https://user:password@github.com/owner/repo"
    (tmp_path / "sources.lock.json").write_text(json.dumps(data))
    with pytest.raises(ValueError):
        lock(tmp_path)


def test_duplicate_lock_key_rejected(tmp_path):
    (tmp_path / "sources.lock.json").write_text('{"medre":{},"medre":{}}')
    with pytest.raises(ValueError, match="duplicate"):
        lock(tmp_path)


def test_every_committed_preset_is_structurally_valid():
    """Every lab/presets/*.json validates against the preset schema.

    The library check also fails on an EMPTY presets directory and on a
    library that does not record the current lock's pin set, so a preset
    edit can never silently orphan the rig's own lock.
    """
    library = presets.validate_preset_library(ROOT)
    assert {preset["name"] for preset in library} >= {"base", "openhop-companion"}


def test_the_locks_pin_set_is_recorded_by_a_preset():
    """Membership, not uniqueness: the lock's pin set must equal AT LEAST
    ONE preset's pin set. Distinct presets may share pins (they differ in
    topology, suite or intent) -- the seeds do exactly that."""
    pins = lock(ROOT)
    library = presets.load_library(ROOT)
    matching = [preset["name"] for preset in library if preset["sources"] == pins]
    assert matching, "no preset records the current lock's pin set"


def test_seed_presets_record_the_ruled_choices():
    """base: the plain rig and the compose suite. openhop-companion: the
    qualification rig with the driver's stages. Both record the same pin
    set -- that is the point of the membership rule."""
    base = presets.read_preset(ROOT, "base")
    companion = presets.read_preset(ROOT, "openhop-companion")
    assert base["topology"] == "base"
    # The base rig records the scenarios it can actually run, named one by
    # one: the broad "scenarios" entry would claim the families the plain
    # rig cannot execute.
    assert base["suite"] == [
        f"scenario:{name}"
        for name in presets.scenario_names(ROOT)
        if _scenario_family(name) in (None, "base")
    ]
    assert companion["topology"] == "openhop"
    assert companion["suite"] == [
        f"qual:{stage}" for stage in presets.qualify_stage_names(ROOT)
    ]
    assert base["sources"] == companion["sources"] == lock(ROOT)


def test_an_empty_preset_library_is_a_failure(tmp_path):
    (tmp_path / "lab" / "presets").mkdir(parents=True)
    with pytest.raises(ValueError, match="empty"):
        presets.load_library(tmp_path)


def test_a_library_without_the_current_pins_is_a_failure(tmp_path):
    (tmp_path / "lab" / "presets").mkdir(parents=True)
    (tmp_path / "lab" / "run-scenarios.sh").write_text("")
    # The preset names the scenarios it can run, so the fixtures they name
    # must exist for the library to load at all.
    shutil.copytree(ROOT / "scenarios", tmp_path / "scenarios")
    (tmp_path / "sources.lock.json").write_text(
        (ROOT / "sources.lock.json").read_text()
    )
    data = json.loads((ROOT / "lab/presets/base.json").read_text())
    data["name"] = "base"
    data["sources"]["medre"]["ref"] = "0" * 40
    (tmp_path / "lab" / "presets" / "base.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="no preset records"):
        presets.validate_preset_library(tmp_path)


# --- fetch materialization ------------------------------------------------------


def test_matrix_is_the_only_source_requiring_git_objects_inside_a_build_context():
    recipe = (ROOT / "lab/mmrelay/Dockerfile").read_text(encoding="utf-8")
    assert "COPY --from=medre-matrix-src . /app/adapter-matrix/" in recipe
    assert "git+file:///app/adapter-matrix@" in recipe
    assert rig.MATRIX_BAKE_SOURCE == "medre-adapter-matrix"


def run_git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Lab Test",
            "-c",
            "user.email=lab@example.invalid",
            *args,
        ],
        text=True,
        stderr=subprocess.STDOUT,
    ).strip()


def make_seed_repo(repos: Path, name: str) -> str:
    """A tiny local history whose HEAD becomes the pin.

    The main tip carries the module files the mount guard checks. A second
    branch adds one blob a blob:none clone never materializes, so a partial
    store is provable by object ids alone.
    """
    repo = repos / name
    repo.mkdir(parents=True)
    run_git(repo, "init", "-q", "-b", "main")
    run_git(repo, "config", "uploadpack.allowFilter", "true")
    for key, info in SOURCES.items():
        file = repo / info[1]
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"# {key}\n", encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "module files")
    run_git(repo, "checkout", "-q", "-b", "side")
    (repo / "side.txt").write_text("side\n", encoding="utf-8")
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", "side")
    run_git(repo, "checkout", "-q", "main")
    return run_git(repo, "rev-parse", "HEAD")


def store_ids(repo: Path) -> set[str]:
    """Every object id physically present in a repository's store."""
    out = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "cat-file",
            "--batch-all-objects",
            "--batch-check=%(objectname)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return set(out.stdout.split())


def local_git_runner(repos: Path, calls: list):
    """subprocess.run stand-in for rig.fetch: the fake lock URLs resolve to
    the local seeds, so every clone is real plumbing minus the network.
    Refetches need no rewrite: each checkout's origin already points at its
    seed, exactly as production origins point at the reachable lock URL.
    Calls are recorded verbatim, before the rewrite."""
    real_run = subprocess.run

    def run(argv, **kwargs):
        calls.append(list(argv))
        argv = list(argv)
        if argv[:2] == ["git", "clone"]:
            for index, arg in enumerate(argv):
                if arg.startswith("https://github.com/fake/"):
                    argv[index] = f"file://{repos / Path(arg).stem}"
                    break
        return real_run(argv, **kwargs)

    return run


def build_fetch_root(tmp_path: Path, pins: dict) -> Path:
    """A minimal lab root: the given lock plus the real mount guard."""
    root = tmp_path / "labroot"
    root.mkdir()
    (root / "sources.lock.json").write_text(json.dumps(pins, indent=2) + "\n")
    (root / "lab").mkdir()
    (root / "lab" / "config").mkdir()
    shutil.copyfile(
        ROOT / "lab/check_source_mounts.py", root / "lab/check_source_mounts.py"
    )
    return root


def seed_pins(repos: Path) -> dict:
    return {
        name: {
            "url": f"https://github.com/fake/{name}.git",
            "ref": make_seed_repo(repos, name),
        }
        for name in SOURCES
    }


def partial_filter_config(checkout: Path):
    return subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "config",
            "--get",
            "remote.origin.partialclonefilter",
        ],
        capture_output=True,
        text=True,
    )


def test_fetch_clones_baked_sources_complete_and_keeps_others_partial(
    tmp_path, monkeypatch
):
    """Baked checkouts materialize; non-baked checkouts stay partial.

    The Matrix checkout serves a clone over the same transport used by the
    image's git+file install.
    """
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    pins = seed_pins(seeds)
    root = build_fetch_root(tmp_path, pins)
    calls: list = []
    monkeypatch.setattr(rig.subprocess, "run", local_git_runner(seeds, calls))
    rig.fetch(root)

    clones = {
        Path(argv[-1]).name: argv for argv in calls if argv[:2] == ["git", "clone"]
    }
    assert set(clones) == set(SOURCES)
    assert "--filter=blob:none" not in clones["medre-adapter-matrix"]
    assert all(
        "--filter=blob:none" in clones[name]
        for name in SOURCES
        if name != "medre-adapter-matrix"
    )

    baked = root / "sources" / "medre-adapter-matrix"
    assert not (store_ids(seeds / "medre-adapter-matrix") - store_ids(baked))
    assert partial_filter_config(baked).returncode != 0
    subprocess.run(
        ["git", "clone", "-q", f"file://{baked}", str(tmp_path / "servable")],
        check=True,
    )

    partial = root / "sources" / "mmrelay"
    assert partial_filter_config(partial).stdout.strip() == "blob:none"
    assert store_ids(seeds / "mmrelay") - store_ids(partial)


def test_prepare_repairs_an_existing_partial_matrix_checkout(tmp_path, monkeypatch):
    """An existing blob:none checkout of a baked source is refetched
    unfiltered in place, without being reset.

    This is the defect's standing damage: checkouts provisioned by an older
    fetch leave every cold bake dead on upload-pack exit 128. The repair
    makes the presets era's manual object-store completion automatic.
    """
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    pins = seed_pins(seeds)
    root = build_fetch_root(tmp_path, pins)
    checkout = root / "sources" / "medre-adapter-matrix"
    checkout.parent.mkdir(parents=True)
    subprocess.run(
        [
            "git",
            "clone",
            "-q",
            "--no-checkout",
            "--filter=blob:none",
            f"file://{seeds / 'medre-adapter-matrix'}",
            str(checkout),
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(checkout),
            "checkout",
            "-q",
            "--detach",
            pins["medre-adapter-matrix"]["ref"],
        ],
        check=True,
    )
    seed_ids = store_ids(seeds / "medre-adapter-matrix")
    assert seed_ids - store_ids(checkout), "fixture must start genuinely partial"

    calls: list = []
    monkeypatch.setattr(rig.subprocess, "run", local_git_runner(seeds, calls))
    rig.fetch_checkouts(root, pins)
    assert partial_filter_config(checkout).stdout.strip() == "blob:none"
    rig.prepare(root)

    refetches = [argv for argv in calls if "--refetch" in argv]
    assert refetches == [
        ["git", "-C", str(checkout), "fetch", "--refetch", "--no-filter", "origin"]
    ]
    assert not (seed_ids - store_ids(checkout))
    assert partial_filter_config(checkout).returncode != 0
    assert run_git(checkout, "rev-parse", "HEAD") == pins["medre-adapter-matrix"]["ref"]
    subprocess.run(
        ["git", "clone", "-q", f"file://{checkout}", str(tmp_path / "servable")],
        check=True,
    )


def test_materialize_failed_fetch_preserves_retry_marker(tmp_path, monkeypatch):
    repo = tmp_path / "checkout"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    run_git(repo, "config", "remote.origin.partialclonefilter", "blob:none")
    real_run = subprocess.run

    def fail_fetch(argv, **kwargs):
        if "--refetch" in argv:
            raise subprocess.CalledProcessError(128, argv)
        return real_run(argv, **kwargs)

    monkeypatch.setattr(rig.subprocess, "run", fail_fetch)
    with pytest.raises(subprocess.CalledProcessError):
        rig.materialize(repo)
    assert partial_filter_config(repo).stdout.strip() == "blob:none"


def test_materialize_rejects_missing_objects_without_filter(tmp_path):
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    make_seed_repo(seeds, "seed")
    repo = seeds / "seed"
    blob = run_git(repo, "rev-parse", "HEAD:src/medre/core/rendering/text_helpers.py")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    assert partial_filter_config(repo).returncode != 0
    with pytest.raises(RuntimeError, match="Incomplete baked source"):
        rig.materialize(repo)


def test_materialize_refuses_an_external_object_store(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    run_git(source, "init", "-q", "-b", "main")
    alternate = source / ".git" / "objects" / "info" / "alternates"
    alternate.write_text(str(tmp_path / "external"))
    with pytest.raises(RuntimeError, match="independent Git clone"):
        rig.materialize(source)
