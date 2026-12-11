# Lane status

Which lane qualifies what, at which pins, with which recorded execution,
and what it does not prove. Each row is sourced from the lane's own
qualification page; those pages own the details and the evidence
contracts.

**Execution records.** `lab/up.sh` writes one entry per lane in
`lab/state/BRINGUP.json` — when the lane last came up, with which flags,
at which source and image pins, on which host. The record is gitignored
lab state: a normal bring-up leaves the checkout clean, and entries
persist across lane switches, so the file answers per lane on the host.
The committed [`lab/BRINGUP.json`](../lab/BRINGUP.json) is the empty
schema fixture the record follows. `lab/VERSION` (gitignored) keeps the
host-side sections with the runtime details and evidence paths of the last
bring-up; the lane record names the firmware, image and deb values that
bring-up ran on.

**Pins.** Pins are named only in their authorities: `sources.lock.json`
for the checkouts each rig builds from, the `FROM` line of each wrapper
Dockerfile for image bases, and the lane's entry in
`lab/state/BRINGUP.json` for what it actually ran on. This page does not
duplicate pin values.

| Lane                      | Bring-up                                       | Qualifies                                                                                                                                                                               | Pins named in                                                                                                                                  | Execution record                                                                         |
| ------------------------- | ---------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| `base`                    | `lab/up.sh` (default)                          | The two-MMRelay interop rig and the compose scenario suite over it                                                                                                                      | lock keys `mmrelay`, `medre`, `medre-adapter-matrix`, `medre-adapter-meshtastic`; `lab/meshtasticd/Dockerfile`, `lab/synapse/Dockerfile`       | lane `base` in `lab/state/BRINGUP.json`                                                  |
| `stress`                  | `lab/up.sh --with-medre`                       | The MEDRE bridge profile on the shared mesh: dual envelopes, dual radio sends, loop diagnosis                                                                                           | as `base`                                                                                                                                      | lane `stress` in `lab/state/BRINGUP.json`                                                |
| `normal`                  | `lab/up.sh --normal`                           | The loop-free star: both relays on Alpha/Beta, `medre-normal` on its own MeshC with an LXMF loopback leg, bridge rooms as the only shared surface                                       | as `base` plus `medre-adapter-lxmf`                                                                                                            | lane `normal` in `lab/state/BRINGUP.json`                                                |
| `openhop`                 | `lab/up.sh --openhop`                          | The MEDRE ⇄ openHop protocol link, hardware-free: companion TCP 5000, the meshcore adapter, the MeshC sim node                                                                          | the five openHop lock keys (`medre-openhop`, `medre-adapter-meshcore`, `medre-adapter-meshtastic-openhop`, `openhop-core`, `openhop-repeater`) | lane `openhop` in `lab/state/BRINGUP.json`                                               |
| `openhop-radio`           | `lab/up.sh --openhop-radio`                    | A real MeshCore packet crossing between two independent repeaters over the lab's virtual radio relay                                                                                    | the five openHop lock keys                                                                                                                     | lane `openhop-radio` in `lab/state/BRINGUP.json`                                         |
| `openhop-bridge`          | `lab/openhop-bridge/bridge_up.sh`              | MEDRE bridging real MeshCore traffic in both directions between the openHop radio overlay and the MeshC sim mesh, each bridged message reaching the client once                         | the five openHop lock keys                                                                                                                     | the `openhop_bridge` section of `lab/VERSION`; evidence under `lab/logs/openhop-bridge/` |
| `websocket`               | `lab/up.sh --websocket`                        | The PhoneAPI WebSocket transport wiring: the webserver-enabled node, the 4001 eviction/recovery contract, the lab-CA `wss://` front, reconnect endurance                                | `lab/meshtasticd/Dockerfile` (alpha channel; the exact base and firmware are recorded per bring-up)                                            | lane `websocket` in `lab/state/BRINGUP.json`                                             |
| `session`                 | `lab/up.sh --session`                          | The SOGS lane: the pinned PySOGS reference server offline and unprivileged, a seeded qualification room, a blinded health/poll probe                                                    | lock key `session-pysogs`; the `lab/session/Dockerfile` base digest; the oxen deb closure is recorded per bring-up                             | lane `session` in `lab/state/BRINGUP.json`                                               |
| Session adapter prototype | `lab/session/qualify.sh`                       | The `medre-adapter-session` prototype's SDK-free behavior against a scripted fake swarm, against a released core                                                                        | lock key `medre-adapter-session`; the core version is a campaign parameter                                                                     | the campaign verdict under `.local/campaigns/session/`                                   |
| Chat services             | `lab/chat-services/qualify.sh`                 | Installed Discord, Telegram and IRC adapter wheels against released MEDRE and the Matrix adapter: local Synapse routes, pinned Hikari/aiogram clients, a real pydle counterpart for IRC | candidate wheels and the Synapse/ergo digests are campaign parameters (`docs/chat-service-qualification.md`)                                   | the campaign's evidence directory                                                        |
| Native services           | exact checkouts under `sources/qualification/` | Native transport qualification from independently selected core/provider source pairs (chatmail, SimpleX Chat)                                                                          | the campaign's `targets.json` and the provider's own harness                                                                                   | the campaign evidence directory                                                          |

