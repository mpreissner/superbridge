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
| getInfo | `{version, uptime, hardwareRevision, featureFlags:{hasHttpsClientOTA:true, supportCustomRingtone:true}, anonymousDeviceId}` |
| changeUserPassword | `{username, passwordOld, passwordNew}` → `{}`; nothing stored, body never logged |
| networkStatus | `{linkSpeedMbps: 1000}` (wired) |
| updateFirmware / updateSoftware | `{status:"ok"}`, then the simulated update below |
| getAudioInfo | `{status:"ok", speaker:[{name, track_no, md5, state:"exist"}, ...]}`, one entry per ringtone Protect has pushed |
| syncRingtone | not a request: Protect's own sync over HTTPS, see Ringtones below |
| playSpeaker | `{track_no, volume, repeat}` → play on HA, reply `{status:"ok"}` |
| playBuzzer | `{track_no}` → same as playSpeaker with repeat 1 |
| anything else | `{}` with errorCode 0, logged |

**Ring path.** `events.cameras.ringButtonPressed` → for each adopted, connected
chime whose `cameraIds` contains the camera → `chime.playSpeaker(chime,
ringSetting)`. The camera's ringSetting picks the ringtone (track), the volume
and the repeat count. The playSpeaker body does not name the camera, so **the
ringtone is chosen per doorbell in Protect** and arrives as a track number.

**Track mapping.** playSpeaker takes the ringSetting's ringtoneId, looks up its
filename (e.g. `Default.mp3`) and sends the track_no of the speakerTrackList
entry whose `name + ".mp3"` equals it, else track 1. So the names we report must
be the ringtone filenames minus `.mp3`, which is what storing Protect's own
uploads gives us. Tracks 1-4 are the built-in ringtones (Default, Traditional,
Sundrops, Express-Line); 5-10 are custom ones.

**Test tone.** Protect's "Test tone on device" goes through
`POST /api/chimes/:id/play-speaker` (or `play-buzzer`), which becomes the same
playSpeaker (or playBuzzer, track 1) request, so it needs nothing extra.

**Ringtone sync (syncRingtone).** Runs on every connect after getAudioInfo, and
again when a ringtone is added or removed in Protect, only if
`featureFlags.supportCustomRingtone`:
- For each Protect ringtone with a trackNo that has no speakerTrackList entry
  with the same md5 and track_no: `POST https://<chime>:8080/api/uploadRingtone/<trackNo>/<filename>`,
  `Content-Type: application/octet-stream`, the raw mp3, 120 s timeout. 2xx = done.
- For each of our tracks above 4 whose name matches no Protect ringtone:
  `DELETE https://<chime>:8080/api/uploadRingtone/<n>`.
- Then getAudioInfo again.

## Design

### New service: `src/chime.py` (`superbridge-chime.service`)

- **HTTPS server on :8080**, using the existing cert.pem and key.pem:
  - `POST /api/adopt`: stores the token in `/opt/superbridge/chime_state.json`
    (`{adopted:false, token}`) and (re)starts the client loop.
  - `POST /api/info`: answers with the getInfo body.
  - `POST /api/uploadRingtone/<n>/<filename>`: n in 1..10, raw body up to
    5 MiB, stored as `/opt/superbridge/ringtones/<n>.mp3` (atomic) with
    `{name, md5, size, received_at}` in `ringtones/index.json`. 400 on a bad
    track, missing filename or empty body; 413 when too large.
  - `DELETE /api/uploadRingtone/<n>`: removes the file and index entry.
  - Any other path returns `{}` and is logged.
- **Plain HTTP on :8098**, `GET`/`HEAD /ringtones/<n>.mp3` (audio/mpeg), only
  for tracks in the index. HA speakers (Sonos, Cast, ESPHome) fetch from here;
  many reject the self-signed :8080 cert, and media_source would need the
  files inside HA.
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
- **Ring:** the handler looks up the track among the stored ringtones (falling
  back to track 1 if Protect has not pushed it) and calls HA:
  - One `media_player.play_media` call with `entity_id` set to every configured
    speaker, so they all start together, with
    `http://<CT IP>:8098/ringtones/<n>.mp3?v=<md5 prefix>` (the query busts
    speaker caches when Protect replaces a track) and `media_content_type: music`.
  - Repeat: replay on all of them once every player is idle or paused, up to
    `repeat` times, capped at 30 s in total.
  - Volume: off by default, so the speaker's own volume stands. When
    "Apply Protect volume" is on, it sets `volume_level = volume/100`, plays,
    and then restores each player's previous level.
  - Debounce: a second ring for the same track within 3 s is ignored.
  - The HA call runs off the WebSocket thread, so a slow speaker never delays
    the response to Protect.
- HA credentials come from the same file as ha_link (`/opt/superbridge/ha_config.json`).

### Removal from Protect (factory reset)

"Remove" on the chime in Protect runs `devices.unadopt`, which publishes
`devices.factoryReset`. For a chime (the default branch) that sends the UCP4
request **`factoryReset`** with an empty body, then deletes the device and
revokes its pending adoption tokens. The chime:
- replies `{}` (errorCode 0), then resets: `chime_state.json` gets
  `adopted: false, token: null`, and the ringtones Protect pushed are deleted
  (Protect pushes them again after the next adoption);
- keeps the installed firmware version, as hardware does, and keeps
  `chime.json`, which holds the admin's settings rather than Protect state;
- hangs up and waits for a new `/api/adopt`. Discovery reads the adopted flag
  on every reply, so the chime shows as adoptable again right away.

`resetToDefaults`, `ResetToDefaults` and `unadopt` are handled the same way in
case a later Protect renames the request.

