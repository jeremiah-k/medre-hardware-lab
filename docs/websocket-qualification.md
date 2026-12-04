# WebSocket PhoneAPI qualifier (hardware-free)

**Status:** profile and scenarios committed; the meshtasticd base tracks
the alpha firmware channel (`meshtastic/meshtasticd:alpha`), whose
builds contain the WebSocket PhoneAPI. Delivery, eviction and soak
behavior were verified against a locally pulled build of that channel.
The named SKIP remains a safety net: on any firmware build without the
route the scenarios SKIP naming the firmware requirement, and a SKIP
never reads as a pass.

It is **opt-in** and **standalone**: the default lab rig and its `base` /
`medre` / `normal` profiles keep their topology and suite, and the
websocket rig shares no service, network or node with any of them.

---

## 1. What this profile is

Four services on the private `mesh-ws` compose network (profile
`websocket`):

| Service               | Image                              | Role                                                                                                                                                               |
| --------------------- | ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `meshtasticd-ws`      | `medre-lab/meshtasticd-lab:latest` | The qualification node. Its config (`lab/config/meshtasticd-ws.yaml`) enables the Webserver section, which carries the PhoneAPI WebSocket endpoint (`/api/v1/ws`). |
| `meshtasticd-ws-peer` | `medre-lab/meshtasticd-lab:latest` | The injection/witness surface on the same sim meshnet (factory default channel). No relay ever connects.                                                           |
| `ws-tls-front`        | `medre-lab/ws-tls-front:latest`    | LAB-OWNED TLS terminator (`lab/websocket/tls_front.py`): ends TLS with the lab's self-signed CA and splices plaintext to the node.                                 |
| `ws-probe`            | `medre-lab/lab-tools:latest`       | ONE-SHOT qualification client (`scenarios/lib/ws_client.py`), run via `compose run`.                                                                               |

Nothing in the profile publishes a host port. The TCP API (4403), the
plain PhoneAPI (4404), the front (8443) and the firmware TLS listener
(9443) live only inside the private network — a stray client would
evict or occupy the radio's single WebSocket slot.

## 2. The listener facts (measured, not assumed)

Determined with a bounded container bring-up plus a binary string scan
of the builds in question, cross-checked against the firmware source
after the fact:

- **The PhoneAPI WebSocket listener is OFF by default.** meshtasticd
  serves the TCP StreamAPI on 4403 and starts no webserver unless the
  config has a `Webserver:` section: the construction gate reads
  `webserverport != -1`, and `-1` is the sentinel set only when the
  section is absent. `/proc/net/tcp` in a running node confirms a
  single 4403 listener without the section.
