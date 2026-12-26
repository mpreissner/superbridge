# Spec: Container packaging (Docker, then maybe an HA add-on)

Status: draft · Target branch: `feature/container-packaging` → `dev`

## Goal

Ship SuperBridge as one Docker image that runs on any Linux Docker host (a Proxmox LXC with Docker, a VM, a Synology NAS), with:

1. **its own IP on the LAN** (macvlan by default), so it never competes with the host for Protect's fixed ports;
2. **all state in one volume** (`/data`), so an upgrade means pulling a newer image;
3. **first-start setup** that does what `install.sh --new` does today: identity, TLS cert, and the Protect JS pulled from the user's own console;
4. **no Ubiquiti code in the image**, ever. The Protect JS is pulled into `/data` at runtime, the same rule as the LXC install.

The Proxmox LXC deploy (`deploy/proxmox/superbridge-deploy.sh` + `install.sh`) stays the main path and keeps working unchanged for existing installs.

Phase 2, an HA add-on, is a **decision after phase 1** (see [Phase 2](#phase-2-ha-add-on-decide-after-phase-1)).

## Why not host networking by default

Protect connects to fixed ports on the gateway IP, and Protect picks those ports, not us:

| Port | Proto | Who connects | What |
|---|---|---|---|
| 443 | TCP | Protect | device API, adoption (`https_responder.py`) |
| 8381 | TCP | Protect | bridge-v2 WebSocket (`ws_listener.py`) |
| 8571 | TCP | Protect | ucp4 LoRa bridge (`lora_gateway.py`) |
| 8080 | TCP | Protect | chime API, adoption (`chime.py`) |
| 10001 | UDP | Protect | discovery replies (`discovery_responder.py`) |
| 8097 | TCP | HA speakers | siren audio (`siren.py`) |
| 8098 | TCP | HA speakers | chime ringtones (`chime.py`) |
| 8099 | TCP | user | admin UI (`admin_server.py`) |
| 127.0.0.1:8572 | TCP | internal | control API |
| console:7442 | TCP out | us | avclient WS (`ws_client.py`) |
| console:<Protect discovery port> | UDP out | us | unicast announce while unadopted (`discovery_responder.py`) |

On a shared host, 443, 8080 and 10001 collide with reverse proxies, the UniFi Network application, and other things. With macvlan the container has its own IP and MAC, so none of that matters, and it looks like a real gateway on the wire.

## Networking modes (user's choice in compose)

The image doesn't care which mode it runs in. At start it reads its own address (the source IP towards `CONSOLE_IP`) and MAC (that interface) unless `GATEWAY_IP` is set. The MAC is written once at first start and kept.

1. **macvlan (documented default).** Own IP and MAC. Compose declares the network itself (`driver: macvlan`, `driver_opts.parent`, `ipam` subnet/gateway, a fixed `ipv4_address`), so no `docker network create` and no SSH is needed. This is what makes Synology Container Manager work: its UI can't create a macvlan network, but its *Project* (compose) feature can.
2. **ipvlan L2 (fallback).** Own IP, host's MAC. For Wi-Fi hosts and switches with port security that allow one MAC per port. Same compose shape, `driver: ipvlan`, `ipvlan_mode: l2`.
3. **host.** For hosts where every port above is free.

### The macvlan host-isolation gotcha

A macvlan container can't talk to its own Docker host, and the host can't talk to it. That matters when HA runs on the same host, because SuperBridge has to reach HA's API and websocket. Compose fix: attach the container to a normal bridge network as well, and set the HA URL to the host's address on that bridge (`http://host.docker.internal:8123` via `extra_hosts: ["host.docker.internal:host-gateway"]`). The compose examples ship in two forms: HA elsewhere (macvlan only) and HA on this host (macvlan + bridge).

When the container has two networks, the default route must leave through macvlan so the announce and console connection use the macvlan IP. Compose `gw_priority` (Docker ≥ 28) handles that. For older Docker, the entrypoint checks that the source IP towards `CONSOLE_IP` is on the macvlan interface and fails loudly if not.

### Startup port check (every mode)

Before starting the services, the launcher binds every listening port once. If any bind fails it exits non-zero, naming the port and what usually holds it (443: reverse proxy; 8080/10001: UniFi Network application). It never half-starts.

## Cross-VLAN

A likely Docker setup is SuperBridge on a different VLAN from the console, and the test runs that way.

**How Protect finds devices (verified on the test setup).** Protect keeps one long-lived UDP socket bound to the console's own IP on a random port (in `ss -ulpn` on the console, the `unifi-protect` socket on `<console IP>:<port>`; it changes when Protect restarts). Once a minute it broadcasts a discovery scan from that socket and accepts replies on it **from any source**. Broadcasts don't cross VLANs, and nothing in Protect listens on UDP 10001 for unsolicited announces: the old `announce.py`, which sent to `CONSOLE_IP:10001`, never worked across VLANs. The once-a-second probes come from `uos-discovery-client` on a new port each time and can't be targeted.

A discovery reply sent unicast from SuperBridge to that socket is accepted: a test sender on another VLAN made the gateway show up in Protect, and Protect started adoption by connecting to the gateway's IP on 443. Keystone (a virtual AI Key) uses the same trick (`discovery_controller_port`).

**Change:**

- `announce.py` and its unit are removed. `install.sh --upgrade` disables and deletes them.
- `discovery_responder.py` gets an announcer thread. While the gateway isn't adopted, or the chime is enabled and not adopted, it sends `build_response` and `build_chime_response` packets from its port-10001 socket to `CONSOLE_IP:<Protect's port>` every 5 s.
- The port comes from `ANNOUNCE_PORT`: `auto` (default) learns it over SSH (`ss -Hulpn` on the console, re-learned every 2 min so a Protect restart is followed); a number is used as given; `off` disables the announcer.
- `auto` needs the NVR password at runtime, which only the container keeps (`NVR_SSH_PASSWORD` or `NVR_SSH_PASSWORD_FILE`). An LXC install deletes it after setup, so there the announcer stays idle unless `ANNOUNCE_PORT` is set. Same-VLAN installs don't need it: broadcast replies work as before.
- Fallback, not built: if UDP from SuperBridge to the console is blocked, send the same packet from the console itself over SSH. Only TCP would then need to be open.

**Other cross-VLAN needs:**

- **HA speakers** fetch siren audio and ringtones from `GATEWAY_IP:8097/8098`, so the HA host must be able to reach the SuperBridge VLAN.
- **The firewall** must allow console → SuperBridge on 443, 8381, 8571, 8080 TCP, and SuperBridge → console on 7442 TCP, UDP to Protect's discovery port (any high port; it changes on restart) and 22 TCP. The README lists these as rules.

## Code changes

### 1. One data directory

Today paths are hardcoded to `/opt/superbridge` in ~10 modules. Add to `sb_config.py`:

```python
DATA_DIR = os.environ.get("SUPERBRIDGE_DATA", "/opt/superbridge")
def data_path(*p): return os.path.join(DATA_DIR, *p)
```

and replace every hardcoded `/opt/superbridge/...` in `src/` with `sb_config.data_path(...)`. The LXC layout is unchanged (the default is the same path). In the image `SUPERBRIDGE_DATA=/data`. The env file follows: `SUPERBRIDGE_ENV` defaults to `/etc/superbridge/superbridge.env` (LXC). The image sets it to `/data/superbridge.env`.

Protect JS: `kdf/` and `crypto_helper/` already sit under the data dir in the LXC (code and state share `/opt/superbridge` there). In the image, first start copies our two wrappers (`kdf_cli.js`, `e_func.js`) from `/app` into `/data/kdf/` and `/data/crypto_helper/` next to the extracted modules, so `require('./mod…')` and `__dirname` keep working with no wrapper changes. `ws_listener.py`'s `E_FUNC_DIR` and the kdf call use `data_path()`.

`protect_js.json` → `data_path("protect_js.json")` (already overridable by `SUPERBRIDGE_PROTECT_JS`).

### 2. Launcher instead of systemd (`src/launcher.py`)

A small supervisor, stdlib only:

- runs the port check, then the 8 services as child processes, same argv as the units (`https_responder.py 443`, `ws_listener.py 8381`, `ws_client.py $CONSOLE_IP $CONSOLE_PORT`, ...), with the env file loaded into the environment;
- prefixes each child's output with its name (`[lora] ...`) on stdout, so `docker logs` shows everything;
- restarts a child that exits, with backoff (1 s doubling to 30 s, reset after 60 s up), like `Restart=always`;
- on SIGTERM, forwards it to all children, waits 10 s, then kills.

The systemd units stay for the LXC. The launcher is only the container's PID 1 work (run under `tini` in the image, so zombies are reaped).

### 3. First start (`deploy/container/entrypoint.sh`)

Reuses `install.sh` functions where they fit. To make that possible, `install.sh` gets its paths from the environment (`APP`, `ETC`/`ENV_FILE`, answers file) with today's values as defaults, and gains a `--container-init` mode:

1. If `/data/superbridge.env` exists → existing identity, go to step 5.
2. Needs `CONSOLE_IP`, `NVR_SSH_USER` (default root), `NVR_SSH_PASSWORD` from the environment (compose `environment:` or an `env_file`; Docker secrets file `NVR_SSH_PASSWORD_FILE` also accepted). Missing → exit with a clear message.
3. Pull and extract the Protect JS (same `extract_protect_js` as today, output to `/data`), and read the console's `anonymous_device_id`.
4. Write the identity (`new_identity`, to `/data/superbridge.env`), generate the cert into `/data`, write `ha_config.json` if `HA_URL`/`HA_TOKEN` are given.
5. Every start: copy the wrappers into `/data`, then run `js_selftest`. If it fails, or the console's Protect version differs from the one recorded in `protect_js.json`, re-extract (needs the SSH password; if absent, log a warning and carry on with the old JS when the self-test passes, exit if it doesn't).
6. Refresh the firmware catalogue if `fw-update.ui.com` answers (optional, as today).
7. `exec launcher.py`.

The SSH password is read from the environment only, never written to `/data` or logged. After setup it can be removed from compose. It's only needed again when Protect updates the handshake JS.

**Identity is pinned by `/data`.** `GATEWAY_MAC` is written at first start from the macvlan interface. Compose should set a fixed `mac_address`, so a recreated container keeps the MAC Protect adopted, and the README says why.

### 4. Image (`Dockerfile`)

- Base `debian:trixie-slim` (same Debian as the LXC, so the same package set and Node version): `python3 nodejs openssl python3-cryptography python3-openssl python3-nacl python3-requests sshpass openssh-client iproute2 ca-certificates tini`.
- Code to `/app` (`src/*.py`, the two JS wrappers, `deploy/extract_protect_js.js`, `deploy/install.sh`, `deploy/container/*`, `VERSION`).
- `VOLUME /data`, `ENV SUPERBRIDGE_DATA=/data SUPERBRIDGE_ENV=/data/superbridge.env`, `ENTRYPOINT ["tini","--","/app/entrypoint.sh"]`.
- Runs as root inside the container (binds 443; macvlan gives it its own netns, so this doesn't touch the host). Non-root with `CAP_NET_BIND_SERVICE` is a possible later hardening.
- `HEALTHCHECK`: the same listening-port and console-connection checks as `install.sh --health`, via a small `healthcheck.py`.
- A `.dockerignore` keeps `captures/`, `vendor/`, `*.pem`, `service.js`, `src/kdf/mod*.js`, `src/crypto_helper/mod*.js` and `protect_js.json` out of the build context, on top of `.gitignore`.

### 5. Build and publish

Now: a workflow on pull requests and pushes to `dev` builds the image for `linux/amd64` and `linux/arm64` without pushing, and runs the forbidden-file check. Later, when the repo is public: GitHub Actions on tags `v*` (and manual dispatch): buildx for `linux/amd64` and `linux/arm64`, push to `ghcr.io/mpreissner/superbridge:<version>` and `:latest`. A CI step lists the image's files and fails if any `mod*.js`, `service.js`, `protect_js.json` or `*.pem` is present. No publishing happens until the repo is public and you say so. Until then, test builds are local (`docker build` on the test host).

### 6. Compose examples (`deploy/container/`)

- `compose.macvlan.yml`: HA elsewhere.
- `compose.macvlan-ha-local.yml`: macvlan + bridge, HA on the same host.
- `compose.host.yml`.
- `superbridge.env.example`: `CONSOLE_IP`, `NVR_SSH_USER`, `NVR_SSH_PASSWORD` (or `NVR_SSH_PASSWORD_FILE`), optional `HA_URL`, `HA_TOKEN`, `ANNOUNCE_PORT`, `GATEWAY_IP`.

Each compose file pins `ipv4_address` and `mac_address`, mounts `./data:/data`, sets `restart: unless-stopped`. The image runs `tini` as PID 1, so `init: true` isn't needed.

### 7. Docs

README gets a "Docker" section: the modes, the firewall rules, the same-host HA gotcha, Synology steps (Container Manager → Project → paste compose), and what to keep (`/data`). Docker Desktop on Mac/Windows is listed as unsupported.

## Out of scope

- Migrating an existing LXC install into Docker. Possible later (copy `/opt/superbridge` + env file into `/data`), but not needed for v1.
- Ingress, Supervisor API, add-on options (phase 2).
- Non-root image.

## Phase 2: HA add-on (decide after phase 1)

The Supervisor gives add-ons host networking or its internal bridge with port mapping, nothing else. Port mapping can't work (fixed ports on the gateway IP, broadcast discovery), so an add-on means host networking. Plain HA OS doesn't bind any of our ports, but common add-ons do (NGINX SSL proxy on 443, UniFi Network application on 8080/10001). If we build it: same image, `host_network: true`, an options form for console IP and SSH login, the Supervisor token in place of a long-lived HA token, the startup port check, and a clear label that it isn't for hosts running UniFi Network or a 443 proxy. Ingress would be a follow-up after that.

## Test plan (phase 1)

Test host: a new Debian LXC with Docker on Proxmox, on **a different VLAN** from the console, with open routing between them. A second run on a Synology on the same VLAN.

0. Test LXC: `features: nesting=1,keyctl=1` for Docker. If the Proxmox firewall is on for its NIC, turn off the MAC filter (`macfilter=0`), or the macvlan container's MAC is dropped.
1. Build the image on the test LXC. Check the image holds no Ubiquiti files.
2. macvlan, HA elsewhere: first start pulls the JS, writes identity, port check passes, all 7 services up (`docker logs`). A fresh identity, so it doesn't clash with the existing LXC installs.
3. **Cross-VLAN adoption:** the gateway shows up in Protect and adopts. Then the usual checks: a mapped HA sensor reports, a sensor firmware update completes, siren plays and stops, chime enabled → **shows up across VLANs**, adopts, test tone plays on an HA speaker.
4. Restart and recreate the container (`docker compose down && up`): same identity, stays adopted, no re-pull of the JS.
5. Port check: start a second copy in host mode on a host using 443 → exits with the named port.
6. Synology: Container Manager → Project with `compose.macvlan.yml`, no SSH. Same checks as 2–4 (remove the first test gateway from Protect first, or give it its own identity).
7. LXC path regression: `install.sh --upgrade` on the dev LXC after the path refactor; everything still works.
