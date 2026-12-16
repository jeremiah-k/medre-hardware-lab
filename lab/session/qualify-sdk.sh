#!/usr/bin/env bash
set -euo pipefail
umask 077

# The campaign must exercise the installed wheel and the declared pytest
# selection, not imports, plugins or extra arguments from the caller's shell.
unset PYTHONPATH PYTHONHOME PYTEST_ADDOPTS PYTEST_PLUGINS PYTEST_DISABLE_PLUGIN_AUTOLOAD

# The Session SDK lane: qualify the pinned checkout's SDK-gated test suite
# with the real session-python client the pinned checkout declares. Still
# no Docker and no Session network — the SDK selection runs offline against
# the adapter's scripted fake swarm (docs/session-qualification.md).

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python="${MEDRE_SESSION_QUALIFICATION_PYTHON:-python3}"
medre_version="0.3.9"
checkout="$root/sources/medre-adapter-session"
if (($# == 0)) || [[ $1 == --help || $1 == -h ]]; then
	echo "Usage: $0 --evidence-dir DIR [--checkout DIR] [--medre-version X.Y.Z]"
	exit 0
fi

while (($#)); do
	case "$1" in
	--checkout)
		if (($# < 2)); then
			echo "$1 requires a checkout directory" >&2
			exit 2
		fi
		checkout="$2"
		shift 2
		;;
	--medre-version)
		if (($# < 2)) || [[ ! $2 =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
			echo "$1 requires a released core version" >&2
			exit 2
		fi
		medre_version="$2"
		shift 2
		;;
	--evidence-dir)
		if (($# < 2)); then
			echo "$1 requires a directory" >&2
			exit 2
		fi
		evidence="$2"
		shift 2
		;;
	*)
		echo "Unknown argument: $1" >&2
		exit 2
		;;
	esac
done

if [[ -z ${evidence:-} ]]; then
	echo "--evidence-dir is required" >&2
	exit 2
fi
if [[ -e $evidence ]]; then
	echo "$evidence exists; each qualification writes a fresh evidence directory" >&2
	exit 2
fi
mkdir -p "$evidence"
# The suite changes directory into the checkout, so the campaign paths
# must be absolute: resolve the fresh evidence directory up front.
evidence="$(cd "$evidence" && pwd -P)"

# The SDK lane qualifies exactly the lock's pinned prototype revision; the
# same pin gate as the SDK-free lane, checked again before the verdict.
adapter_ref="$("$python" "$root/lab/session/session_support.py" verify-checkout \
	"$root" "$checkout")"

# The SDK version comes from the pinned checkout's own package metadata,
# never from a lab-side copy that can drift from what the adapter declares.
sdk_requirement="$("$python" "$root/lab/session/session_support.py" declared-sdk \
	"$checkout")"

# The campaign environment is a disposable venv outside the evidence: the
# released core, the declared session-python pin, the adapter's own test
# pins, and the wheel built from the pinned checkout --no-deps, so pip
# cannot re-resolve the core or the SDK underneath the run.
campaign_dir="$(mktemp -d "${TMPDIR:-/tmp}/medre-session-sdk.XXXXXXXX")"
trap 'rm -rf -- "$campaign_dir"' EXIT
"$python" -m venv "$campaign_dir/venv"
campaign_python="$campaign_dir/venv/bin/python"
"$campaign_python" -m pip install --quiet "medre==$medre_version"
"$campaign_python" -m pip install --quiet "$sdk_requirement"
test_requirements="$("$campaign_python" "$root/lab/session/session_support.py" test-deps "$checkout")"
mapfile -t test_deps <<<"$test_requirements"
"$campaign_python" -m pip install --quiet "${test_deps[@]}"
mkdir "$evidence/dist"
"$campaign_python" -m pip wheel --no-deps --quiet --wheel-dir "$evidence/dist" \
	"$checkout" >/dev/null 2>&1
wheel="$(printf '%s\n' "$evidence"/dist/medre_adapter_session-*.whl)"
[[ -f $wheel ]] || {
	echo "the pinned checkout did not build the adapter wheel" >&2
	exit 1
}
"$campaign_python" -m pip install --quiet --no-deps "$wheel"

# The SDK is the lane's evidence class and its gate: with no session-python
# at the declared version the run records nothing this lane claims. Checked
# before the suite, and the verdict rechecks it at recording time.
"$campaign_python" "$root/lab/session/session_support.py" assert-sdk \
	"$sdk_requirement"

# The suite runs from the pinned checkout so its conftest and fake swarm
# fixtures load; the tested code is the installed wheel (provenance is
# recorded in the verdict). Offline: the fake swarm is scripted loopback
# material and the lane performs no Session network I/O.
sdk_args=(-m "sdk")
set +e
(
	cd "$checkout"
	"$campaign_python" -m pytest "${sdk_args[@]}"
) 2>&1 | tee "$evidence/qualification.log"
pipeline_status=("${PIPESTATUS[@]}")
suite_status="${pipeline_status[0]}"
if [ "${pipeline_status[1]}" -ne 0 ]; then
	echo "Qualification log capture failed; refusing a passing verdict" >&2
	suite_status=1
fi
set -e

# The verdict may claim a pinned checkout only while the tree the suite
# ran from still matches the pin: verify again before recording.
pinned=yes
if ! "$python" "$root/lab/session/session_support.py" verify-checkout \
	"$root" "$checkout" >/dev/null 2>&1; then
	pinned=no
fi

# The verdict rechecks the environment as it stands now -- the declared SDK
# version, the released core, the wheel provenance -- before recording; it
# is written even after a failed suite.
"$campaign_python" "$root/lab/session/session_support.py" write-sdk-verdict \
	--evidence-dir "$evidence" \
	--adapter-ref "$adapter_ref" \
	--medre-version "$medre_version" \
	--status "$suite_status" \
	--checkout-pinned "$pinned" \
	--wheel "$wheel" \
	--sdk-requirement "$sdk_requirement"
printf 'Evidence: %s\n' "$evidence"
[ "$suite_status" -eq 0 ]
