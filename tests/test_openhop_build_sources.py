"""Prove the staged build contexts and labels come from the same commits."""

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {
    "openhop-core": "OPENHOP_CORE",
    "openhop-repeater": "OPENHOP_REPEATER",
    "medre-openhop": "MEDRE_OPENHOP",
    "medre-adapter-meshcore": "MEDRE_MESHCORE",
    "medre-adapter-meshtastic-openhop": "MEDRE_MESHTASTIC_OPENHOP",
}


def test_openhop_build_reads_the_exported_commit_for_every_context(tmp_path):
    repo = tmp_path / "source with spaces"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    content = repo / "payload"
    content.write_text("committed")
    subprocess.run(["git", "-C", str(repo), "add", "payload"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "source",
        ],
        check=True,
    )
    ref = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    (tmp_path / "sources.lock.json").write_text(
        json.dumps({key: {"ref": ref} for key in SOURCES})
    )
    subprocess.run(
        [
            "bash",
            "-c",
            """
set -euo pipefail
source "$1"
LAB_ROOT="$2"
source_checkout="$3"
wanted_ref="$4"
shift 4
for prefix in "$@"; do
    export "${prefix}_SRC=${source_checkout}"
done
openhop_select_sources
printf 'changed' >"${source_checkout}/payload"
verify_build() {
    for prefix in "$@"; do
        source_var="${prefix}_SRC"
        ref_var="${prefix}_REF"
        [[ ${!ref_var} == "$wanted_ref" ]]
        [[ $(cat "${!source_var}/payload") == committed ]]
    done
}
openhop_build verify_build "$@"
[[ $OPENHOP_CORE_SRC == "$source_checkout" ]]
""",
            "test-openhop-build",
            str(ROOT / "lab/openhop/sources.sh"),
            str(tmp_path),
            str(repo),
            ref,
            *SOURCES.values(),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
