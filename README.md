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

Map entities to devices in the admin UI (`http://<container>:8099`), then adopt
the devices in Protect.

- [Protocol notes](docs/protocol.md)
- [Gateway capture runbook](docs/runbooks/gateway-capture.md): run it **before** plugging in a new gateway
- `tools/discovery_probe.py`: UniFi discovery probe (Python standard library only)

## Services

`src/*.py` is copied to `/opt/superbridge/`, and `deploy/*.service` to
`/etc/systemd/system/`:

| Unit | Runs | Role |
|---|---|---|
| `superbridge-discovery` | `discovery_responder.py` | UniFi discovery replies (UDP 10001) |
| `superbridge-https` | `https_responder.py 443` | device HTTPS API used during adoption |
| `superbridge-ws` | `ws_client.py` | persistent link to Protect (7442) |
| `superbridge-lora` | `lora_gateway.py` | ucp4 LoRa bridge server (8571), HA-linked sensors, control API on 127.0.0.1:8572 |
| `superbridge-admin` | `admin_server.py` | admin web UI: HA entities to SuperBridge devices |
| `superbridge-ws-listener` | `ws_listener.py 8381` | bridge-v2 RPC listener (TLS 8381) |
| `superbridge-announce` | `announce.py` | discovery broadcast to the console every 10 s |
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

## Deploy (Proxmox LXC)

On a Proxmox VE node, as root, from a checkout of this repo:

```sh
deploy/proxmox/superbridge-deploy.sh
```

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

## Not yet

- Packaging other than Proxmox LXC (Docker, Home Assistant add-on).
- Glass break "When armed" against an armed Protect alarm system (untested).

## Loop prevention

Never offer `unifiprotect` platform entities as sources, and disable Home
Assistant's Protect-integration copy of each SuperBridge sensor.
