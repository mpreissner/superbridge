# Virtual chime: Protect doorbell rings on HA speakers

Status: draft, 2026-12-26
Branch: `feature/virtual-chime` (off `dev` 895b3f4)

## Goal

SuperBridge shows up in Protect as an adoptable **UP Chime PoE**. Once
adopted, you pair it with doorbells in the Protect UI like a real chime. When a
paired doorbell rings, Protect sends the chime `playSpeaker`, and SuperBridge
plays a sound on one or more Home Assistant `media_player`s.

This is not a SuperLink device. It is a second identity on the same container,
and it uses the UCP4 device protocol that lora_gateway already speaks (in the
server role there). Here SuperBridge is the client.

## How Protect drives a chime (Protect 7.4.119 service.js)

**Model.** `TYPE.chime = {modelKey:"chime", skus:["UP Chime","UP Chime PoE"]}`.
The platforms are `esp32` (WiFi) and `esp32-d0wd` (PoE). We present the PoE
SKU, because the WiFi chime is set up through the app over BLE or through AP
beacons, and the PoE chime is found by plain LAN discovery.

**Discovery (UDP 10001).**
- `onDeviceDiscovered` calls `fetchDeviceManifest(platform, sysid, modelShort)`.
- Chimes are not in the sysid manifest, so it falls back to
  `findTypeAndCanonicalSku(platform)`. Sending platform TLV = `"UP Chime PoE"`
  makes it a chime.
- Protect creates the record with `host = <ip from the packet>`.
- MGMT_IS_DEFAULT (0x17) = 1 marks it adoptable, the same way it does for the
  gateway.

**Adopt (click in the UI).**
- `devices.adopt` → `devices.api.request(chime, "adopt", {body: mgmt})`.
- That becomes `POST https://<host>:8080/api/adopt` with the JSON body
  `{username, password, token, hosts, protocol:"wss"}`. The port comes from
  `getApiPort`, which is 8080 for every device except bridges.
- `/api/info` may also be POSTed there while the chime is disconnected. It
  expects the getInfo shape (see below).

**Management channel.** The chime dials `wss://<console>:7442` with
subprotocol `ucp4` and these headers:

| header | value |
|---|---|
| x-ident | chime MAC (12 hex) |
| x-mode | `0` |
| x-type | `UP Chime PoE` |
| x-token | adopt token (first connect only) |
| x-fingerprint | SHA-256 of our client cert (required: an empty value gets a 403) |
| x-adopted | `true` once adopted |
| x-ip | our IP (Protect stores it as host) |
| x-device-id | anonymous device id |
| x-version | firmware version (report a high one, so Protect pushes no updates) |
| x-guid | guid |

**How `verifyUcpClientHttp` handles the connection.**
- With a token: `verifyTokenAndAdopt` sets isAdopted, pins the fingerprint, and
  emits `events.devices.adopted`.
- Later connects: accepted when x-fingerprint matches the pinned value.
- Without a token and not adopted: 403 "not adopted", but Protect marks the
  record canAdopt.

**Framing.** UCP4 binary frames (tag 1 = JSON header, tag 2 = JSON body). This
is the same codec as `lora_gateway.py`. As the client we must mask our frames.
- Protect → chime request: header `{type:"request", action, id, timestamp}`.
- Chime → Protect response: header `{type:"response", id, errorCode:0, error:""}`
  plus the body.
- Protect pings over WebSocket every 15 s. A missing pong closes the
  connection after 10 s, so we must answer pings.

**Requests after connect (`devices.chime.connect`):**

| action | our answer |
|---|---|
| getInfo | `{version, uptime, hardwareRevision, featureFlags:{hasHttpsClientOTA:true}, anonymousDeviceId}` |
| changeUserPassword | `{username, passwordOld, passwordNew}` → `{}`; nothing stored, body never logged |
| networkStatus | `{linkSpeedMbps: 1000}` (wired) |
| updateFirmware / updateSoftware | `{status:"ok"}`, then the simulated update below |
| getAudioInfo | `{status:"ok", speaker:[{name, track_no, md5, state:"exist"}, ...]}` |
| syncRingtone | skipped by Protect unless `featureFlags.supportCustomRingtone`, which we never set |
| playSpeaker | `{track_no, volume, repeat}` → play on HA, reply `{status:"ok"}` |
| playBuzzer | `{track_no}` → same as playSpeaker with repeat 1 |
| anything else | `{}` with errorCode 0, logged |

