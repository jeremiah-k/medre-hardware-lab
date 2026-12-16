"""Pure helpers for the Session prototype qualification lane.

Standard library only, so the lab's offline tests can import this module
without the campaign's optional dependencies. The campaign entry point
(qualify.sh) consumes these helpers.

The lane qualifies the PINNED prototype checkout's SDK-free test suite:
the wheel is built from the locked checkout, the campaign environment
installs no session-python SDK, and the suite runs offline against the
adapter's scripted fake swarm. It is a prototype qualification of
SDK-free behavior only — never a live Session network campaign and never
release metadata.
"""

import argparse
import hashlib
import json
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
SOURCE_KEY = "medre-adapter-session"
RUNNER_FILES = ("qualify.sh", "session_support.py")
#: The verdict facts the lane can assert itself, in the order they are
#: established during a run.
LANE_CHECKS = (
    "pinned_checkout",
    "sdk_free_environment",
    "released_core_version",
    "wheel_provenance",
    "offline_test_suite",
)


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
    except PackageNotFoundError:
        return False
    return direct.get("archive_info", {}).get("hashes", {}).get("sha256") == (
        wheel_digest_value
    )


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


def runner_digests(directory):
    """SHA-256 of every runner file, recorded like the chat-services
    verdict records its own."""
    directory = Path(directory)
    return {
        name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
        for name in RUNNER_FILES
    }


def write_verdict(
    evidence_dir, *, adapter_ref, medre_version, status, wheel, checkout_pinned
):
    """Record the run's verdict; every failure mode still writes one.

    checkout_pinned records whether the checkout still matched the
    lock's pin when the run's inputs were consumed.
    """
    checks = dict.fromkeys(LANE_CHECKS, False)
    if checkout_pinned:
        checks["pinned_checkout"] = True
    # The environment was checked before pytest, but a final verdict must
    # not bless a changed interpreter or installed distribution.
    checks["sdk_free_environment"] = find_spec(SDK_MODULE) is None
    packages = installed_versions(
        ("medre", SOURCE_KEY, "pytest", "pytest-asyncio", "pytest-timeout")
    )
    checks["released_core_version"] = packages["medre"] == medre_version
    digest = wheel_digest(wheel)
    checks["wheel_provenance"] = installed_wheel_matches(digest)
    checks["offline_test_suite"] = status == 0
    document = {
        "qualification": QUALIFICATION_NAME,
        "lab_revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parents[2],
            text=True,
        ).strip(),
        "adapter_ref": adapter_ref,
        "medre_version": medre_version,
        "pytest_args": list(SDK_FREE_PYTEST_ARGS),
        "packages": packages,
        "wheel_sha256": digest,
        "runner_sha256": runner_digests(Path(__file__).parent),
        "checks": checks,
        "verdict": "pass" if status == 0 and all(checks.values()) else "failed",
    }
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
