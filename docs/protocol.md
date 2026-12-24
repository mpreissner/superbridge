# Protocol notes

Read from the Protect 7.4.119 application on a UNVR Pro. **None of it is verified
on hardware.** Key and salt bytes are deliberately not reproduced here.

## 1. Discovery (UDP 10001)

- Probe `01 00 00 00`; multicast 233.89.188.1 or broadcast.
- Reply: `version, cmd, u16 length`, then TLVs `type u8, length u16, value`.
- `SYSTEM_ID` (16) is read little-endian; SuperLink US is `0xae90`, EU `0xae91`.
- A `PLATFORM` TLV is required.
- Protect treats the device as adoptable when `MGMT_IS_DEFAULT` (23) is set.
- Auto-adoption applies to device bridges, not SuperLink gateways.
- Protect refuses non-Ubiquiti MAC prefixes for AI Port and AI Processor devices.
  Gateways are not gated in this version.

## 2. Adoption (Protect -> gateway, HTTPS 443)

`POST /api/1.2/manage`, certificate not verified on first contact, 5 s timeout:

    {"username": "...", "password": "...",
     "mgmt": {"token": "...", "hosts": [...], "protocol": "wss"}}

## 3. Management channel (gateway -> console, wss :7442)

- URL query `?token=...`; subprotocol `secure_transfer`; TLS client certificate.
- Headers: `camera-mac`, `camera-model` (sysid string), `camera-firmware`,
  `x-guid`, `adopted`, `device-id`, optionally `camera-ip`.
- The client certificate fingerprint is stored; reconnects with it need no token.
- Gateway sends `ubnt_avclient_hello` (`fwVersion, ip, uptime, connectionHost,
  connectionSecurePort, protocolVersion`, optional `features`, `ports`).
- Protect replies, then sends `ubnt_avclient_paramAgreement`.
  `ubnt_avclient_timeSync` is answered with `t1, t2`.

## 4. LoRa bridge (console -> gateway, wss :8571)

- Subprotocol `ucp4`; Protect presents a client certificate and pins the
  gateway's certificate on first use.
- `bridgeInfoGet`, `keyExchange`, `authorize`; the secrets are derivable from
  values in the Protect application and the exchanged data.
- Framing and methods: see
  [superlink2mqtt](https://github.com/alxgmpr/superlink2mqtt) `docs/protocol/` (MIT).
- The gateway only relays. Sensor application messages are encoded and decoded
  by Protect.

## Open questions

- Sensor `deviceType` values and property ids/definitions.
- Whether Protect expects SSH or other services on a connected gateway.
- What a real gateway puts in its discovery reply and hello.
- Any firmware or certificate check not visible in the application code.

## Verified on hardware (2026-12-24)

Captured end-to-end against a real USL Gateway and a UNVR Pro on Protect
7.4.119. Raw captures are in `captures/` (gitignored: contains the device's
private key and firmware). Timeline, trimmed:

1. Factory discovery reply: `mgmt_is_default=1`, `controller_id` absent,
   `fwversion=LS.sav530q.v1.10.0.0...`. Only ports 22/80/443 open; 8571 is
   **not** listening pre-adoption.
2. You adopt in the Protect UI. The gateway's SSH (dropbear) closes within
   about 3 seconds — adoption disables it immediately, before the local
   `avclient_state.json` even shows `adopted:true`.
3. Protect connects back on 7442: receives `ubnt_avclient_hello`, replies,
   authenticates. ~5 s later the gateway reports `EventUpdateFirmwareStatus`
   `FW_DOWNLOADING`, then `FW_UPDATING`, then disconnects (reboots).
4. In parallel, Protect dials the gateway's LoRa bridge on 8571. The first
   one or two handshake attempts fail with
   `authorize failed with code 7 - {"error":"Interface down"}` — harmless,
   the LoRa radio isn't up yet right after boot. It then connects, and
   Protect sends `discoveryStart {}`, answered `{}` (no sensors paired).
5. ~55 s after the reboot, the gateway reconnects on 7442, re-authenticates,
   and the LoRa bridge reconnects (same one-retry "Interface down" pattern,
   then success, then `discoveryStart {}`).
6. Post-adoption discovery reply: `mgmt_is_default=0`, `controller_id` now
   set to the NVR's id, `fwversion` bumped to
   `LS.sav530q.v1.23.0.0...`, port 8571 now listening, port 22 closed.

This confirms the adoption, connect-back and LoRa-bridge-handshake flows
read from the Protect application match a real gateway, with no surprises.
Still open: sensor pairing (`addDevice`), `DEVICE_INFO_REPORT` contents, and
property ids — none of which can be exercised without an actual sensor.
