# Gateway enable switch

## Goal

Let an install run without the virtual USL Gateway, for people who only want
the virtual chime. Today the gateway always runs: it binds 443, 8381, 8571,
8097 and 8572, keeps a connection to the console, and turns up in Protect for
adoption. The chime already has an Enabled switch; the gateway gets the same.

## Behavior

### Switch

- `<data dir>/gateway.json`: `{"enabled": true|false}`, written by the admin UI.
- With no file (or an unreadable one) the gateway is enabled, so existing
  installs keep it. No environment variable.
- `sb_config.gateway_enabled()` reads it, fresh on every call.
- `python3 sb_config.py gateway-enabled` exits 0 when enabled, 1 when not, for
  systemd's `ExecCondition=`.

### Gateway-only services

`https` (443), `ws-listener` (8381), `lora` (8571, 8572 control, 8097 siren
audio) and `ws` (the console connection) run only while the gateway is
enabled. `discovery`, `chime` and `admin` always run.

- **LXC (systemd):** the four units get
  `ExecCondition=/usr/bin/python3 /opt/superbridge/sb_config.py gateway-enabled`.
  A failed condition leaves the unit inactive, not failed, and `Restart=always`
  does not retry it. `systemctl restart` evaluates the condition again, so the
  admin's restart either starts the units or stops them.
- **Docker (launcher):** the supervisor checks the switch each loop (every
  0.5 s, a small file read). While disabled it does not start a gateway
  service, terminates one that is running, and drops any pending restart.
  Once enabled it starts them. The admin's kill is still sent, so the change
  takes effect at once either way.

### Discovery

While disabled, `discovery_responder` neither replies to queries for the
gateway MAC nor announces the gateway across VLANs. The chime's replies and
announcements are unchanged.

### Admin UI

- The Devices nav entry is renamed **SuperLink** (URL stays `/devices`).
- SuperLink page: at the top, a card with an
  "Enabled (advertise the USL Gateway to Protect)" checkbox and a Save button,
  like the chime page's, posting to `/gateway/save`. Saving writes
  `gateway.json` and, when the value changed, restarts
  `https ws-listener lora ws`. Device editing still works while disabled; the
  devices go offline in Protect with the gateway.
- Disabling does not remove the gateway from Protect: it goes offline there,
  and the user removes it in Protect if they don't want it back. Re-enabling
  reconnects with the stored adoption; if it was removed meanwhile, the
  existing adoption handling applies.

### Port and health checks

- Launcher port check skips TCP 443, 8381, 8571, 8097 and 127.0.0.1:8572 when
  disabled, so a chime-only container doesn't need 443 free. If the gateway is
  enabled later and a port is taken, that service fails and backs off, and the
  log names the error.
- Docker `healthcheck.py` skips those ports and the console-connection check
  when disabled.
- `install.sh` health check skips the four units, their ports and the console
  connection when disabled.

### Unchanged

The install-time Protect JS extraction, identity, certificate and NVR SSH
stay as they are: the chime's cross-VLAN announcer uses the SSH, and keeping
them makes re-enabling instant.

## Docs

- README: chime-only use.

## Test (dev LXC)

1. Upgrade; gateway stays enabled and adopted, no change in Protect.
2. Disable: four units inactive (not failed), ports 443/8381/8571/8097/8572
   closed, gateway offline in Protect, chime still online and ringing,
   discovery logs no gateway replies or announcements.
3. Re-enable: units active, gateway back online in Protect, sensors report.
