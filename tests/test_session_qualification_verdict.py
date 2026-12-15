"""Qualification verdicts fail closed when their environment changes."""

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "session_support",
    Path(__file__).resolve().parents[1] / "lab/session/session_support.py",
)
assert _SPEC is not None and _SPEC.loader is not None
support = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(support)


@pytest.mark.parametrize(
    "sdk_present,installed_core,pinned,suite_status,expected",
    [
        (False, "0.3.9", True, 0, "pass"),
        (True, "0.3.9", True, 0, "failed"),
        (False, "0.3.4", True, 0, "failed"),
        (False, None, True, 0, "failed"),
        (False, "0.3.9", False, 0, "failed"),
        (False, "0.3.9", True, 1, "failed"),
    ],
)
def test_verdict_rechecks_environment(
    tmp_path, monkeypatch, sdk_present, installed_core, pinned, suite_status, expected
):
    wheel = tmp_path / "adapter.whl"
    wheel.write_bytes(b"synthetic wheel")
    monkeypatch.setattr(
        support, "find_spec", lambda _: object() if sdk_present else None
    )
    monkeypatch.setattr(
        support,
        "installed_versions",
        lambda names: {
            name: installed_core if name == "medre" else "test" for name in names
        },
    )
    monkeypatch.setattr(support, "installed_wheel_matches", lambda _: True)
    result = support.write_verdict(
        tmp_path,
        adapter_ref="a" * 40,
        medre_version="0.3.9",
        status=suite_status,
        wheel=wheel,
        checkout_pinned=pinned,
    )
    assert result["checks"]["sdk_free_environment"] == (not sdk_present)
    assert result["checks"]["released_core_version"] == (installed_core == "0.3.9")
    assert result["verdict"] == expected
    assert (tmp_path / "verdict.json").is_file()