## What each lane does not prove

- Every Docker lane runs on simulated meshnets: a software or local
  handoff result is not RF delivery proof, and a skipped scenario is not
  qualification evidence (`lab/README.md`, scenarios carry explicit
  PASS/FAIL/SKIP verdicts).
- `stress` shares AlphaLab and BetaLab with the MMRelay relays; running
  the MEDRE relay alongside scenario throughput is the documented loop
  hazard (`lab/README.md`). It is a diagnosis rig, not a loop-free
  deployment shape.
- `normal` proves the star on simulated meshes: the LXMF leg is loopback
  Reticulum inside the `medre-normal` container and MeshC is a simulated
  meshnet.
- `openhop` has no radio at all: `radio_type: null` makes the repeater's
  NullRadio raise on send, so there is no radio delivery to prove. The
  qualified openHop core/repeater revisions are fork pins, not upstream
  merges (`docs/openhop-qualification.md`).
- `openhop-radio` is NOT evidence of physical RF delivery, range, airtime
  behaviour on real hardware, or regulatory compliance, and NOT evidence
  of a MEDRE delivery: its clients are the pinned SDK, and the MEDRE
  bridge route is not wired in this profile
  (`docs/openhop-radio-qualification.md`).
- `openhop-bridge`'s counters are regression counters on a virtual
  medium, not a crash-recovery proof: the openHop companion protocol has
  no application-level acknowledgement of durable admission
  (`docs/openhop-bridge-qualification.md`).
- `websocket` proves the transport wiring in Docker over the sim radio;
  it does not prove RF behaviour, Matrix relay bridging or any physical
  radio — the ws node is dedicated and no relay connects to it. A build
  without the WebSocket PhoneAPI route produces SKIPs naming the firmware
  requirement (`docs/websocket-qualification.md`).
- `session` hosts an offline, loopback-published reference server; it is
  not a run against the live Session network. The oxen deb closure
  floats and is recorded at each bring-up while the pinned application
  source shadows it (`docs/sogs-qualification.md`).
- The Session adapter prototype lane proves only SDK-free adapter
  behavior: nothing about the pinned session-python client, real Session
  network delivery, key material or multi-device behavior, and it is not
  a release qualification (`docs/session-qualification.md`).
- Chat-service campaigns qualify installed wheels against local,
  fixture-modeled provider sides with synthetic credentials (IRC's
  pydle counterpart excepted); no external bot account participates
  (`docs/chat-service-qualification.md`).
- Native-service campaigns stay inside their selected source pairs: a
  successful local campaign does not publish packages, advance
  capabilities or authorize a tag, and Docker interop or hardware
  results do not qualify these transports
  (`docs/service-qualification.md`).
