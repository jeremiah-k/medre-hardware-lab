# Session prototype qualification

Use these lanes to qualify the Session adapter prototype's SDK-free and
SDK-gated behavior against a released MEDRE core. The Session adapter is a
text-only prototype for allowlisted peers and configured signed Communities
and is still under review; the lab treats both lanes as prototype
qualifications, not release qualifications: they record no release metadata
and the adapter is not registered in core by the lab.

Both lanes run the pinned checkout's own test suite in an isolated campaign
environment, offline against the adapter's scripted fake swarm — synthetic,
shape-valid Session identities that are never used to contact the Session
network — so the lanes perform no Session network I/O. The SDK-free lane
(`lab/session/qualify.sh`) additionally needs no Docker and installs no
session-python; the SDK lane (`lab/session/qualify-sdk.sh`) installs the
adapter's declared session-python client and runs the suite's `sdk`
selection.

## The pinned source

`sources.lock.json` pins `medre-adapter-session` to the exact prototype
revision both lanes qualify; the pin moves only with a requalification
round. `medre-lab sources fetch` materializes and verifies the checkout
under `sources/medre-adapter-session`.

## Prepare and run

The campaign environment is a private, disposable venv: the released
core from the package index, the adapter's own `test` extra read from
the pinned checkout, and the wheel built from that checkout with
`--no-deps` so no session-python arrives. The runner refuses to start
when the SDK is importable — a run with the SDK present would be the
SDK lane, which is not what this lane records.

```sh
uv run --no-sync medre-lab sources fetch
CAMPAIGN="$PWD/.local/campaigns/session"
install -d -m 700 "$CAMPAIGN"
lab/session/qualify.sh --evidence-dir "$CAMPAIGN/sdkfree-1"
```

Pass `--checkout DIR` to qualify a checkout at another path and
`--medre-version X.Y.Z` to select the released core the prototype must
work against; the default is released core 0.3.9. Use a fresh evidence
directory per run; the runner refuses an existing one. The runners clear inherited
Python import-path and pytest selection/plugin overrides before creating the
campaign, so those shell settings cannot silently substitute source code or
change the selected suite. Dependency metadata read failures stop setup.

## Read the result

A passing run prints the evidence directory and exits zero. The verdict
records the qualification name (`session_sdk_free_prototype`), the
pinned adapter revision, the core version, the installed package
versions, the wheel's SHA-256 with the installed distribution's own
direct-url hash proving the tested bytes are the built bytes, the
runner digests, and the per-check facts:

- `pinned_checkout` — the checkout matched the lock's pin with a clean
  tree (no modified, untracked, or ignored Python files) before the
  suite and again before the verdict.
- `sdk_free_environment` — the campaign environment has no
  importable session-python before and after the suite.
- `released_core_version` — the installed MEDRE distribution matches the
  requested release.
- `wheel_provenance` — the installed distribution hashes to the built
  wheel.
- `offline_test_suite` — the `-m "not sdk"` selection passed from the
  pinned checkout.

Require a zero exit code, a `pass` verdict with every check true, and
the `qualification.log`. Keep the evidence private like every campaign
directory; it names lab and adapter revisions, not operator identity
material.

## The SDK lane

`lab/session/qualify-sdk.sh` qualifies the same pinned checkout's `sdk`
selection with the real pinned client. The lane reads the exact
session-python requirement from the pinned checkout's package metadata —
it carries no SDK version of its own — and installs it beside the
released core and the adapter's test stack in an isolated temporary
virtual environment that is removed when the run ends. The wheel is
still built from the pinned checkout with `--no-deps` and installed, so
pip cannot re-resolve the core or the SDK underneath the run.

```sh
lab/session/qualify-sdk.sh --evidence-dir "$CAMPAIGN/sdk-1"
```

The runner refuses to start when session-python is missing or at any
other version than the adapter declares: a run at an undeclared version
is not evidence about the adapter. The suite runs from the pinned
checkout so its conftest and fake swarm fixtures load; the tested code
is the installed wheel.

## Read the SDK result

A passing run prints the evidence directory and exits zero, exactly like
the SDK-free lane. The verdict records the qualification name
(`session_sdk_prototype`), the lane, the declared requirement, the
pinned adapter revision, the core version, the installed package
versions (session-python included), the wheel's SHA-256 with the
installed distribution's own direct-url hash, the runner digests, and
the per-check facts:

- `pinned_checkout` — the checkout matched the lock's pin with a clean
  tree before the suite and again before the verdict.
- `sdk_environment` — session-python is installed at exactly the
  adapter's declared version, checked before the suite and again at
  verdict time.
- `released_core_version` — the installed MEDRE distribution matches the
  requested release.
- `wheel_provenance` — the installed distribution hashes to the built
  wheel.
- `offline_test_suite` — the `-m "sdk"` selection passed from the pinned
  checkout.

Require a zero exit code, a `pass` verdict with every check true, and
the `qualification.log`. Keep the evidence private like every campaign
directory; it names lab and adapter revisions, not operator identity
material, and holds no key material — the fake swarm's identities are
synthetic.

## What these lanes do not prove

The SDK-free lane proves adapter behavior that needs no SDK: config
shape, renderer text handling, event admission, registration and
lifecycle against the fake swarm. The SDK lane adds the SDK-gated
admission paths: the pinned session-python client exercised offline
against the same fake swarm. Neither lane proves real Session network
delivery, real key material, or multi-device behavior, and neither is a
release qualification: both run against synthetic identities on loopback
with no real keys, and the Session network is never contacted. Live
network evidence waits for the adapter's own release rounds and a lab
requalification.
