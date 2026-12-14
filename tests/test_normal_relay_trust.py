"""Keep the normal bridge envelope trust scoped to the isolated relay peers."""

from pathlib import Path

import yaml


def test_normal_profile_trusts_only_configured_relay_accounts():
    config_dir = Path(__file__).resolve().parents[1] / "lab" / "config"
    normal = yaml.safe_load(
        (config_dir / "medre-normal.yaml").read_text(encoding="utf-8")
    )
    matrix = normal["adapters"]["matrix"]["medre"]
    relays = [
        yaml.safe_load(
            (config_dir / f"mmrelay-{peer}.yaml").read_text(encoding="utf-8")
        )["matrix"]
        for peer in ("a", "b")
    ]
    expected = [relay["bot_user_id"] for relay in relays]
    assert expected == ["@relay-a:lab.test", "@relay-b:lab.test"]
    assert matrix["trusted_relays"] == expected
    assert matrix["user_id"] not in expected
    assert relays[0]["trusted_relays"] == [expected[1]]
    assert relays[1]["trusted_relays"] == [expected[0]]