If the chime was removed while it was offline, the request never arrives. On
the next dial Protect has no adopted record for the MAC, and it refuses the
upgrade with **`403 not adopted`**. A chime that thinks it is adopted treats
exactly that refusal as a removal and runs the same reset. Other refusals, such
as a 503 while Protect restarts, leave the state alone. A chime that is not yet
adopted and holds a token that gets any 4xx (revoked, expired or cancelled)
drops the token and waits for a new adoption instead of retrying forever.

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
  {"name": "Front door chime", "enabled": true, "apply_volume": false,
   "media_players": ["media_player.kitchen", "media_player.living_room"]}
  ```
- Every ringtone plays on the same speakers; which ringtone plays is Protect's
  choice per doorbell. Files from the earlier per-track schema
  (`tracks[].media_players` or `media_player`) are read as the union of their
  speakers until saved.
- `name` (up to 64 characters, optional) is for the admin only, so that
  several containers that each run a chime can be told apart. It is the Chime
  page's heading and is appended to the browser tab title on every admin page.
  It is never sent to Protect, which keeps its own device name.
- Speakers are picked from a dropdown of checkboxes, one per HA media_player
  entity. It is a `<details>` element that also works without JS; the summary
  shows the chosen names, or a count when more than two are chosen. Saved
  players that are missing from HA stay listed as "(not in HA)". The page also
  has a read-only **Ringtones from Protect** table (track, name, size, received) with
  a **Test** button per row (same HA call, repeat 1).
- Saving restarts the chime service only when `enabled` changes. Name,
  speakers and volume take effect without a restart.
- **No Ubiquiti audio ships with SuperBridge.** Protect pushes the built-in
  ringtones itself, so there is no install-time copy from the NVR.
- The old `chime` entry in `SUPERLINK_TEMPLATES` is removed, so it can't be
  published as a sensor. The `siren` entry is reworked in [virtual-siren.md](virtual-siren.md).

### Install and deploy

- Add `deploy/superbridge-chime.service`, modeled on superbridge-https: logs to
  `/opt/superbridge/chime.log`, and the install.sh unit list includes it.
- Dev container only. The prod container waits until you say it's baked.

### Protect's copy in Home Assistant

Once adopted, Protect's HA integration adds the chime back to HA as a "Smart
PoE Chime" device (play chime/buzzer buttons, volume, last ring). It is built
from HA's own speakers, so like the virtual sensors it is a duplicate:
`ha_registry.py` (run by lora_gateway every 60 s) matches the chime's MAC and
disables that device (`disabled_by: user`). As with sensors, a device it has
handled once is never touched again, so re-enabling it by hand sticks.

## Limits and risks

- **One chime per IP.** Protect POSTs `/api/adopt` to host:8080, and the body
  carries no MAC, so two chimes on one IP can't be told apart. Per-doorbell
  routing is done with Protect's per-doorbell ringtone choice instead.
- **Speakers reach the CT on 8098.** A firewall between HA's speakers and the
  container blocks playback; the play_media call itself still succeeds.
- **Before the first sync** no ringtones exist and rings are logged but silent.
- **Fingerprint pinning.** The fingerprint is pinned on the token connect. If
  cert.pem is regenerated, the chime must be removed and adopted again in
  Protect.
- **Adopt path guessed from code, not a capture.** The first dev container run logs
  every request on :8080 and every UCP4 action, so a mismatch is visible
  straight away.
- **Unknown-action replies.** Protect may send actions not listed above. We
  answer `{}`, errorCode 0, and log them. Anything that turns out to matter
  gets added.

## Test plan (dev container)

1. With the service running, Protect → Devices shows an adoptable
   "Smart PoE Chime". The dev container logs show the discovery replies.
2. Adopt: the log shows `POST /api/adopt` with a token. The UCP4 connect is
   accepted. The chime shows Connected with firmware 1.7.18.
3. After connect the log shows `stored ringtone 1 'Default'` through
   `4 'Express-Line'` (plus any custom ones), and the admin Ringtones table
   lists them. A restart re-sends nothing (md5s match).
4. Pick a ringtone for the paired doorbell. The play button on the chime's own
   settings in Protect (`play-speaker`) logs `play ringtone <n> '<name>'` and
   plays it on every configured speaker. "Test tone on device" on the doorbell
   page sounds only the doorbell; it never reaches a chime.
5. Upload a custom ringtone in Protect: it is stored as track 5+; deleting it in
   Protect removes it. A real doorbell press plays the chosen ringtone; repeat
   is honored.
6. Restart the services: the chime reconnects through the pinned fingerprint
   without a token, and no offline period longer than the ping window shows.
7. Disable the chime in the admin: discovery stops answering for it, and the
   service idles.
8. Protect offers the 1.7.20 update. Apply it: the chime log shows the download,
   the md5 match and "firmware 1.7.18 -> 1.7.20 (from catalogue)". The chime goes
   offline for about 15 s and comes back on 1.7.20 with no update offered. The
   version survives a service restart.
9. Set a name and tick two speakers in the admin: the heading, the tab title
   and the dropdown summary show them. No service restart happens, and the
   next ring uses the new speakers.
10. Remove the chime in Protect: the chime log shows `<- request factoryReset`
    and `factory reset (factoryReset from console)`. The admin shows Not
    adopted with an empty Ringtones table, and Protect lists the chime as
    adoptable again. Adopting it again works and the ringtones come back.
11. Stop the chime service, remove the chime in Protect, then start the
    service: the log shows `upgrade refused ... 403 ... not adopted`, then
    `factory reset (console says not adopted)`, and the chime is adoptable again.
