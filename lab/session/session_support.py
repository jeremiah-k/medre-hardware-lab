"""Pure helpers for the Session prototype qualification lanes.

Standard library only, so the lab's offline tests can import this module
without the campaign's optional dependencies. The campaign entry points
(qualify.sh, qualify-sdk.sh) consume these helpers.

Two lanes qualify the PINNED prototype checkout's test suite. The
SDK-free lane builds the wheel from the locked checkout, installs no
session-python, and runs the suite's non-SDK selection; the SDK lane
installs the session-python version the pinned checkout declares and
runs the ``sdk`` selection. Both run offline against the adapter's
scripted fake swarm — prototype qualifications of SDK-free or SDK-gated
behavior respectively, never live Session network campaigns and never
release metadata.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from importlib.metadata import PackageNotFoundError, distribution
from importlib.util import find_spec
from pathlib import Path

QUALIFICATION_NAME = "session_sdk_free_prototype"
#: The adapter's own CI split: everything without the ``sdk`` marker runs
#: with the wheel installed ``--no-deps``, so no session-python is present.
SDK_FREE_PYTEST_ARGS = ("-m", "not sdk")
SDK_MODULE = "session_python"
#: The distribution name of the pinned Session SDK, normalized per PEP 503.
SDK_DIST_NAME = "session-python"
SOURCE_KEY = "medre-adapter-session"
RUNNER_FILES = ("qualify.sh", "session_support.py")
#: The verdict facts the SDK-free lane can assert itself, in the order
#: they are established during a run.
LANE_CHECKS = (
    "pinned_checkout",
    "sdk_free_environment",
    "released_core_version",
    "wheel_provenance",
    "offline_test_suite",
)
#: The SDK lane qualifies the same pinned checkout with the real
#: session-python client the adapter declares, still offline against the
#: scripted fake swarm.
SDK_QUALIFICATION_NAME = "session_sdk_prototype"
SDK_PYTEST_ARGS = ("-m", "sdk")
SDK_RUNNER_FILES = ("qualify-sdk.sh", "session_support.py")
#: The verdict facts the SDK lane can assert itself, in the order they are
#: established during a run.
SDK_LANE_CHECKS = (
    "pinned_checkout",
    "sdk_environment",
    "released_core_version",
    "wheel_provenance",
    "offline_test_suite",
)
#: What each lane's verdict records, all re-derived from the live campaign
#: environment when the verdict is written.
LANES = {
    "sdkfree": {
        "qualification": QUALIFICATION_NAME,
        "pytest_args": SDK_FREE_PYTEST_ARGS,
        "runner_files": RUNNER_FILES,
        "packages": ("medre", SOURCE_KEY, "pytest", "pytest-asyncio", "pytest-timeout"),
        "checks": LANE_CHECKS,
    },
    "sdk": {
        "qualification": SDK_QUALIFICATION_NAME,
        "pytest_args": SDK_PYTEST_ARGS,
        "runner_files": SDK_RUNNER_FILES,
        "packages": (
            "medre",
            SOURCE_KEY,
            "pytest",
            "pytest-asyncio",
            "pytest-timeout",
            SDK_DIST_NAME,
        ),
        "checks": SDK_LANE_CHECKS,
    },
}


def verify_checkout(root, checkout):
    """The lane qualifies exactly the lock's pinned commit.

    Returns the pinned ref. A checkout on another revision, with
    modified tracked files, or with stray untracked files is refused:
    the qualification inputs are the committed tree at the pin.
    """
    root = Path(root)
    checkout = Path(checkout)
    pins = json.loads((root / "sources.lock.json").read_text(encoding="utf-8"))
    entry = pins.get(SOURCE_KEY)
    if not entry:
        raise ValueError(f"{root / 'sources.lock.json'} does not pin {SOURCE_KEY}")

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(checkout), *args], text=True, stderr=subprocess.PIPE
        ).strip()

    if Path(git("rev-parse", "--show-toplevel")).resolve() != checkout.resolve():
        raise ValueError(f"{checkout}: expected a checkout root")
    head = git("rev-parse", "HEAD")
    if head != entry["ref"]:
        raise ValueError(
            f"{checkout}: HEAD {head} differs from the pinned prototype "
            f"{entry['ref']}; run: medre-lab sources fetch"
        )
    dirty = git("status", "--porcelain")
    if dirty:
        raise ValueError(
            f"{checkout}: modified or untracked files are not qualification inputs"
        )
    # Pytest collects and the wheel build read ignored files under these
    # paths like committed ones, but pytest's own caches must pass.
    hidden = [
        path
        for path in git(
            "ls-files", "--others", "-i", "--exclude-standard", "--", "src", "tests"
        ).splitlines()
        if path.endswith(".py")
    ]
    if hidden:
        raise ValueError(
            f"{checkout}: ignored Python files under src or tests are not "
            "qualification inputs"
        )
    return head


def assert_sdk_free():
    """The SDK-free lane requires the SDK's absence.

    A session-python import anywhere in the campaign environment turns the
    run into the SDK lane, which is a different evidence class; refuse it
    instead of reporting the wrong class.
    """
    if find_spec(SDK_MODULE) is not None:
        raise RuntimeError(
            "the SDK-free lane requires no session-python install; "
            "recreate the campaign environment without the SDK"
        )


def _normalized_requirement_name(requirement):
    """PEP 503 normalization of a requirement string's distribution name."""
    match = re.match(r"\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)", requirement)
    if not match:
        return ""
    return re.sub(r"[-_.]+", "-", match.group(1)).lower()


