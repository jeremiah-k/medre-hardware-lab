#!/usr/bin/env python3
"""Keep the generated repeater configs readable by the repeater containers.

The three repeater services run as uid 1000 (compose.yaml pins
``user: "1000:1000"``) and mount their generated config read-only at
``/etc/openhop_repeater/config.yaml``.  The configs carry credentials and
are written mode 0600 for the invoking user, so on a host whose invoking
user has another uid the repeater cannot read its own config and the
bring-up fails without a useful message.

The file's owner may grant a POSIX ACL entry to the container identity
without any privilege and without making the file group- or
world-readable.  ``grant PATH`` does that after a config is written;
``check PATH...`` applies only the readability decision, changing nothing.
When neither route can make the file readable, both refuse and say how
to proceed.

THE FAULT SETTINGS FILE
-----------------------
The fault proxy reads its settings from a file the driver publishes, and
it runs in a container whose identity is ``${LAB_UID:-1000}``
(compose.yaml).  When the operator's uid differs from that identity, the
published file (private by design) is unreadable for the proxy and the
fault case cannot arm.  The same access contract therefore applies to
the fault settings file: ``check-fault PATH`` and ``grant-fault PATH``
apply it, and the identity they check against is the one the proxy
process actually runs as.

Running the fault rig as a non-root operator is a live gate: the offline
contract is proved here, the non-root run itself still has to be
witnessed on the rig.
"""

from __future__ import annotations

import argparse
import errno
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

# The identity compose.yaml runs the three repeater services with; keep
# the compose file and this constant in step (a test pins both sides).
REPEATER_UID = 1000

# The identity the fault proxy container runs as. compose.yaml passes the
# operator's own uid through LAB_UID and falls back to 1000, so the
# proxy's identity is not necessarily the operator's.
FAULT_PROXY_UID_ENV = "LAB_UID"
DEFAULT_FAULT_PROXY_UID = 1000


def fault_proxy_uid() -> int:
    """The uid the fault proxy process runs as."""
    raw = os.environ.get(FAULT_PROXY_UID_ENV)
    if raw is None:
        return DEFAULT_FAULT_PROXY_UID
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_FAULT_PROXY_UID


class AccessRefused(Exception):
    """The repeater identity cannot be given read access to a config."""


def stat_readable(st: os.stat_result, uid: int) -> bool:
    """Whether uid can read a file with these stat attributes.

    True when uid owns the file (the generator's 0600 gives the owner
    read), when any other user may read it, or when uid's group does.
    """
    if st.st_uid == uid:
        return bool(st.st_mode & stat.S_IRUSR)
    if st.st_gid == uid:
        return bool(st.st_mode & stat.S_IRGRP)
    return bool(st.st_mode & stat.S_IROTH)