- **Keys** (`Webserver:` section of `meshtasticd` config.yaml, parsed in
  `PortduinoGlue.cpp`):
  - `Port` — the section's presence starts the webserver thread; `0`
    means the default TLS port 9443 with an auto-generated self-signed
    pair at `/etc/meshtasticd/ssl/`. The lab sets `Port: 0` only so the
    thread starts (on a tmpfs; that listener is never consumed — the
    wss:// surface is the lab-CA front).
  - `HTTPPort` — the plain HTTP/WebSocket instance the TLS front
    terminates into. Bound to loopback unless `HTTPBindAll: true`; the
    lab sets both (4404, all interfaces inside the container network).
  - `RootPath`, `SSLCert`, `SSLKey` — web root and TLS material paths
    (unused by the lab; the front owns TLS termination).
- **The route itself needs a firmware build containing the WebSocket
  PhoneAPI** (meshtastic/firmware PR #12413 for meshtasticd, merged
  2026-11-24; PR #12412 for ESP32). The lab base is the upstream alpha
  channel, `meshtastic/meshtasticd:alpha` (currently `2.8.3.65961e2`,
  published 2026-11-30), whose binary contains the `/api/v1/ws` literal.
  The upstream `latest` tag that earlier digest pins resolved to froze
  at `2.7.26.54e0d8d` (built `2026-06-29T17:28:44Z`): it has the
  Webserver keys but NOT the route — with a live webserver it answers
  `/api/v1/fromradio/0` (HTTP 200) while `/api/v1/ws` returns HTTP 404,
  and its binary contains no `/api/v1/ws` literal;
  `Webserver.HTTPPort`/`HTTPBindAll` are likewise absent from that
  build, so it serves no plain listener. Any firmware build without the
  route is reported as a SKIP naming the firmware requirement, never as
  a pass.
- **Close code 4001 is the firmware's "replaced" signal**
  (`WS_CLOSE_REPLACED` in `PiWebSocketAPI.cpp`), matching the
  single-client endpoint contract the eviction scenario tests.
- The `2.7.26.54e0d8d` build cannot auto-generate its TLS pair under
  uid 1000; a `Webserver:` config on it yields a TLS framework that
  starts but fails handshakes. On any build the lab never consumes the
  firmware TLS listener: it mounts a tmpfs over `/etc/meshtasticd/ssl`
  so the firmware's auto-generated pair stays unprivileged and
  ephemeral.

**Reproducibility under a floating base:** the alpha tag moves with the
firmware channel, so each bring-up can land on a different build.
`lab/up.sh` records the declared base, the running firmware version
(`meshtasticd -V`) and the local image id in `lab/VERSION` at every
bring-up, and its fallback digest line holds the last stable build that
passed the mesh probe (`2.7.26.54e0d8d`) for a temporarily pinned run.
Renovate is disabled for this image (see `renovate.json`) so the
floating tag cannot be converted back into a digest pin. The profile's
config keys were validated against a locally pulled daily
(`2.8.4.fd54d15`); the alpha build is verified to contain the route
literal, and a full profile bring-up on it remains an operator step
(see section 3).

## 3. Transport dependency

`scenarios/lib/ws_client.py` needs mtjk's `WebSocketInterface` and the
`websockets` library. mtjk ships the transport in 2.7.11.post15, where
`websockets` is a **base dependency** — no extra exists, and none may be
referenced here (a contract test greps for extras). Two independent
blockers stood between the committed profile and a passing suite, and
the firmware one is removed: the meshtasticd base tracks the alpha
channel, which carries the route. The mtjk pin is the blocker that
keeps the scenarios from passing:

- `lab/tools/Dockerfile` pins `mtjk==2.7.11.post14`, which has no
  `meshtastic.websocket_interface`, so `check-transport` exits 2 and
  every scenario SKIPs with the pin-bump hint until the pin moves to
  2.7.11.post15 (published on PyPI, with `websockets` as a base
  dependency) and the lab-tools image is rebuilt;
- `scenarios/config.env`'s ws defaults, the compose profile and the
  certificate generator are all usable (the probe runs stdlib-only).

## 4. Certificate material

`lab/websocket/gen-certs.sh` (idempotent, `--force` to regenerate)
writes a self-signed CA and a front certificate into the gitignored
`lab/state/websocket/` tree:

- `ca.pem` — the trust anchor the wss:// client verifies against
  (basicConstraints and keyUsage present: a strict Python context
  refuses an anchor without them);
- `server.pem` / `server.key` — the front's pair; the SAN carries
  `DNS:ws-tls-front` (the name the scenarios verify), plus
  `DNS:meshtasticd-ws`, `DNS:localhost` and `127.0.0.1`.

Certificates expire after 30 days; the generator replaces expired
material in place. The material is private state and never enters git
or an image.

## 5. TLS front

`ws-tls-front` is a protocol-blind asyncio splice (`lab/websocket/
tls_front.py`): it terminates TLS with the lab pair and forwards bytes
to `meshtasticd-ws:4404`. It never originates WebSocket frames, so it
cannot take or release the radio's slot. Splices have a bounded idle
timeout; the front fails closed when the certificate pair is missing.

## 6. Scenarios

Run against an up rig:

```sh
lab/up.sh --websocket
lab/run-scenarios.sh websocket-roundtrip websocket-4001-reconnect websocket-soak
lab/down.sh
```

- **websocket-roundtrip** — a send on the WebSocket session is sniffed
  on the peer node's fromRadio stream, and a peer injection arrives on
  the same session, over `wss://` (CA-verified) and over `ws://`
  (direct); packet ids tie the sniffed packet to the transmitted one.
- **websocket-4001-reconnect** — a transient raw `websockets` client
  takes the slot; the displaced mtjk client records the 4001 replaced
  close; the transient yields; the explicit `connect()` reopens; a
  peer-sniffed recovery send proves the slot returned.
- **websocket-soak** — bounded rounds (`WS_SOAK_ROUNDS`, default 6)
  hold the session through idle intervals (`WS_SOAK_INTERVAL`, 10s),
  round-trip per round, and stage the eviction cycle every
  `WS_SOAK_EVERY` (3) rounds under a hard `WS_SOAK_DEADLINE` (300s).

Each scenario SKIPs (exit 2, neutral) with the exact missing rig
capability: profile down, certificate material absent, firmware without
the route, or an mtjk without the transport.

## 7. Evidence boundary

A passing suite proves WebSocket-transport delivery through a
meshtasticd PhoneAPI endpoint, the 4001 eviction/recovery contract, and
bounded reconnect/keepalive endurance — in Docker, over the sim radio,
through the lab-CA TLS front. It does not prove RF behavior, Matrix
relay bridging, or any physical radio; the ws node is dedicated and no
relay is connected to it.