def declared_sdk_requirement(pyproject):
    """The adapter's own session-python pin, read from its package metadata.

    The SDK lane installs and verifies exactly the version the pinned
    checkout declares; a lab-side copy of the version would drift from the
    adapter and qualify an SDK it never asked for.
    """
    data = tomllib.loads(Path(pyproject).read_text(encoding="utf-8"))
    dependencies = data.get("project", {}).get("dependencies", [])
    matches = [
        requirement
        for requirement in dependencies
        if _normalized_requirement_name(requirement) == SDK_DIST_NAME
    ]
    if len(matches) != 1:
        raise ValueError(
            f"{pyproject}: expected exactly one {SDK_DIST_NAME} dependency, "
            f"found {len(matches)}"
        )
    requirement = matches[0].strip()
    # An unpinned or range-pinned SDK would let the campaign resolve a
    # different client than the adapter's CI runs; require an exact pin.
    sdk_pin_version(requirement)
    return requirement


def sdk_pin_version(requirement):
    """The exact version an SDK pin demands, for the presence checks."""
    name, separator, version = requirement.partition("==")
    if (
        not separator
        or not version.strip()
        or _normalized_requirement_name(name) != SDK_DIST_NAME
    ):
        raise ValueError(f"expected an exact {SDK_DIST_NAME} pin, got {requirement!r}")
    return version.strip()


def installed_sdk_version():
    """The campaign environment's session-python version, or None."""
    return installed_versions((SDK_DIST_NAME,)).get(SDK_DIST_NAME)


def assert_sdk_present(requirement):
    """The SDK lane requires the declared SDK at the declared version.

    A missing or off-version session-python makes the run a different
    evidence class than the verdict records; refuse it instead of reporting
    the wrong environment.
    """
    expected = sdk_pin_version(requirement)
    installed = installed_sdk_version()
    if installed != expected:
        found = "no session-python install" if installed is None else installed
        raise RuntimeError(
            f"the SDK lane requires {SDK_DIST_NAME}=={expected}; found {found}"
        )


def lane_test_dependencies(pyproject):
    """The adapter's own test pins, read from the pinned checkout.

    The lane installs exactly the adapter's ``test`` extra, so the suite
    runs under the same pytest stack the adapter's CI uses.
    """
    data = tomllib.loads(Path(pyproject).read_text(encoding="utf-8"))
    return sorted(data["project"]["optional-dependencies"]["test"])


def wheel_digest(wheel):
    """The SHA-256 of the wheel the lane built and installed."""
    with Path(wheel).open("rb") as artifact:
        return hashlib.file_digest(artifact, "sha256").hexdigest()


def installed_wheel_matches(wheel_digest_value, name=SOURCE_KEY):
    """The installed distribution must be the wheel the lane built.

    Mirrors the chat-services runner: the install is only provenance when
    the distribution's own direct-url metadata hashes to the artifact.
    """
    try:
        direct = json.loads(distribution(name).read_text("direct_url.json") or "{}")
    except (PackageNotFoundError, OSError, ValueError, TypeError):
        return False
    if not isinstance(direct, dict):
        return False
    archive = direct.get("archive_info")
    if not isinstance(archive, dict):
        return False
    hashes = archive.get("hashes")
    return isinstance(hashes, dict) and hashes.get("sha256") == wheel_digest_value


def installed_versions(names):
    """Package versions of the campaign environment, for the verdict.

    A missing distribution records None instead of failing: the verdict
    must be written even when the environment is wrong.
    """
    versions = {}
    for name in sorted(names):
        try:
            versions[name] = distribution(name).version
        except PackageNotFoundError:
            versions[name] = None
    return versions


def runner_digests(directory, files=RUNNER_FILES):
    """SHA-256 of every runner file, recorded like the chat-services
    verdict records its own."""
    directory = Path(directory)
    return {
        name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
        for name in files
    }


def write_verdict(
    evidence_dir, *, adapter_ref, medre_version, status, wheel, checkout_pinned
):
    """Record the SDK-free run's verdict; every failure mode still writes one.

    checkout_pinned records whether the checkout still matched the
    lock's pin when the run's inputs were consumed.
    """
    return _record_verdict(
        "sdkfree",
        evidence_dir,
        adapter_ref=adapter_ref,
        medre_version=medre_version,
        status=status,
        wheel=wheel,
        checkout_pinned=checkout_pinned,
    )


