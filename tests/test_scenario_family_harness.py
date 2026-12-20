"""The scenario case-family harness: a case never forfeits its siblings.

A family scenario (medre-reactions' alpha/beta, the ch0/ch2 variants, ...)
must run every case to completion and record one verdict per case, with the
family verdict decided once at the end.  These tests drive the harness in
scenarios/lib/common.sh through real bash in a sandbox - no rig.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMMON_SH = ROOT / "scenarios/lib/common.sh"
FAMILY_SCENARIOS = (
    "scenario-channel-matrix.sh",
    "scenario-medre-parity.sh",
    "scenario-medre-reactions.sh",
    "scenario-normal-fanout.sh",
    "scenario-normal-parity.sh",
    "scenario-reply-correlation.sh",
)

DRIVER_PREAMBLE = """\
set -euo pipefail
source "{sandbox}/scenarios/lib/common.sh"
"""


def make_sandbox(tmp_path: Path) -> Path:
    """A minimal lab tree whose scenarios/lib is the repo's own common.sh."""
    sandbox = tmp_path / "lab-tree"
    (sandbox / "scenarios/lib").mkdir(parents=True)
    (sandbox / "lab/logs/scenarios").mkdir(parents=True)
    shutil.copy(COMMON_SH, sandbox / "scenarios/lib/common.sh")
    return sandbox


def run_family(
    sandbox: Path, bodies: str, calls: str
) -> subprocess.CompletedProcess[str]:
    """Source the repo's common.sh, define the bodies, run the family."""
    script = sandbox / "drive-family.sh"
    script.write_text(DRIVER_PREAMBLE.format(sandbox=str(sandbox)) + bodies + calls)
    return subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(sandbox),
    )


def test_first_case_failure_still_runs_and_reports_every_later_case(tmp_path):
    sandbox = make_sandbox(tmp_path)
    bodies = r"""
run_case() {
	local variant="$1"
	case "$variant" in
	alpha)
		capture out true
		SC_FAIL "[${variant}] human seed send failed" "matrix_error=timeout"
		;;
	beta)
		trap 'echo TEARDOWN-BETA-RAN' EXIT
		echo "beta body executed"
		SC_PASS "[${variant}] beta act ok"
		trap - EXIT
		;;
	esac
}
"""
    result = run_family(
        sandbox,
        bodies,
        """
sc_family_case alpha -- run_case alpha
sc_family_case beta -- run_case beta
sc_family_finish
""",
    )
    assert result.returncode == 1, result.stdout + result.stderr
    # The sibling ran to its own verdict.
    assert "beta body executed" in result.stdout
    assert "PASS: [beta] beta act ok" in result.stdout
    # The failed case is recorded with its reason; the evidence block keeps
    # its today's channel (stderr, teed into the scenario log).
    assert "FAIL: [alpha] human seed send failed" in result.stderr
    assert "matrix_error=timeout" in result.stderr
    assert "case alpha: FAIL" in result.stdout
    assert "FAIL: [alpha] human seed send failed" in result.stdout
    # The per-case tally covers every case.
    assert "--- case results ---" in result.stdout


def test_first_case_that_cannot_start_still_reports_the_rest(tmp_path):
    sandbox = make_sandbox(tmp_path)
    bodies = r"""
run_case() {
	local variant="$1"
	case "$variant" in
	alpha) SC_SKIP "sub-case needs the rig's optional room" "publish ALIAS";;
	beta) echo "beta body executed"; SC_PASS "[${variant}] beta act ok";;
	esac
}
"""
    result = run_family(
        sandbox,
        bodies,
        """
sc_family_case alpha -- run_case alpha
sc_family_case beta -- run_case beta
sc_family_finish
""",
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "beta body executed" in result.stdout
    assert "SKIP: sub-case needs the rig's optional room" in result.stdout
    assert "case alpha: NOT RUN" in result.stdout
    assert "--- case results ---" in result.stdout
    assert "NOT RUN" in result.stdout


def test_fully_passing_family_reports_exactly_as_before(tmp_path):
    sandbox = make_sandbox(tmp_path)
    bodies = r"""
run_case() {
	echo "body $1"
	SC_PASS "[${1}] act ok"
}
"""
    result = run_family(
        sandbox,
        bodies,
        """
sc_family_case alpha -- run_case alpha
sc_family_case beta -- run_case beta
sc_family_finish
""",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # No harness-added output on the happy path: only the bodies' own lines.
    assert result.stdout.splitlines() == [
        "body alpha",
        "PASS: [alpha] act ok",
        "body beta",
        "PASS: [beta] act ok",
    ]


def test_case_body_keeps_errexit_and_its_teardown_trap_fires(tmp_path):
    """A bare failing command aborts ONLY its case (verdict semantics are
    the script's own set -e semantics), and the case's EXIT teardown trap
    still fires inside the case subshell."""
    sandbox = make_sandbox(tmp_path)
    bodies = r"""
run_case() {
	local variant="$1"
	trap 'echo TEARDOWN-alpha-RAN' EXIT
	capture out true
	false
	echo "UNREACHABLE-alpha-CONTINUED"
}
"""
    result = run_family(
        sandbox,
        bodies,
        """
sc_family_case alpha -- run_case alpha
sc_family_finish
""",
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "TEARDOWN-alpha-RAN" in result.stdout
    assert "UNREACHABLE-alpha-CONTINUED" not in result.stdout
    assert "FAIL" in result.stdout
    assert "case exited 1 without a recorded verdict reason" in result.stdout


def test_family_scenarios_route_every_case_through_the_harness():
    """Every family scenario wraps its case calls and decides its verdict
    once via sc_family_finish; no bare top-level case call may remain (it
    would abort the family on its first failing case again)."""
    for name in FAMILY_SCENARIOS:
        text = (ROOT / "scenarios" / name).read_text()
        assert "sc_family_finish" in text, name
        for line in text.splitlines():
            stripped = line.lstrip()
            if stripped.startswith(("run_case ", "run_variant ")):
                # A call site (not the function definition); it must be
                # wrapped by sc_family_case on the same statement.
                assert line.startswith("\t"), name
                continue
            if stripped.startswith("sc_family_case "):
                assert "--" in stripped, name
        wrapped = text.count("sc_family_case ")
        bare = sum(
            1
            for line in text.splitlines()
            if line.startswith(("run_case ", "run_variant "))
        )
        assert bare == 0, f"{name} still calls a case directly"
        assert wrapped >= 2, f"{name} wraps no cases"


@pytest.mark.parametrize("name", FAMILY_SCENARIOS)
def test_family_scripts_still_parse(name):
    result = subprocess.run(
        ["bash", "-n", str(ROOT / "scenarios" / name)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_common_sh_still_parses():
    result = subprocess.run(
        ["bash", "-n", str(COMMON_SH)], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
