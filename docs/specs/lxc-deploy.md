# Spec: Proxmox LXC deploy script

Status: implemented (see [Implementation notes](#implementation-notes)); untested on PVE · Target branch: `feature/lxc-deploy` → `dev`

## Goal

A single script, run as root on a Proxmox VE node, that:

1. scans the cluster for existing SuperBridge installs and offers to **upgrade** one or **deploy new**;
2. prompts for every site value (bridge, VLAN, IP, NVR, credentials) with sensible defaults;
3. produces a working, adoptable SuperBridge LXC in one run ("once and done"), including the Protect JavaScript the handshake needs, pulled from the user's own NVR;
4. writes a **sanitized** log that users can send in with bug reports.

Out of scope here: Docker, the HA add-on, bare-metal/VM installs. The in-container installer is written to be reusable by those later (see [Structure](#structure)).

## What a working install needs (from the live LXC, 2026-12-25)

| Piece | Live host today | Deploy source |
|---|---|---|
| OS | Debian 13 (trixie) LXC | `pveam` template `debian-13-standard` |
| Packages | python3, nodejs, python3-cryptography, python3-openssl, python3-nacl, python3-requests | apt inside the CT |
| Code | `/opt/superbridge/*.py` | repo `src/` |
| Units | 7 × `superbridge-*.service` | repo `deploy/` |
| TLS identity | `cert.pem`/`key.pem`, self-signed `CN=USL Gateway`, **1-year expiry (Dec 2027)** | generated at install |
| Gateway identity | MAC, advertise IP, GUID, device ID: **hardcoded** in `discovery_responder.py`, `ws_client.py`, and `/etc/default/superbridge-announce` | generated at install → `/etc/superbridge/superbridge.env` |
| Console IP | hardcoded in `superbridge-ws.service` (`192.168.1.10`) and announce env | prompted |
| Protect constants | `BRIDGE_HANDSHAKE_SALT`, `MAGIC_I`: **currently in source** | extracted from `service.js` → `protect_js.json` |
| Protect JS | `kdf/` (`kdf_cli.js`, `mod999558_wrapped.js`, `mod552818_wrapped.js`), `crypto_helper/` (`e_func.js`, `mod*_body.js`) | **extracted from the NVR's** `/usr/share/unifi-protect/app/service.js` |
| HA link | `ha_config.json` `{base_url, token}` | prompted (optional; can be set in the admin UI on :8099 later) |
| Runtime state | `state.json`, `entity_map.json`, `lora_sensors.json`, `test_sensors.json`, `ha_disabled_devices.json`, `captures/` | created by services; **preserved on upgrade** |

## Prerequisite code changes (same PR)

These must land before or with the script, or two installs on one network collide and an IP change means editing Python.

1. **Single identity/site file**: `/etc/superbridge/superbridge.env`, read by every service via `EnvironmentFile=`:
   ```
   CONSOLE_IP=        # NVR / Protect console
   GATEWAY_IP=        # this CT's IP, advertised to Protect
   GATEWAY_MAC=       # locally administered (02:…), also set as the CT's net0 hwaddr
   GUID=              # uuid4, generated once
   DEVICE_ID=         # uuid4, generated once
   CONSOLE_PORT=7442
   CONTROLLER_ID=     # console anonymous_device_id, read from the NVR
   HOSTNAME_TAG="USL Gateway"
   ANNOUNCE_INTERVAL=10
   ```
   - `discovery_responder.py`, `ws_client.py` and `announce.py` read these from the environment. The current constants become fallbacks only for local dev.
   - `superbridge-ws.service` and `superbridge-announce.service` take their args from the env file. No IP stays in a unit.
   - Audit every `src/*.py` for further identity constants (`https_responder.py`, `ws_listener.py`) as part of this change.
2. **`VERSION`** file at the repo root (start at `0.1.0`). The installer copies it to `/opt/superbridge/VERSION` and into the CT description.
3. **`lora_gateway.py` `BRIDGE_ID = str(uuid.uuid4())`** changes every restart. Confirm this is intended. If Protect ever keys on it, persist it in the env file instead.

## Structure

```
deploy/
  proxmox/superbridge-deploy.sh   # runs on the PVE node: scan, prompt, create/upgrade CT, log
  install.sh                      # runs inside the CT (any Debian 13): packages, code, units, identity, extraction, health check
  extract_protect_js.js           # node: pulls the two modules out of service.js and writes kdf/ + crypto_helper/
  *.service                       # existing units, updated for superbridge.env
```

- The user runs **one** command: `superbridge-deploy.sh`.
- It bundles `src/`, `deploy/` and `VERSION` from its own checkout into a tarball, `pct push`es it into the CT, and runs `install.sh` via `pct exec`.
- `install.sh` is internal, but keeping it separate is what lets Docker and VM installs reuse it later.
- **Distribution:** the repo is private, so for now the script runs from a checkout or tarball on the PVE node. Once public, a `curl … | bash` one-liner that fetches a tagged release tarball (see [Open questions](#open-questions)).

## Flow

### 0. Preflight (PVE node)

- Must be root on a PVE node (`pveversion` present). Requires bash 5 and `pvesh`/`pct`/`pveam`.
- Start the log ([Logging](#logging)). Record the script version, git commit if any, `pveversion -v | head -1`, node name and cluster name.
- Do **not** install packages on the hypervisor. Anything extra (sshpass, node) runs inside the CT.

### 1. Scan for existing installs

- List every CT cluster-wide: `pvesh get /cluster/resources --type vm --output-format json`, filtered to `type == lxc`.
- A CT is a SuperBridge install if:
  - **tagged** `superbridge` (every CT this script creates gets the tag), or
  - **legacy** (hand-built, like the current host): untagged, running on the **local** node, and `pct exec <id> -- test -f /opt/superbridge/lora_gateway.py` succeeds. Skip stopped untagged CTs; don't start anything to probe it.
- For each match, show: CTID, node, name, status, IP, installed version (`/opt/superbridge/VERSION`, or `legacy`).
- Menu: `[U]pgrade <CTID>` for each found install, `[N]ew deploy`, `[Q]uit`.
- An install on **another node**:
  - Upgrade runs over the cluster's root SSH (`ssh root@<node> pct …`). The bundle is copied with `scp` to `/tmp` on that node.
  - If that SSH fails, tell the user to run the script on `<node>` and stop.

### 2a. New deploy: prompts

Every prompt shows a default in brackets, and the answer is validated before moving on. Secrets are read with `read -s` and never echoed.

| Prompt | Default / source | Validation |
|---|---|---|
| CTID | `pvesh get /cluster/nextid` | free cluster-wide |
| Hostname | `superbridge` | RFC 1123 |
| Target node | local node | (v1: local node only for new deploys) |
| Rootfs storage | first `pvesm status --content rootdir` entry | listed |
| Disk / cores / RAM | 4 GB / 1 / 512 MB | integers |
| Template storage | first with `vztmpl` content | listed. If no Debian 13 template is present, `pveam update` and download it after confirming |
| **Bridge** | list from `ip -br link show type bridge`, plus SDN vnets from `pvesh get /cluster/sdn/vnets` if present | must exist |
| **VLAN tag** | none | blank or 1–4094. Not offered for SDN vnets (they carry their own tag) |
| **IP** | static recommended | `CIDR` + gateway, or `dhcp`. With DHCP, warn that Protect is told this IP and a lease change breaks the link, so a reservation is needed |
| DNS server | the PVE host's | optional |
| **Internet during install** | "the Protect network has internet, or not sure" | or "use a temporary install network", which asks for its bridge, VLAN and IP (`dhcp` default) ([below](#install-network)) |
| **NVR IP** | — | ping, then TCP 22 and 7442 reachable *from the CT* (checked after creation; on failure, offer to re-enter) |
| **NVR SSH user** | `root` | |
| **NVR SSH password** | — (hidden) | verified by a test login from the CT |
| HA URL | blank = skip | `GET /api/` returns 200 with the token |
| HA long-lived token | — (hidden) | as above |
| CT root password | random, shown once at the end | or the path to an SSH public key |

- Then show a summary of every answer, with secrets shown as `••••`, and ask for confirmation before changing anything.
- Unprivileged CT, `onboot=1`, `features: nesting=1` (the PVE default for unprivileged Debian 13; systemd in trixie needs it).
- `net0 hwaddr` is set to the generated `GATEWAY_MAC`, so ARP and the announced MAC agree. Today they differ (`be:24:11:…` vs `02:00:00:53:42:f5`) and it works, but matching them is the realistic choice.

### 2b. New deploy: execution

1. `pct create` with the answers, `--tags superbridge`, and a description of `SuperBridge <version>, deployed <date> by superbridge-deploy.sh`. Then `pct start` and wait for network: poll `pct exec … ip -4 addr` and a ping to the gateway, with a 60 s timeout.
2. If DHCP, read the leased IP. It becomes `GATEWAY_IP`.
3. Push the bundle (kept in the CT until the install ends). Check the mirror from the CT (`getent hosts deb.debian.org`, then TCP 80); if it fails, offer retry / temporary install network / abort. Run `install.sh --packages`.
4. If the CT is on the install network, move it to the Protect network (`pct stop`, `pct set --net0 <final>`, `pct start`) and wait for its IP. A static IP must come up as entered.
5. Check the NVR from the CT, then run `install.sh --new` inside the CT.
   - Pass the answers through an env file that is pushed to `/root/.superbridge-install.env` (mode 600) and deleted on exit, **not** on the command line, so secrets never appear in `ps`, the shell trace or the log.
6. `install.sh --new`:
   1. `apt-get install -y python3 nodejs openssl python3-cryptography python3-openssl python3-nacl python3-requests sshpass openssh-client iproute2 ca-certificates`.
   2. Copy the code to `/opt/superbridge/`, the units to `/etc/systemd/system/`, and write `VERSION`.
   3. Generate the identity: `GATEWAY_MAC` (02:xx random), `GATEWAY_GUID` (uuid4) and `DEVICE_ID`. Write `/etc/superbridge/superbridge.env` (mode 644, no secrets).
   4. Generate the TLS cert: `openssl req -x509 -newkey rsa:2048 -nodes -subj "/CN=USL Gateway" -days 3650`. That's 10 years rather than the current 1, so nobody hits a silent expiry.
   5. **Extract the Protect JS** ([below](#protect-javascript-extraction)).
   6. If HA answers were given, write `ha_config.json` (mode 600).
   7. `systemctl daemon-reload && systemctl enable --now superbridge-*`.
   8. Run the health check ([below](#health-check)).
7. Print the result:
   - CT ID and IP;
   - the admin UI URL `http://<ip>:8099`;
   - "In Protect → Devices, adopt **USL Gateway**";
   - the CT root password if it was generated;
   - the log path;
   - the network paths SuperBridge needs ([below](#network-requirements)).

### 3. Upgrade

1. Read the installed version. Show `installed → new`, and warn on a downgrade.
2. **Snapshot** with `pct snapshot <id> pre-superbridge-<version, dots as _>-<YYYYmmddHHMM>` when the storage supports it. Otherwise, after warning, back up to `/opt/superbridge/backups/<ts>.tar.gz` (everything except `captures/` and `backups/`).
3. Push the bundle. If `install.sh --missing-packages` lists anything, install it first (`--packages`), using the mirror check and, if chosen, the install network ([below](#install-network)); the CT is moved back before `--upgrade`. Then run `install.sh --upgrade`:
   - replaces `*.py`, the units and `VERSION`;
   - **never touches** the identity, cert/key, `ha_config.json`, `state.json`, `entity_map.json`, `lora_sensors.json`, `test_sensors.json`, `ha_disabled_devices.json`, `captures/`, `kdf/` or `crypto_helper/`.
4. **Legacy migration**: when there is no `/etc/superbridge/superbridge.env`, build it from:
   - `/etc/default/superbridge-announce`, if present;
   - otherwise the constants in the installed `discovery_responder.py` and `ws_client.py` (MAC, IP, GUID) and the console IP in the installed `superbridge-ws.service`.

   Show the migrated values and ask for confirmation. Preserving the identity is what keeps Protect's adoption and every adopted sensor intact.
5. Protect JS:
   - re-extract automatically if `kdf/` or `crypto_helper/` is missing or fails its self-test;
   - otherwise ask "Re-extract from NVR? [y/N]", which needs the NVR password.
6. `systemctl daemon-reload`, restart every unit, then run the health check.
7. If the health check fails, offer a **rollback** (`pct rollback` to the snapshot, or restore the tarball). Show the failing check either way.
8. After a successful upgrade, keep the snapshot and tell the user how to delete it.
9. Remove the hand-deploy leftovers (`*.bak-*`, `bak/`) only after confirmation.

## Install network

Many sites block the internet from the Protect VLAN. Install needs the Debian mirrors for `apt`, and that is what the install network is for. At runtime, only the firmware catalogue that sensor updates rely on needs the internet ([below](#sensor-firmware-updates)), and an upgrade can refresh it through the same install network.

- The CT is created with its final MAC on the install network (bridge/VLAN/IP of the user's choice), packages are installed, then `net0` is replaced with the Protect network's and the CT restarted. Nothing but `net0` changes.
- With the direct path ("has internet, or not sure"), a failed mirror check offers retry (after fixing firewall/DNS), a temporary install network, or abort. Choosing the install network there needs no restart of the prompts.
- Upgrades use the same hop only when new packages are needed, and warn that the gateway drops off Protect for a minute or two.
- On failure while on the install network: a new deploy that keeps the CT prints the `pct set --net0` command that restores it; an upgrade moves it back automatically before offering the rollback.

## Network requirements

Printed at the end of every deploy and upgrade:

| From → to | Ports | When |
|---|---|---|
| CT → NVR | TCP 7442, UDP 10001 | always |
| CT → NVR | TCP 22 | when the Protect JS is (re-)extracted |
| NVR → CT | TCP 443, 8381, 8571, UDP 10001 | always (same VLAN: nothing to do) |
| CT → Home Assistant | the HA URL's port | if HA is configured |
| admin → CT | TCP 8099 | admin UI |
| CT → internet | HTTP to Debian mirrors | install, and upgrades that add packages |
| CT → `fw-update.ui.com` | HTTPS | firmware catalogue refresh; optional (the upgrade can hop to the install network) |

### Sensor firmware updates

An OTA never states its version. After a transfer completes, `lora_gateway` matches the image md5 against Ubiquiti's firmware update service (FUS). The NVR can't help: Protect's Integration API has no firmware fields for sensors (checked on Protect 7.4.119), and the private API refuses an API key.

**Firmware catalogue.** `/opt/superbridge/fw_catalog.json` maps md5 to `{product, version}` for every USL product, taken from FUS `firmware-latest` (release channel). `src/fw_catalog.py` owns it:

- `refresh`: fetch every product, merge into the file (entries are never dropped), and write it atomically. If any fetch fails, the file is left untouched.
- `version_for(image, product)`: the local catalogue first, then a live FUS query, whose hit is added to the catalogue.
- Gateway start: for each sensor, the newest captured image (written only after a COMPLETED transfer) is looked up in the catalogue. If that version is newer than the sensor's `fw_version`, the sensor is updated. A sensor stuck in Protect's re-push loop is therefore fixed by refreshing the catalogue and restarting, with no further push. (Unverified: when Protect re-reads the version. It does on reconnect, and the restart reconnects.)

**Who refreshes it:**

- `install.sh --refresh-catalog` runs `fw_catalog.py refresh` from the bundle. `--new` and `--upgrade` also try it when `fw-update.ui.com:443` answers within 4 s, and carry on without it if it doesn't.
- The deploy script, on a new deploy, refreshes while still on the install network, before moving to the Protect network.
- The deploy script, on an upgrade, checks `fw-update.ui.com:443` from the CT. If it's unreachable, it offers to refresh via the temporary install network (the same hop as for packages, with the gateway off Protect for a minute or two), or to skip. The hop covers packages and the catalogue in one trip: move, packages if needed, catalogue, move back, then install.
- Running the upgrade with the same version is the supported "refresh the catalogue" action. It's what the user does whenever Protect shows a sensor update.

**User guidance (closing notes, README):** either allow HTTPS to `fw-update.ui.com` permanently, or run the deploy script's upgrade before updating sensors in Protect (or afterwards, if Protect already pushed). A sensor release newer than the catalogue is pushed in a loop until the catalogue is refreshed.

## Protect JavaScript extraction

The handshake calls two webpack modules from Protect's `service.js` as Node oracles. They are copied from the user's own install and never leave their network.

- **Where:** inside the CT, never on the PVE host.
  - `sshpass -e` uses the `SSHPASS` env var, so the password is not in argv.
  - `StrictHostKeyChecking=accept-new`. Log the NVR host-key fingerprint (it is not secret).
- **What:** `scp` `/usr/share/unifi-protect/app/service.js` (≈12 MB) to `/tmp` in the CT. Also record the Protect version via `dpkg-query -W unifi-protect` over the same SSH.
- **How:** `node extract_protect_js.js /tmp/service.js /opt/superbridge`.
  - **Locate.** Modules are method-shorthand entries in the bundle, e.g. `,999558(e,t){"use strict";…`.
    - Try the known IDs first (`999558` for the KDF and `552818` for its helper, as of Protect 7.4.119).
    - If they're absent, because IDs change between Protect builds, fall back to the anchor: find `getLogger)("devices.bridges")`, then take the `r(NNNNNN)` requires immediately before it: `l=…(r(999558)),g=r(564403),f=o(r(552818)),h=(0,p.getLogger)("devices.bridges")`.
  - **Cut.** Find the module's end without a JS parser dependency: from the start offset, walk each subsequent `}`. The first slice that compiles with `new vm.Script("({" + slice + "})")` is the module (compiled only, never run).
  - **Write** the same files the live host uses: `kdf/kdf_cli.js`, `kdf/mod999558_wrapped.js`, `kdf/mod552818_wrapped.js`, `crypto_helper/e_func.js` and `crypto_helper/mod*_body.js`.
    - The wrapper and CLI templates live in `extract_protect_js.js`. They are our code and contain no Ubiquiti code.
    - The file names keep the module IDs the code expects, whatever the real IDs were. The real IDs go in `/opt/superbridge/protect_js.json` with the Protect version and the `service.js` sha256.
  - **Self-test.** `kdf_cli.js` must return a 32-byte key for a fixed input, and `e_func.js` must return output of the expected length.
- **Cleanup:** delete `/tmp/service.js` in an `EXIT` trap, success or failure.
- On failure, stop with a clear message, the Protect version and the step that failed. The install is useless without these files.

## Health check

All of these must pass within 60 s of start. Each one logs ✓ or ✗.

- All 7 `superbridge-*` units are `active`.
- Listening: TCP 443, 8381, 8571 and 8099; TCP 127.0.0.1:8572; UDP 10001.
- `superbridge-ws` has an established TCP connection to `CONSOLE_IP:7442`.
- The Protect JS self-test passes.
- If HA was configured, `GET <base_url>/api/` returns 200.

On a new deploy, failing the WS check alone is a warning, not a failure: the CT is fine and Protect may just not be reachable yet.

## Logging

- **Where:** on the PVE node, `/var/log/superbridge-deploy/<YYYYmmdd-HHMMSS>-<ctid>.log`, mode 600. Its path is printed at the start and the end.
- **What:** every prompt and answer (secrets masked), every command run and its exit code, the stdout/stderr of `pct` and `install.sh` (streamed back), the health-check results, and the timestamps of each phase.
- **Header:** script version and commit; PVE version; node; mode (new/upgrade); template; Protect version; CT config (`pct config`, secrets masked).
- **Sanitizing.** Every secret the script handles goes into a `SECRETS` array the moment it is read: NVR password, HA token, CT root password. Everything bound for the log passes through a filter.
  - The filter replaces each secret value with `<redacted:name>`.
  - It also catches generic patterns: `Authorization: Bearer …`, JWT-shaped strings (`eyJ…\.…\.…`) and `-----BEGIN … KEY-----` blocks.
  - Secrets never appear on a command line. They travel by env file or stdin, so the bash trace never contains them.
  - **Kept:** private IPs, MACs, hostnames, CTIDs. They're what makes a bug report useful, and the user can read the log before sending it.
- On any failure (an `ERR` trap), log the failing command, line number and exit code. Print "Deploy failed. Send `<log path>` with your bug report".
  - On a **new** deploy, offer to destroy the half-built CT.
  - On an **upgrade**, offer the rollback.

## Idempotency and re-runs

- Every step checks before it acts: template already present, CT already exists, packages already installed, identity already generated (never regenerated).
- If a new deploy dies partway and the user keeps the CT, re-running the script finds it (it's tagged) and offers **Upgrade**, which completes the install.
- `install.sh` refuses `--new` when `/etc/superbridge/superbridge.env` exists.

## Testing

- `shellcheck` on both scripts.
- `extract_protect_js.js`: run against the NVR's real `service.js`. The output must be byte-identical (after wrapping) to the live host's `kdf/` and `crypto_helper/`. Also run it against a copy with the IDs renamed, to exercise the anchor fallback.
- Fresh deploy on the cluster into a test VLAN. Adopt in Protect and confirm the test sensors come up.
- Upgrade of the current hand-built CT (192.168.1.20, legacy path).
  - It must keep adoption and every adopted sensor: Protect shows no re-adopt and no sensor offline beyond the restart.
  - Take a manual `pct snapshot` before the first run.
- Failure paths: wrong NVR password, unreachable NVR, killed mid-install then re-run, failed health check → rollback.
- Log review: grep the log of every test run for each secret value used. There must be zero hits.

## Decisions (2026-12-25)

1. **Distribution.** The repo stays private until the owner decides otherwise, so the script runs from a checkout on the PVE node. A public `curl … | bash` path comes later.
2. **MAC.** New deploys set `net0 hwaddr = GATEWAY_MAC`. The legacy upgrade **leaves the existing CT's hwaddr alone**: changing an adopted gateway's MAC is risk with no proven benefit. Revisit if Protect ever objects to the mismatch.
3. **Cert on upgrade.** Untested, so the upgrade keeps the existing cert. New deploys get 10 years. A separate, deliberate test will decide whether an adopted gateway can have its cert rotated.
4. **No Ubiquiti-derived content in the repo.** `BRIDGE_HANDSHAKE_SALT` (`bridge_handshake.py`) and `MAGIC_I` (`ws_listener.py`) are extracted from `service.js` at install time along with the JS. They are written to `/opt/superbridge/protect_js.json`, and the code reads them from there. Both are already in git history, so the history must be rewritten before the repo goes public.

## Implementation notes

Where the build differs from the plan above, the build wins:

- **Env names.** `GUID` (not `GATEWAY_GUID`); `DEVICE_ID` is a uuid4. `CONTROLLER_ID` and `CONSOLE_PORT` were added. Legacy installs used different IDs per service, so `<PREFIX>_DEVICE_ID` / `<PREFIX>_GUID` overrides exist (`ANNOUNCE`, `DISCOVERY`, `WS`, `HTTPS`); the migration writes them, new deploys don't. `src/sb_config.py` loads all of this.
- **Wrappers are tracked.** `src/kdf/kdf_cli.js` and `src/crypto_helper/e_func.js` are our code and live in the repo. `extract_protect_js.js` writes only the `mod*.js` module bodies and `protect_js.json` (salt, magic, real module IDs, Protect version, `service.js` sha256). `.gitignore` covers all three.
- **Locate order.** The `devices.bridges` anchor is tried first; the known IDs (`999558`, `552818`) are the fallback.
- **Legacy upgrade needs the NVR password.** The live host has no `protect_js.json`, so its first upgrade must extract. The deploy script forces re-extraction whenever `protect_js.json` is missing.
- **Root password** goes in through `chpasswd` on stdin after the CT starts, never `pct create --password`. A generated password is printed to the terminal only, never to the log.
- **install.sh exit codes:** 0 ok, 1 error, 10 health failed, 11 only the console link is missing (a warning on new deploys). Health is reported through a `HEALTH_RC` variable so `set -e` and the ERR trap don't treat a failed check as a crash.
- **install.sh modes:** `--new`, `--upgrade`, `--migrate-preview` (prints the env it would write, changes nothing), `--health`, `--packages` (apt only; `apt-get update` fails on any unreachable source, with an error naming the internet requirement), `--missing-packages` (lists what `--packages` would install).
- **Log sanitizer** is a perl filter on a dedicated fd that re-reads the secrets file whenever it changes (`name<TAB>value` lines, written the moment each secret is read), and keeps its last list if the file disappears during cleanup.
- **Scan** reads its CT list on fd 6 and runs `pct exec` with `</dev/null`, so probes can't swallow the menu's input.

### Verified so far

- shellcheck clean on both scripts.
- Extractor output byte-identical to the live host's modules (Protect 7.4.119); anchor path works with renamed IDs.
- `install.sh --migrate-preview` on the live CT reproduces its identity exactly.
- `install.sh --new` then `--upgrade` in a Debian 13 container with systemd and the NVR stubbed: packages, code, extraction, self-test, env, cert, `ha_config.json` (600), refusal of a second `--new`, and no secret in the output.
- Sanitizer redacts listed secrets, Bearer headers, JWTs and PEM keys, and keeps IPs and MACs.
- `install.sh --packages` in Debian 13 with `--network none` (clean failure naming the cause) and with network (installs, then "already installed").
- Network hop with a stubbed `pct`: mirror check fails on the Protect net, `stop → set → start` onto the install net with the same hwaddr, check passes, and the final `net0` is restored byte-for-byte.
- Fresh deploy on a real PVE 9 node (2026-12-25): built on a temporary install network, moved to a Protect VLAN without internet, adopted in Protect. HA on another VLAN needed the CT → HA firewall rule, as the closing notes say. Adopts with a single `DEVICE_ID`/`GUID` for every service.
- Legacy upgrade of CT 135 (192.168.1.20): identity migrated unchanged, Protect JS re-extracted (anchor path), missing `sshpass` installed, snapshot taken, every health check passed, leftovers removed.

### Not yet verified

- `superbridge-deploy.sh` upgrade paths on a real node (remote-node upgrade, rollback, upgrade with the install-network hop).
