#!/usr/bin/env python3
"""Provision private openHop identity files and render the committed templates."""

from __future__ import annotations

import argparse
import os
import re
import secrets
import tempfile
from pathlib import Path

from openhop_config_access import grant


def private_write(path: Path, text: str, *, new_only: bool = False) -> None:
    """Publish a complete private file; do not replace a persisted identity."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        if new_only:
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
        else:
            os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def credentials(path: Path, prefixes: tuple[str, ...]) -> dict[str, str]:
    expected = {
        prefix + suffix: pattern
        for prefix in prefixes
        for suffix, pattern in (
            ("COMPANION_IDENTITY_KEY", r"[0-9a-f]{64}"),
            ("ADMIN_PASSWORD", r"[A-Za-z0-9_-]+"),
            ("GUEST_PASSWORD", r"[A-Za-z0-9_-]+"),
            ("JWT_SECRET", r"[0-9a-f]{64}"),
        )
    }
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        values = {
            key: (
                secrets.token_hex(32)
                if pattern == r"[0-9a-f]{64}"
                else secrets.token_urlsafe(24)
            )
            for key, pattern in expected.items()
        }
        private_write(
            path,
            "".join(f"{key}={value}\n" for key, value in values.items()),
            new_only=True,
        )
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError(f"{path}: expected a private regular identity file")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if (
            not sep
            or key in values
            or key not in expected
            or not re.fullmatch(expected[key], value)
        ):
            raise ValueError(
                f"{path}: malformed existing identity file; preserve it and repair explicitly"
            )
        values[key] = value
    if set(values) != set(expected):
        raise ValueError(
            f"{path}: incomplete existing identity file; preserve it and repair explicitly"
        )
    return values


def provision(root: Path, mode: str) -> None:
    state = root / "lab/state"
    target = state / "config"
    target.mkdir(parents=True, exist_ok=True)
    templates = root / "lab/config"
    if mode == "openhop":
        values = credentials(state / "openhop/secrets.env", ("OPENHOP_",))
        mappings = [
            (
                "openhop-repeater.yaml",
                "openhop-repeater.yaml",
                {f"__{key}__": value for key, value in values.items()},
            ),
            ("medre-openhop.yaml", "medre-openhop.yaml", {}),
        ]
    else:
        values = credentials(
            state / "openhop-radio/secrets.env", ("RADIO_A_", "RADIO_B_")
        )
        mappings = []
        for instance in ("a", "b"):
            prefix = f"RADIO_{instance.upper()}_"
            replacements = {
                f"__RADIO_{key.removeprefix(prefix)}__": value
                for key, value in values.items()
                if key.startswith(prefix)
            }
            replacements["__RADIO_INSTANCE__"] = instance
            mappings.append(
                (
                    "openhop-radio-repeater.yaml",
                    f"openhop-radio-repeater-{instance}.yaml",
                    replacements,
                )
            )
        if mode == "openhop-bridge":
            mappings.append(
                ("medre-openhop-bridge.yaml", "medre-openhop-bridge.yaml", {})
            )
    for template, output, replacements in mappings:
        text = (templates / template).read_text(encoding="utf-8")
        for placeholder, value in replacements.items():
            if placeholder not in text:
                raise ValueError(f"{template}: missing placeholder {placeholder}")
            text = text.replace(placeholder, value)
        # A credential field the template names but the generator does not
        # know would reach the repeater as a literal placeholder.
        remaining = sorted(set(re.findall(r"__[A-Z0-9_]+__", text)))
        if remaining:
            raise ValueError(
                f"{template}: no credential for the placeholder(s) "
                + ", ".join(remaining)
            )
        private_write(target / output, text)
        grant(target / output)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("openhop", "openhop-radio", "openhop-bridge"))
    args = parser.parse_args()
    provision(Path(__file__).resolve().parents[2], args.mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
