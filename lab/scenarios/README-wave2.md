# Wave-2 matrix scenarios (typing + native edit chain + native delete refusal)

Staging area for the 0.3.11 wave-2 qualification scenarios that ride the
EXISTING matrix leg (medre `31cdb5bf`, medre-adapter-matrix `acd3125d`, the
pins in `sources.lock.json`) — no new fake, no new adapter, no wall-clock
fixtures. Files here are staged for the integration lane: the runner
(`lab/run-scenarios.sh`) resolves registered ids at
`<repo-root>/scenarios/scenario-<id>.sh`, so registration is a zero-edit
move plus the `ALL_SCENARIOS` entries (the scripts source the suite lib by
root-walk and run unchanged from either location).

## Scenarios

| id (`ALL_SCENARIOS` name) | script | asserts | rig APIs read |
|---|---|---|---|
| `matrix-typing` | `scenario-matrix-typing.sh` | Typing relay: `m.typing` reaches Synapse for the right room (`#lab-bridge-ch2`) and the right user (`@medre:lab.test`, the relay identity — never alice's mxid), the source room never lists the bot (no self-echo), and the indicator stops when the 30s snapshot lease ends. Transient by design: zero durable-evidence reads. | Synapse client-server: `PUT /_matrix/client/v3/rooms/{room}/typing/{user}` (act, as alice), `GET /_matrix/client/v3/sync` room-scoped ephemeral (observation, as alice). Gate reads the generated `lab/state/config/medre-normal.yaml` for a `forward_typing` route. |
| `matrix-native-edit` | `scenario-matrix-native-edit.sh` | Edit chain: edit 1 arrives as a canonical `message.edited` (m.new_content body, exactly one edit relation, zero outbound native refs — designed capability skip); a SECOND edit of the same event stores its own `message.edited` row with body B2 and one relation, and Synapse's latest-edit aggregation (`unsigned."m.relations"."replace"` on the seed, MSC2676) moves to edit 2 exactly once — replaces again, not duplicates. Room stays clean; MeshC silent across two armed windows. | `mx_user.py send` (seed), `mx_probe.py edit` (acts), `mx_events.py fetch` (`GET /event/{id}` for the aggregation), `mx_events.py scan` (room cleanliness), `medre_maps.py events-for-native` (canonical state), `radio.py listen` (MeshC absence windows). |
| `matrix-native-delete` | `scenario-matrix-native-delete.sh` | Delete: a redaction arrives as a canonical `message.deleted` of the right event (reason-only payload — body suppressed per core #506, one delete relation, zero outbound refs); a delete of an ABSENT target takes the refusal path — Synapse rejects the redaction (nonzero exit), no canonical row for the phantom id, room clean, wire silent (seed's known precondition re-air excluded by packet id). | `mx_user.py send` (seed), `mx_probe.py redact` (acts), `mx_events.py scan`, `medre_maps.py events-for-native`, `radio.py listen`. |

All bounded waits are stated in the scripts (`TYPING_*` defaults, the suite
`MATRIX_WAIT_SECONDS`/`RADIO_WAIT_SECONDS`/`SNIFF_WAIT_SECONDS` contract)
and polled via the suite's `wait_until` (2s cadence) — no sleeps inside
acts, no wall-clock-dependent fixtures (markers are `SC_UID`-unique).

## Wiring the integration lane must do

1. **`matrix-native-edit` / `matrix-native-delete`: nothing.** The edit and
   delete paths are the existing matrix leg exactly as the r26/r2 probes
   prove it at the held pins.
2. **`matrix-typing` needs one route in `lab/config/medre-normal.yaml`**
   (the committed template ships this exact block, in the typing_only
   same-adapter form; the scenario SKIPs only when the generated runtime
   config lacks it):

   ```yaml
   routes:
     typing-bridge:
       source_adapters: ["medre"]
       dest_adapters: ["medre"]
       directionality: source_to_dest
       source_room: "__ROOM_BRIDGE__"
       dest_channel: "__ROOM_BRIDGE_CH2__"
       forward_typing: true
       typing_only: true
   ```

   Constraint (core `runtime/builder.py`): EVERY `forward_typing` route's
   source AND target adapters must be native typing-sender ports — in this
   rig only the matrix adapter is one, so radio-c/lxmf0 on such a route
   fail runtime startup. Same-adapter legality: the route parses only with
   `typing_only: true` (core `routes.py`: it must carry `forward_typing`,
   name DISTINCT source and destination rooms, and reject `context_map`;
   a same-adapter content route is still refused at parse).
   The relayed lease is the snapshot default
   `MAX_TYPING_SECONDS` = 30s (core `contracts/typing.py`); the adapter
   sends the relay identity (`@medre:lab.test`), never the human's mxid.

## Registration + run (integration lane)

```sh
# zero-edit relocation into the runner's directory (scripts work unchanged)
git mv lab/scenarios/scenario-matrix-typing.sh        scenarios/scenario-matrix-typing.sh
git mv lab/scenarios/scenario-matrix-native-edit.sh   scenarios/scenario-matrix-native-edit.sh
git mv lab/scenarios/scenario-matrix-native-delete.sh scenarios/scenario-matrix-native-delete.sh
# then add to ALL_SCENARIOS in lab/run-scenarios.sh:
#   matrix-typing
#   matrix-native-edit
#   matrix-native-delete
# run (rig already up; the runner never manages containers):
lab/run-scenarios.sh matrix-typing matrix-native-edit matrix-native-delete
```

## Verification status (honest)

These scenarios are **UNRUN** — written against the rig's contract without
a rig: a qualification lane owns the running rig and no second rig was
brought up. Verified statically (no rig, no docker state touched):

- `bash -n` on all three scripts (syntax).
- Dry gate walk with a stubbed `docker` (lab-tools "not running" → the
  suite's neutral SKIP path, exit 2): proves the scripts parse, load
  config, and fail closed at the rig gate instead of half-running.
- Static surface check: every helper/endpoint referenced exists in the
  suite (`mx_user.py` `token|send`, `mx_probe.py` `edit|redact`,
  `mx_events.py` `fetch|scan`, `medre_maps.py` `events-for-native`,
  `radio.py listen --expect-text`) and the raw REST surfaces
  (`/typing/{room}/{user}` PUT, `/sync` GET, `/event/{id}` GET, `/send`
  PUT, `/redact` PUT) are client-server API v3 endpoints Synapse serves.

Live acceptance against a real rig stays pending until the integration
lane runs the command above; a green run there is the acceptance evidence,
and any FAIL must be triaged against the r26/r2 probe baseline first.
