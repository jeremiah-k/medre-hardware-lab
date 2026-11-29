"""A pinned image that no longer carries a label must be rejected.

The openHop images are stamped with the pin of every source they bake.
An image whose label is missing cannot be shown to hold the selected
revision, so the check must refuse it instead of using it.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "openhop_image_pins", ROOT / "lab/openhop_image_pins.py"
)
assert SPEC and SPEC.loader
image_pins = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(image_pins)


def refs() -> dict[str, dict[str, str]]:
    return {key: {"ref": str(index) * 40} for index, key in enumerate(image_pins.MEDRE)}


def test_a_missing_label_is_rejected(monkeypatch: pytest.MonkeyPatch):
    """The MeshCore pin label being absent is a refusal, not a pass."""
    pins = refs()
    labels = {f"io.medre.lab.pin.{key}": entry["ref"] for key, entry in pins.items()}
    del labels["io.medre.lab.pin.medre-adapter-meshcore"]

    def inspect(*command: str) -> str:
        assert command[-1] == "sha256:selected"
        return json.dumps(labels)

    monkeypatch.setattr(image_pins, "check_output", inspect)
    with pytest.raises(ValueError, match="baked medre-adapter-meshcore pin"):
        image_pins.check("sha256:selected", image_pins.MEDRE, pins)


def test_every_label_must_be_present(monkeypatch: pytest.MonkeyPatch):
    """One absent label among present ones still refuses the image."""
    pins = refs()
    labels = {f"io.medre.lab.pin.{key}": entry["ref"] for key, entry in pins.items()}

    def inspect(*command: str) -> str:
        assert command[-1] == "sha256:selected"
        return json.dumps(labels)

    monkeypatch.setattr(image_pins, "check_output", inspect)
    for key in pins:
        broken = dict(labels)
        del broken[f"io.medre.lab.pin.{key}"]
        monkeypatch.setattr(
            image_pins,
            "check_output",
            lambda *command, broken=broken: json.dumps(broken),
        )
        with pytest.raises(ValueError, match=f"baked {key} pin"):
            image_pins.check("sha256:selected", image_pins.MEDRE, pins)