**Ring path.** `events.cameras.ringButtonPressed` → for each adopted, connected
chime whose `cameraIds` contains the camera → `chime.playSpeaker(chime,
ringSetting)`. The camera's ringSetting picks the ringtone (track), the volume
and the repeat count. The playSpeaker body does not name the camera, so **the
track number is how we tell doorbells apart.** Pick a different ringtone per
doorbell in Protect, and SuperBridge maps each track to its own sound and
speaker.

## Design

### New service: `src/chime.py` (`superbridge-chime.service`)

- **HTTPS server on :8080**, using the existing cert.pem and key.pem:
  - `POST /api/adopt`: stores the token in `/opt/superbridge/chime_state.json`
    (`{adopted:false, token}`) and (re)starts the client loop.
  - `POST /api/info`: answers with the getInfo body.
  - Any other path returns `{}` and is logged.
- **UCP4 client loop:**
  - Connects to `CONSOLE_IP:7442` over TLS, presenting cert.pem as the client
    cert, with the headers above. x-token is sent only while
    `chime_state.adopted` is false.
  - On the first accepted connect it sets `adopted:true` and drops the token.
  - Reconnects with backoff.
  - Answers pings.
  - Dispatches requests through a table, as in the design above.
  - The UCP packet codec is self-contained in chime.py (lora_gateway pulls in
    OpenSSL, nacl and ha_link). WS framing reuses ws_client's helpers.
- **Ring:** the handler looks up the track in the chime config and calls HA:
  - One `media_player.play_media` call with `entity_id` set to every speaker
    mapped to the track, so they all start together, with the track's sound and
    `media_content_type: music`. A track maps to one or more media players.
  - Repeat: replay on all of them once every player is idle or paused, up to
    `repeat` times, capped at 30 s in total.
  - Volume: off by default, so the speaker's own volume stands. When
    "Apply Protect volume" is on, it sets `volume_level = volume/100`, plays,
    and then restores each player's previous level.
  - Debounce: a second ring for the same track within 3 s is ignored.
  - The HA call runs off the WebSocket thread, so a slow speaker never delays
    the response to Protect.
- HA credentials come from the same file as ha_link (`/opt/superbridge/ha_config.json`).

### Discovery

`discovery_responder.py` answers a command-0 broadcast with a **second** reply
for the chime:
- its own MAC, the same IP
- platform `UP Chime PoE`
- hostname `SuperBridge Chime`
- MGMT_IS_DEFAULT taken from `chime_state.json`

A command-4 query naming the chime MAC gets only the chime reply. Protect
de-duplicates by MAC, so two replies from one IP are fine. There is no reply at
all while the chime is disabled, meaning no `chime.json` or it is disabled.

### Identity

| item | value |
|---|---|
| `CHIME_MAC` env | default `0253C1A1E000` (locally administered, SuperBridge prefix) |
| device id and guid | `sb_config.chime_identity() (uuid5 of DEVICE_ID, overridable with CHIME_DEVICE_ID / CHIME_GUID)` (per-service override, falls back to the shared ones) |
| firmware | `sb_config.chime_fw_version()`: `chime_state.fw_version`, else baseline `1.7.18` (a real release, one behind the latest), in x-version, getInfo and discovery TLV 0x03 |

### Firmware (simulated updates, like the USL sensors)

Protect compares the reported version against the latest `up-chime` /
`esp32-d0wd` release (local firmware, then fw-update.ui.com) and offers an update
when the chime is behind. That is why the baseline is a real release below the
latest. A fake version above every release (the old 9.9.9) is never offered one.

For a chime at or above 1.3.7 (`hasHttpsClientOTA`), `devices.updateFirmware` sends
`updateFirmware {uri, timeoutMs, md5, fwPath}`. The uri is Protect's own
`https://<nvr>:7443/internal/update?platform&product&updateType&version&mac`.
Older chimes get the raw image as the request body (`chime.upgrade`). Both are
handled.

1. Reply `{status:"ok"}` at once. The update runs on a thread.
2. Download the uri, hashing it as it streams; nothing is written to disk. If
   the download md5 differs from Protect's md5, the update fails and the chime
   stays on its version. If the download fails, trust Protect's md5.
