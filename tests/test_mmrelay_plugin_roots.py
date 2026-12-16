"""Both relay images must seed all plugin parents before dropping privilege."""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("recipe", ["Dockerfile", "Dockerfile-declared"])
def test_runtime_preowns_plugin_roots(recipe):
    text = (ROOT / "lab" / "mmrelay" / recipe).read_text(encoding="utf-8")
    commands = text.replace("\\\n", " ").splitlines()
    prepare = next(
        line for line in commands if line.startswith("RUN mkdir -p /app /data /config")
    )
    for name in ("custom", "community", "core"):
        assert f"/data/plugins/{name}" in prepare.split()
    assert "chown -R mmrelay:mmrelay /app /data" in prepare
    assert commands.index(prepare) < commands.index("USER 1000:1000")


def test_compose_mounts_echo_observed_under_its_plugin_directory():
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    target = "target: /data/plugins/custom/echo_observed/echo_observed.py"
    assert text.count(target) == 2
    assert "target: /data/plugins/custom/echo_observed.py" not in text
