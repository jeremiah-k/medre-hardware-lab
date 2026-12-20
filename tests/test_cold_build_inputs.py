"""The committed recipe must match the recorded cold-build facts."""

from __future__ import annotations

from pathlib import Path

from medre_lab import docker

ROOT = Path(__file__).resolve().parents[1]


def test_committed_openhop_recipe_matches_the_recorded_cold_build() -> None:
    docker.check_cold_build_inputs(ROOT)
