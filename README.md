# SuperBridge

A virtual UniFi SuperLink Gateway that UniFi Protect can adopt, presenting
Home Assistant entities as SuperLink sensors, sirens and a chime.

Status: working against UniFi Protect on one home setup. Expect rough edges,
and expect a Protect update to break it now and then. SuperBridge is not
affiliated with or endorsed by Ubiquiti; it contains no Ubiquiti code or
firmware.

## Virtual devices

| Protect device | Home Assistant sources |
|---|---|
| USL-Entry-US (entry sensor) | door/window contacts, covers (garage doors), tamper, battery |
| USL-Motion-US | motion sensors |
| USL-Environmental-US | leak sensors, temperature, humidity, illuminance |
| USL-Smoke-US | smoke and CO sensors |
| USL-Siren-US | HA sirens or switches, media players for the sound (per-speaker volume), lights for the strobe |
| USL-GlassBreak-US | glass break sensors, plus motion and tamper |
| UniFi Chime | media players that play Protect's ringtones, custom ones included |

Map entities to devices in the admin UI (`http://<container>:8099`, or
**SuperBridge** in the HA sidebar for the add-on), then adopt the devices in
Protect.

## Install

Pick one:

| Method | For | Section |
|---|---|---|
| Home Assistant add-on | Home Assistant OS or Supervised | [Install (Home Assistant add-on)](#install-home-assistant-add-on) |
| Proxmox LXC | a Proxmox VE node | [Deploy (Proxmox LXC)](#deploy-proxmox-lxc) |
| Docker | any other Linux Docker host, Synology | [Deploy (Docker)](#deploy-docker) |

Every method needs SSH enabled in UniFi OS: on first start SuperBridge copies
the parts of Protect's code it needs from your console, since none of it ships
here. All three give the gateway its own identity, so run only one per console.

The add-on and Docker use prebuilt images from GitHub's container registry;
the Proxmox LXC runs a deploy script from a release download (see
[Deploy (Proxmox LXC)](#deploy-proxmox-lxc)).

**Chime only:** untick *Enabled* on the admin SuperLink page and only the
chime is offered to Protect. The gateway's services (`https`, `ws-listener`,
`lora`, `ws`) then don't run, and ports 443, 8097, 8381, 8571 and 8572
aren't needed.

- [Protocol notes](docs/protocol.md)
- [Gateway capture runbook](docs/runbooks/gateway-capture.md): run it **before** plugging in a new gateway
- `tools/discovery_probe.py`: UniFi discovery probe (Python standard library only)

## Services

`src/*.py` is copied to `/opt/superbridge/`, and `deploy/*.service` to
`/etc/systemd/system/`:

| Unit | Runs | Role |
|---|---|---|
| `superbridge-discovery` | `discovery_responder.py` | UniFi discovery replies (UDP 10001), plus unicast announces to the console while unadopted |
| `superbridge-https` | `https_responder.py 443` | device HTTPS API used during adoption |
| `superbridge-ws` | `ws_client.py` | persistent link to Protect (7442) |
| `superbridge-lora` | `lora_gateway.py` | ucp4 LoRa bridge server (8571), HA-linked sensors, control API on 127.0.0.1:8572 |
| `superbridge-admin` | `admin_server.py` | admin web UI: HA entities to SuperBridge devices |
| `superbridge-ws-listener` | `ws_listener.py 8381` | bridge-v2 RPC listener (TLS 8381) |
| `superbridge-chime` | `chime.py` | virtual UniFi Chime (own MAC, adoption on 8080, ringtones served on 8098) |

The gateway dials out to the console on 7442; nothing listens on 7442 locally.

Every unit reads the site identity (console IP, gateway IP/MAC, device ID,
GUID) from `/etc/superbridge/superbridge.env`; see `deploy/superbridge.env.example`.

**Not in this repo:** the handshake needs two webpack modules from Protect's
`service.js`, plus two constants from it. `install.sh` copies `service.js` from
your own NVR at install time and writes `/opt/superbridge/kdf/mod*.js`,
`/opt/superbridge/crypto_helper/mod*.js` and `/opt/superbridge/protect_js.json`.
They must never be committed. `kdf/kdf_cli.js` and `crypto_helper/e_func.js`
are our own wrappers and are tracked.

## Install (Home Assistant add-on)

The add-on runs SuperBridge on the HA host itself and connects to HA through
the Supervisor, so there's no URL or token to enter.

1. Settings → Add-ons → Add-on Store → ⋮ → **Repositories**, and add
   `https://github.com/mpreissner/superbridge#main` (`#main` follows
   releases; without it you get the development branch).
2. Install **SuperBridge** from the store. It pulls a prebuilt image for
   amd64 or aarch64.
3. Set `console_ip` and the console SSH login, start it, and open
   **SuperBridge** in the sidebar.

Updates show up in the store like any other add-on. To run unreleased code
instead, `ha-addon/build.sh /addons/superbridge` assembles a local add-on that
builds on the HA machine; see the [add-on docs](ha-addon/superbridge/DOCS.md).

The add-on shares the HA host's IP. It listens on offset ports and redirects
only the console's traffic from Protect's fixed ports to them, so it doesn't
collide with a reverse proxy or Music Assistant. If the console is on another
VLAN, the firewall must let the console reach the HA host on TCP 443, 8381,
8571, 8080 and UDP 10001. Details, ports and limits:
[add-on docs](ha-addon/superbridge/DOCS.md).

## Deploy (Proxmox LXC)

On a Proxmox VE node, as root, download the latest release and run the
deploy script (Proxmox has no git, so this uses `curl` and `tar`):

```sh
mkdir -p /root/superbridge && cd /root/superbridge
tag=$(curl -fsSL https://api.github.com/repos/mpreissner/superbridge/releases/latest | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p')
curl -fsSL "https://github.com/mpreissner/superbridge/archive/refs/tags/$tag.tar.gz" | tar xz --strip-components=1
deploy/proxmox/superbridge-deploy.sh
```

If you have git, `git clone -b main https://github.com/mpreissner/superbridge.git`
works too. Later, run `/root/superbridge/deploy/proxmox/superbridge-deploy.sh`
again to upgrade; it fetches newer releases itself (below).

The script:

1. Scans the cluster for existing SuperBridge containers (tagged `superbridge`,
   or hand-built ones on this node) and offers to upgrade one or deploy new.
2. For a new deploy, asks for the CT settings (bridge, VLAN, IP), the NVR IP and
   SSH login, and optionally a Home Assistant URL and token. Nothing changes
   until you confirm the summary.
   If the Protect VLAN has no internet, choose a temporary install network: the
   container is built there, then moved to the Protect VLAN.
3. Creates a Debian 13 container, then runs `deploy/install.sh` inside it. That
   installs packages, pulls the Protect JavaScript from your NVR over SSH,
   generates the gateway identity and TLS cert, starts the services and runs a
   health check.
4. Ends with the container IP, the admin UI (`http://<ip>:8099`) and the next
   step: in Protect → Devices, adopt **USL Gateway**.

Upgrades snapshot the container first (or tar a backup when the storage can't
snapshot), keep the identity, cert, HA link, sensor state and Protect JS, and
offer a rollback if the health check fails.

At start the script checks GitHub for a newer release and offers to fetch it
and restart itself. A release download is replaced by the new release, and the
old folder is kept next to it as `superbridge-<old version>-bak`; a clean git
checkout switches to the new release tag. A checkout with local changes, or
one on a node without git, only gets a notice. The upgrade list marks
containers running an older version. Set `SB_SKIP_UPDATE_CHECK=1` to skip
the check (for example on a node without internet).

**Logs** go to `/var/log/superbridge-deploy/<timestamp>-<ctid>.log` on the node
(mode 600). Passwords and tokens are redacted; IPs, MACs and CT IDs are kept.
Read it, then send it with any bug report.

**Internet** is needed while packages install (Debian mirrors) and to refresh
the sensor firmware catalogue (see below). The script checks it from the
container first and, if it is blocked, offers to retry, to use a temporary
install network, or to abort. At the end it lists the firewall paths SuperBridge
needs: container → NVR TCP 7442 and UDP 10001 (TCP 22 for the Protect JS),
NVR → container TCP 443, 8381, 8571 and UDP 10001, container → Home Assistant,
you → TCP 8099, and optionally container → `fw-update.ui.com` HTTPS.

**Sensor firmware updates and the catalogue.** Protect pushes a firmware image to
a sensor but never says which version it is. SuperBridge finds out by matching the
image's md5 against a local copy of Ubiquiti's firmware catalogue
(`/opt/superbridge/fw_catalog.json`, fetched from `fw-update.ui.com`). If an image
isn't in that copy and the container can't reach `fw-update.ui.com`, the sensor
keeps its old version. Protect then pushes the same update again every ~25
seconds and keeps reporting an update as available. Pick one:

- allow HTTPS from the container to `fw-update.ui.com` (only that host is
  needed), or
- whenever Protect shows a sensor update, re-run the deploy script on the node and
  choose Upgrade (the same version is fine). It refreshes the catalogue, moving the
  container to the temporary install network for a minute or two if
  `fw-update.ui.com` is blocked, and installs whatever SuperBridge code is in the
  script's folder. Do it before updating the sensors in Protect. If Protect
  already pushed, the upgrade fixes those sensors too: on restart, SuperBridge
  looks up each sensor's last received image in the fresh catalogue.

Inside the container, `install.sh --refresh-catalog` (from a bundle) or
`python3 /opt/superbridge/fw_catalog.py refresh` does the same refresh by hand;
then `systemctl restart superbridge-lora` to re-check already-updated sensors.

Requirements: SSH enabled in UniFi OS (the NVR password is used once, inside the
container, to copy `service.js`), and a static IP or DHCP reservation for the
container, since Protect is told its address.

## Deploy (Docker)

The image runs all the services under one supervisor and keeps everything it
creates (identity, TLS cert, Protect JS, HA settings, state) in `/data`.
Examples are in `deploy/container/`.

```sh
cd deploy/container
cp superbridge.env.example superbridge.env   # set CONSOLE_IP and the SSH login
$EDITOR compose.macvlan.yml                  # parent, subnet, IP, MAC
docker compose -f compose.macvlan.yml up -d
docker compose -f compose.macvlan.yml logs -f
```

On first start the container SSHes into the console once to copy Protect's
JS (nothing from Ubiquiti is in the image), creates a new gateway identity and
starts. It re-copies the JS on its own after a Protect update. Then adopt the
gateway in Protect and open the admin UI at `http://<container IP>:8099`.

The compose files run `ghcr.io/mpreissner/superbridge:latest` (amd64 and
arm64). To update, `docker compose -f compose.macvlan.yml pull` and `up -d`
again; pin a version tag instead of `latest` to update on your own schedule.
To run a checkout's code, swap `image:` for the commented `build:` line.

### Networking

| File | Mode | When |
|---|---|---|
| `compose.macvlan.yml` | macvlan (default) | HA runs on another host |
| `compose.macvlan-ha-local.yml` | macvlan plus a bridge | HA runs on the same Docker host |
| `compose.host.yml` | host network | the host uses none of the ports below |

Protect connects to fixed ports on the gateway's IP (443, 8080, 8381, 8571 TCP
and 10001 UDP), and SuperBridge also listens on 8097, 8098 and 8099. Those
often clash with a reverse proxy or the UniFi Network application, so the
default gives the container its own IP and MAC with macvlan. The container
checks its ports at start and exits naming any that are taken.

With macvlan:

- Pick an IP outside your DHCP pool and keep `mac_address` fixed: Protect
  knows the gateway by its MAC.
- A macvlan container can't talk to its own Docker host. If HA is on the same
  host, use `compose.macvlan-ha-local.yml` and point SuperBridge at
  `http://host.docker.internal:8123`. HA's speakers still fetch audio from
  the container's LAN IP.
- On Proxmox, a Docker LXC needs `nesting=1,keyctl=1`, and if the Proxmox
  firewall is on for its NIC, `macfilter=0`.
- ipvlan L2 works too if your switch or host refuses extra MACs: change the
  driver to `ipvlan` and drop `mac_address` (the container then shares the
  host's MAC).

### Different VLAN from the console

Protect only finds new devices by broadcast, which doesn't cross VLANs. While
the gateway (or the chime) isn't adopted, SuperBridge sends its discovery
reply straight to Protect's discovery socket. That port is random and changes
when Protect restarts, so SuperBridge reads it from the console over SSH
(`ANNOUNCE_PORT=auto`). Set a number to fix it, or `off` on the same VLAN if
you prefer. Firewall rules needed:

- console → SuperBridge: TCP 443, 8080, 8381, 8571
- SuperBridge → console: TCP 22 and 7442, UDP to any high port
- HA → SuperBridge: TCP 8097, 8098 (siren audio, ringtones)
- you → SuperBridge: TCP 8099 (admin UI)

### Settings and data

`superbridge.env` holds `CONSOLE_IP` and the console SSH login
(`NVR_SSH_PASSWORD`, or `NVR_SSH_PASSWORD_FILE` pointing at a Docker secret).
`HA_URL` and `HA_TOKEN` there are written to the admin settings on first start
only. Back up `./data`: losing it means a new identity and adopting again.

Synology Container Manager can't create a macvlan network in its UI, but a
Project can: put `compose.macvlan.yml` and `superbridge.env` in a folder in
the `docker` share and create a Project from that folder. No SSH needed. Set
`parent` to the NAS's LAN interface: `bond0` with bonded ports, `ovs_eth0` with Open vSwitch on,
otherwise `eth0`. Container Manager ships an older Docker (24) and Compose
(2.20), so `compose.macvlan-ha-local.yml` doesn't work there. Shared folders
on DSM default to open ACLs: restrict the project folder to administrators,
since `superbridge.env` and `data/` hold the console password and HA token.
Docker Desktop on Mac or Windows isn't supported.

## Security

The admin UI on 8099 has no login of its own. Anyone who can reach it can
change device mappings and the HA connection, so allow 8099 only from the
machines you manage it from (a firewall rule, or `ADMIN_ALLOW=ip1,ip2` in
`superbridge.env`). The add-on is reached only through the HA sidebar, behind
HA's login. The saved HA token is never sent back to the browser, and
cross-site form posts are refused.

Use a dedicated HA user for the token if you can. Raw protocol frames carry
pairing secrets and are logged only with `SUPERBRIDGE_DEBUG=1`.

Report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

## Not yet

- Glass break "When armed" against an armed Protect alarm system (untested).

## Loop prevention

Never offer `unifiprotect` platform entities as sources, and disable Home
Assistant's Protect-integration copy of each SuperBridge sensor.

## License

MIT; see [LICENSE](LICENSE). The license covers this repository's code only:
the Protect code SuperBridge copies from your console at install time stays
Ubiquiti's and is never redistributed.

UniFi, UniFi Protect, SuperLink and Ubiquiti are trademarks of Ubiquiti Inc.
They are used here only to describe what SuperBridge works with. SuperBridge
is an independent project, not affiliated with, endorsed by or sponsored by
Ubiquiti.