def write_sdk_verdict(
    evidence_dir,
    *,
    adapter_ref,
    medre_version,
    status,
    wheel,
    checkout_pinned,
    sdk_requirement,
):
    """Record the SDK run's verdict; every failure mode still writes one.

    sdk_requirement is the adapter's declared session-python pin; the
    verdict rechecks the installed SDK against it at recording time.
    """
    return _record_verdict(
        "sdk",
        evidence_dir,
        adapter_ref=adapter_ref,
        medre_version=medre_version,
        status=status,
        wheel=wheel,
        checkout_pinned=checkout_pinned,
        sdk_requirement=sdk_requirement,
    )


def _record_verdict(
    lane,
    evidence_dir,
    *,
    adapter_ref,
    medre_version,
    status,
    wheel,
    checkout_pinned,
    sdk_requirement=None,
):
    """Assemble a lane's verdict from the environment as it stands now.

    Every environment check is re-derived at recording time: a verdict may
    only bless what the live environment still proves.
    """
    definition = LANES[lane]
    checks = dict.fromkeys(definition["checks"], False)
    if checkout_pinned:
        checks["pinned_checkout"] = True
    if lane == "sdk":
        checks["sdk_environment"] = installed_sdk_version() == sdk_pin_version(
            sdk_requirement
        )
    else:
        # The environment was checked before pytest, but a final verdict
        # must not bless a changed interpreter or installed distribution.
        checks["sdk_free_environment"] = find_spec(SDK_MODULE) is None
    packages = installed_versions(definition["packages"])
    checks["released_core_version"] = packages["medre"] == medre_version
    digest = wheel_digest(wheel)
    checks["wheel_provenance"] = installed_wheel_matches(digest)
    checks["offline_test_suite"] = status == 0
    document = {
        "qualification": definition["qualification"],
        "lab_revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[2],
            text=True,
        ).strip(),
        "adapter_ref": adapter_ref,
        "medre_version": medre_version,
        "pytest_args": list(definition["pytest_args"]),
        "packages": packages,
        "wheel_sha256": digest,
        "runner_sha256": runner_digests(
            Path(__file__).parent, definition["runner_files"]
        ),
        "checks": checks,
        "verdict": "pass" if status == 0 and all(checks.values()) else "failed",
    }
    if lane == "sdk":
        document["lane"] = "sdk"
        document["sdk_requirement"] = sdk_requirement
    with (Path(evidence_dir) / "verdict.json").open("x", encoding="utf-8") as out:
        json.dump(document, out, indent=2)
        out.write("\n")
    return document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    verify = sub.add_parser("verify-checkout")
    verify.add_argument("root", type=Path)
    verify.add_argument("checkout", type=Path)

    sub.add_parser("assert-sdk-free")

    deps = sub.add_parser("test-deps")
    deps.add_argument("checkout", type=Path)

    declared = sub.add_parser("declared-sdk")
    declared.add_argument("checkout", type=Path)

    assert_sdk = sub.add_parser("assert-sdk")
    assert_sdk.add_argument("requirement")

    sdk_verdict = sub.add_parser("write-sdk-verdict")
    sdk_verdict.add_argument("--evidence-dir", required=True, type=Path)
    sdk_verdict.add_argument("--adapter-ref", required=True)
    sdk_verdict.add_argument("--medre-version", required=True)
    sdk_verdict.add_argument("--status", required=True, type=int)
    sdk_verdict.add_argument("--checkout-pinned", required=True, choices=("yes", "no"))
    sdk_verdict.add_argument("--wheel", required=True, type=Path)
    sdk_verdict.add_argument("--sdk-requirement", required=True)

    verdict = sub.add_parser("write-verdict")
    verdict.add_argument("--evidence-dir", required=True, type=Path)
    verdict.add_argument("--adapter-ref", required=True)
    verdict.add_argument("--medre-version", required=True)
    verdict.add_argument("--status", required=True, type=int)
    verdict.add_argument("--checkout-pinned", required=True, choices=("yes", "no"))
    verdict.add_argument("--wheel", required=True, type=Path)

    args = parser.parse_args()
    if args.command == "verify-checkout":
        print(verify_checkout(args.root, args.checkout))
    elif args.command == "assert-sdk-free":
        assert_sdk_free()
    elif args.command == "test-deps":
        for requirement in lane_test_dependencies(args.checkout / "pyproject.toml"):
            print(requirement)
    elif args.command == "declared-sdk":
        print(declared_sdk_requirement(args.checkout / "pyproject.toml"))
    elif args.command == "assert-sdk":
        assert_sdk_present(args.requirement)
    elif args.command == "write-sdk-verdict":
        document = write_sdk_verdict(
            args.evidence_dir,
            adapter_ref=args.adapter_ref,
            medre_version=args.medre_version,
            status=args.status,
            wheel=args.wheel,
            checkout_pinned=args.checkout_pinned == "yes",
            sdk_requirement=args.sdk_requirement,
        )
        if document["verdict"] != "pass":
            return 1
    elif args.command == "write-verdict":
        document = write_verdict(
            args.evidence_dir,
            adapter_ref=args.adapter_ref,
            medre_version=args.medre_version,
            status=args.status,
            wheel=args.wheel,
            checkout_pinned=args.checkout_pinned == "yes",
        )
        if document["verdict"] != "pass":
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