def acl_readable(path: Path, uid: int) -> bool:
    """Whether a POSIX ACL grants uid an effective read permission."""
    getfacl = shutil.which("getfacl")
    if getfacl is None:
        return False
    try:
        result = subprocess.run(
            [getfacl, "-n", "-p", str(path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        # An ACL tool that does not answer is not a readable file: the
        # decision must fail closed, not silently pass.
        return False
    except OSError:
        return False
    if result.returncode:
        return False
    for line in result.stdout.splitlines():
        if not line.startswith(f"user:{uid}:"):
            continue
        perms = line.split(":", 2)[2]
        if "#effective:" in perms:
            perms = perms.split("#effective:", 1)[1]
        return "r" in perms
    return False


def uid_can_read(path: Path, uid: int = REPEATER_UID) -> bool:
    """Whether the repeater containers can read this config today."""
    try:
        st = path.stat()
    except OSError:
        return False
    if st.st_uid == uid:
        return bool(st.st_mode & stat.S_IRUSR)
    try:
        os.getxattr(path, "system.posix_acl_access")
    except OSError as exc:
        if exc.errno in {errno.ENODATA, errno.ENOTSUP, errno.EOPNOTSUPP}:
            return stat_readable(st, uid) or acl_readable(path, uid)
        return False
    # Extended ACL group bits are the mask, not group:: permissions.
    # Require a positive named-user grant (conservative for other entries).
    return acl_readable(path, uid)


def refusal(path: Path, uid: int = REPEATER_UID) -> str:
    """Why the lab stops instead of starting an unreadable repeater."""
    st = path.stat()
    return (
        f"cannot make {path} readable by the repeater containers: they "
        f"run as uid {uid}, the file is owned by uid {st.st_uid} with "
        f"mode {stat.S_IMODE(st.st_mode):04o}. Give uid {uid} read access "
        f"without making the file group- or world-readable: run the lab "
        f"as uid {uid} (this invocation is uid {os.getuid()}), or provide "
        f"Linux ACL support and the acl tools (setfacl/getfacl)."
    )


def _owner_perms(path: Path) -> str:
    mode = path.stat().st_mode
    return "".join(
        letter if mode & bit else "-"
        for letter, bit in (
            ("r", stat.S_IRUSR),
            ("w", stat.S_IWUSR),
            ("x", stat.S_IXUSR),
        )
    )


def grant(path: Path, uid: int = REPEATER_UID) -> None:
    """Give the repeater identity read access to a written config.

    Called right after the chmod that makes the file private.  A file
    the identity already reads is left untouched; otherwise the private
    base ACL plus the intended named-reader entry is installed and confirmed, or
    AccessRefused states the file, its owner and mode and the remedies.
    """
    if uid_can_read(path, uid):
        return
    setfacl = shutil.which("setfacl")
    if setfacl is None:
        raise AccessRefused(refusal(path, uid))
    try:
        result = subprocess.run(
            [
                setfacl,
                "--set",
                f"u::{_owner_perms(path)},u:{uid}:r--,g::---,m::r--,o::---",
                str(path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise AccessRefused(
            f"the ACL tool did not answer within 30s for {path}; "
            f"{refusal(path, uid)}"
        ) from exc
    except OSError as exc:
        raise AccessRefused(
            f"the ACL tool could not be run for {path}: {exc}; "
            f"{refusal(path, uid)}"
        ) from exc
    if result.returncode:
        detail = result.stderr.strip()
        message = f"{detail}\n{refusal(path, uid)}" if detail else refusal(path, uid)
        raise AccessRefused(message)
    if not uid_can_read(path, uid):
        raise AccessRefused(refusal(path, uid))


def fault_settings_refusal(path: Path, uid: int | None = None) -> str:
    """Why the fault settings file cannot be read by the proxy process."""
    uid = fault_proxy_uid() if uid is None else uid
    try:
        st = path.stat()
    except OSError:
        return (
            f"the fault settings file {path} does not exist; the fault proxy "
            "has nothing to read and the case cannot arm"
        )
    return (
        f"the fault proxy runs as uid {uid} and cannot read {path}: the file "
        f"is owned by uid {st.st_uid} with mode "
        f"{stat.S_IMODE(st.st_mode):04o}. Export {FAULT_PROXY_UID_ENV}=<your "
        f"uid> so the proxy runs as you (this invocation is uid "
        f"{os.getuid()}), or grant uid {uid} read access with a POSIX ACL."
    )


def fault_settings_readable(path: Path, uid: int | None = None) -> bool:
    """Whether the fault proxy process can read the fault settings file."""
    uid = fault_proxy_uid() if uid is None else uid
    if not path.exists():
        return False
    return uid_can_read(path, uid)


def ensure_fault_settings_readable(path: Path, uid: int | None = None) -> None:
    """Make the fault settings file readable by the proxy process.

    The file stays private: the named-reader ACL entry is the route, and
    a refusal states the identity mismatch and the two remedies.
    """
    uid = fault_proxy_uid() if uid is None else uid
    if not path.exists():
        raise AccessRefused(fault_settings_refusal(path, uid))
    if uid_can_read(path, uid):
        return
    grant(path, uid)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    grant_command = commands.add_parser(
        "grant", help="give the repeater identity read access to a config"
    )
    grant_command.add_argument("path", type=Path)
    check_command = commands.add_parser(
        "check", help="apply the readability decision without changing anything"
    )
    check_command.add_argument("paths", nargs="+", type=Path)
    fault_check = commands.add_parser(
        "check-fault",
        help="apply the fault settings readability decision to the proxy identity",
    )
    fault_check.add_argument("path", type=Path)
    fault_grant = commands.add_parser(
        "grant-fault", help="give the proxy identity read access to the settings"
    )
    fault_grant.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "grant":
            grant(args.path)
        elif args.action == "check-fault":
            if not fault_settings_readable(args.path):
                raise AccessRefused(fault_settings_refusal(args.path))
        elif args.action == "grant-fault":
            ensure_fault_settings_readable(args.path)
        else:
            for path in args.paths:
                # A config that does not exist is not a readable config:
                # the check must not pass a path it never looked at.
                if not path.exists():
                    raise AccessRefused(
                        f"the repeater config {path} does not exist; the "
                        "bring-up cannot mount what is not there"
                    )
                if not uid_can_read(path):
                    raise AccessRefused(refusal(path))
    except (AccessRefused, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
