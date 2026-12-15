# Session prototype qualification

Use this lane to qualify the Session adapter prototype's SDK-free
behavior against a released MEDRE core. The Session adapter is a
text-only prototype for allowlisted peers and configured signed Communities
and is still under review; the lab treats it as a prototype qualification, not a release
qualification: the lane records no release metadata and the adapter is
not registered in core by the lab.

The lane runs the pinned checkout's own test suite in an isolated
campaign environment. The suite's non-SDK selection drives the real
transport bound to the adapter's scripted fake swarm — synthetic,
shape-valid Session identities that are never used to contact the
Session network — so the lane performs no Session network I/O and needs
no Docker. The pinned SDK lane (`session-python==1.0.5`) is a different
evidence class and stays with the adapter's own CI until a
requalification round.

## The pinned source

`sources.lock.json` pins `medre-adapter-session` to the exact prototype
revision the lane qualifies; the pin moves only with a requalification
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
work against; the default is released core 0.3.9. Use a
fresh evidence directory per run; the runner refuses an existing one.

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

## What this lane does not prove

The SDK-free lane proves adapter behavior that needs no SDK: config
shape, renderer text handling, event admission, registration and
lifecycle against the fake swarm. It proves nothing about the pinned
session-python client, real Session network delivery, key material, or
multi-device behavior, and it is not a release qualification. Live or
SDK-inclusive Session evidence waits for the adapter's own release
rounds and a lab requalification.