3. Name the version by its md5: `fw_catalog.version_for_md5(md5, "up-chime")`
   (local catalogue, then live FUS). If that misses, use the `version` in the uri.
4. Merge `fw_version`, `fw_md5` and `fw_updated_at` into `chime_state.json`.
   Every state write merges, so adoption never drops the firmware fields.
5. "Reboot": drop the WebSocket and wait `REBOOT_SECONDS` (15). Then reconnect
   with the new x-version. Protect's verify step reads x-version, which
   completes the update.

`fw_catalog` maps each FUS product to its platform. `up-chime` → `esp32-d0wd`
is now one of its products, so install and upgrade refreshes include it. The
admin Chime page shows the current firmware.

### Configuration: admin UI

The existing **Chime** template in admin_server becomes a real feature:
- A single chime page, not an entity-map device: one virtual chime per
  SuperBridge, for the reason given under Limits.
- Stored in `/opt/superbridge/chime.json`:
  ```json
  {"enabled": true, "apply_volume": false,
   "tracks": [
     {"track_no": 1, "name": "Front door", "media_players": ["media_player.kitchen", "media_player.living_room"],
      "media": "media-source://media_source/local/doorbell.mp3"},
     {"track_no": 2, "name": "Garage door", "media_players": ["media_player.garage"],
      "media": "media-source://media_source/local/ding.mp3"}
   ]}
  ```
- Track names appear as the ringtone choices in Protect, through getAudioInfo.
  Protect fetches them on connect, so after you edit the tracks the admin
  restarts the chime service to make them show.
- The media field takes anything `play_media` accepts: a media-source URI or an
  http(s) URL.
- Each track picks its media players from a multi-select of HA media_player
  entities. A legacy string `media_player` is read as a one-item list.
- A **Test** button per track runs the same HA call with repeat 1.
- The old `chime` entry in `SUPERLINK_TEMPLATES` is removed, so it can't be
  published as a sensor. The `siren` entry stays as it is (out of scope).

### Install and deploy

- Add `deploy/superbridge-chime.service`, modeled on superbridge-https: logs to
  `/opt/superbridge/chime.log`, and the install.sh unit list includes it.
- CT 135 only. CT 137 waits until you say it's baked.

## Limits and risks

- **One chime per IP.** Protect POSTs `/api/adopt` to host:8080, and the body
  carries no MAC, so two chimes on one IP can't be told apart. Per-doorbell
  routing is done with tracks instead.
- **Ringtone names.** It is not verified that Protect lists `speakerTrackList`
  names as ringtone choices when custom ringtones are off. If it shows only
  defaults, tracks still map by number. Fallback: name the tracks 1..N.
- **Fingerprint pinning.** The fingerprint is pinned on the token connect. If
  cert.pem is regenerated, the chime must be removed and adopted again in
  Protect.
- **Adopt path guessed from code, not a capture.** The first CT 135 run logs
  every request on :8080 and every UCP4 action, so a mismatch is visible
  straight away.
- **Unknown-action replies.** Protect may send actions not listed above. We
  answer `{}`, errorCode 0, and log them. Anything that turns out to matter
  gets added.

## Test plan (CT 135)

1. With the service running, Protect → Devices shows an adoptable
   "Smart PoE Chime". The CT 135 logs show the discovery replies.
2. Adopt: the log shows `POST /api/adopt` with a token. The UCP4 connect is
   accepted. The chime shows Connected with firmware 1.7.18.
3. Pair it with a doorbell and pick a track. The Protect chime page's "Test"
   (play-speaker REST) plays on the HA speaker.
4. A real doorbell press plays the mapped sound. Repeat is honored. A second
   doorbell on another track goes to its own speaker.
5. Restart the services: the chime reconnects through the pinned fingerprint
   without a token, and no offline period longer than the ping window shows.
6. Disable the chime in the admin: discovery stops answering for it, and the
   service idles.
7. Protect offers the 1.7.20 update. Apply it: the chime log shows the download,
   the md5 match and "firmware 1.7.18 -> 1.7.20 (from catalogue)". The chime goes
   offline for about 15 s and comes back on 1.7.20 with no update offered. The
   version survives a service restart.
