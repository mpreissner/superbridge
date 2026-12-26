# Virtual siren

A published SuperBridge device of type **siren** shows up in Protect as a USL
Siren (USL-Siren-US, sysId 44698) under the virtual SuperLink gateway. When
Protect sounds the siren (Test sound, an alarm, "play until stopped"), SuperBridge
plays a siren tone on the mapped Home Assistant speakers. It can also turn on an
HA `siren` entity and a strobe light. The device lives on the SuperLink side
(`lora_gateway.py`), unlike the virtual chime.

## What Protect sends (service.js, Protect 7.4.119)

- Discovery: ssid sysId 44698 maps to a `siren` record (product usl-siren,
  platform st50h, LoRa, downlink ALWAYS). The existing gateway discovery and
  adoption path handles it unchanged.
- **loraSirenPlay** sends one PROPERTY_SET on channel 0:
  - `ALARM_LIGHT_CONFIG` (39)
  - `ALARM_LIGHT_CONTROL` (38) {enabled, duration}
  - `ALARM_SOUND_CONFIG` (37) {RTTTL melody}
  - `ALARM_SOUND_CONTROL` (36) {enabled, volume, duration}
- Durations: Test sound is 5 s. Alarms use their configured seconds. "Until
  stopped" sends 600 s and sends it again every 300 s.
- **loraSirenStop** sends LIGHT_CONTROL and SOUND_CONTROL with enabled off.
  Disarming calls it.
- The caller waits for any reply that carries the same tag. Our echo
  PROPERTY_REPORT resolves it. Protect tracks `sirenStatus` itself.
- Protect's default melody is `:d=32,o=7,b=750:e,f,f#,g,g#,a,a#,a,g#,g,f#,f`,
  a 0.12 s warble that the device loops for the whole duration.

### Property layouts

| id | name | size | layout |
|----|------|------|--------|
| 36 | ALARM_SOUND_CONTROL | 6 | flags u8 (bit0 enabled), volume u8 0–100, duration u32BE ms |
| 37 | ALARM_SOUND_CONFIG | dynamic | patternId u8 (0 EMPTY, 1 RTTTL) + ASCII RTTTL |
| 38 | ALARM_LIGHT_CONTROL | 5 | flags u8, duration u32BE ms |
| 39 | ALARM_LIGHT_CONFIG | dynamic | patternId u8 (0 EMPTY, 1 STATE_ARRAY) + 12-byte states |

- A **dynamic** property is advertised with valueSize 0 in DEVICE_INFO_REPORT.
  On the wire it is `[pid][ch][len u8][value]`, at most 237 bytes.
- `decode_properties` already reads that framing. `encode_property_report`
  gains the length byte for size-0 properties.
- ALARM_INPUT (43/44) is left out: there is no siren input to map.

## Gateway profile

- New profile 44698 `USL-Siren-US` / `usl-siren` with the common properties
  (uptime, battery, report interval, firmware) plus 36–39. It has no report
  properties.
- Defaults: both control properties are off, both config properties are EMPTY
  (`00`).
- BATTERY reports 100 %, flags 0x02 (plugged in), because the siren is
  mains-powered from HA's point of view. A mapped `battery` role is not offered.
- PROPERTY_SET stores 36–39 like any other setting and echoes them back. For a
  siren it also hands the applied values to `siren.py`. Nothing plays while
  the device is offline, and its reply is withheld.

## siren.py (inside the lora_gateway process)

- **Start:** SOUND_CONTROL enabled with duration > 0.
  - Render the RTTTL to a WAV using our own synthesizer: phase-continuous
    tone, 22.05 kHz mono 16-bit. The RTTTL comes from this SET or, failing
    that, the last one stored.
  - With no or unparsable RTTTL, use our own two-tone fallback.
  - The clip loops the melody for min(remaining, 30 s).
  - Serve it at `http://GATEWAY_IP:8097/siren/<hash>.wav` (SIREN_AUDIO_PORT)
    from a ThreadingHTTPServer started with the gateway.
  - Volume is capped per speaker. Each speaker has a stored max volume
    (`volumes` on the device, entity → 0–100). It is set to
    max × Protect's volume / 100, and its old level is remembered. A speaker
    with no stored max keeps its current level and is not restored, so
    SuperBridge never drives a speaker louder than someone chose.
    Play the clip, wait until playback ends, and play it again until the
    deadline.
- **Renewal:** a SET that starts the siren while it is already sounding only
  moves the deadline. Playback does not restart.
- **Stop:** SOUND_CONTROL off, the deadline passing, or the device being
  unpublished. Then `media_player.media_stop` the speakers and restore their
  volume. Speakers lag the stop, so the restore waits
  `RESTORE_SETTLE_SECONDS` (1.5) after stop, then keeps waiting while any of
  them still reports playing or buffering (another 1.5 s after it stops),
  for at most `RESTORE_WAIT_MAX_SECONDS` (10). If the siren starts again
  before the restore, the levels still pending are kept as the ones to put
  back, so a renewal never "restores" to the alarm volume.
- **HA siren role (siren / switch):** one or more entities, comma-joined.
  Each gets `turn_on` on start and `turn_off` on stop, in its own domain. Integrations differ: ZHA, Z-Wave JS,
  MQTT siren and the core Ring integration (camera sirens) use the `siren`
  domain. ring-mqtt (alarm base station), Konnected and deCONZ expose the
  siren as a `switch`. It is sent without a duration because not every
  integration supports one. SuperBridge turns it off at the deadline itself.
  `alarm_control_panel` entities are deliberately not accepted, because
  triggering a panel can dispatch professional monitoring.
- **Light role (light / switch):** one or more `light.*` or `switch.*`
  entities, which covers light switches and outlets. They flash together
  (one shared on/off phase) while LIGHT_CONTROL is enabled, toggling at the
  device's strobe interval (3 s by default). The first phase is on, unless every light is already
  on and none flashes a colour, in which case it is off. When the control
  ends, each goes back to how it was before the alarm (on or off).
- **Colour strobe:** a device may store `colors` (role → `#rrggbb`). For each
  `light.*` entity whose `supported_color_modes` can do colour (checked per
  light at the start), every flash on sends `rgb_color`. Other lights and
  switches in the role just flash. Brightness is left as
  it is. If the light was on before the alarm, its colour and brightness are
  read first. At the end it is turned on again with them, using the attribute
  that matches its `color_mode` (`color_temp_kelvin`, `hs_color`,
  `xy_color`, or `rgb(w)(w)_color`).
- **Admin test (`siren.test(kind, key, roles, volumes, colors, rtttl)`):** it
  runs in the admin process, which serves nothing. The WAV goes in the
  shared audio dir and the gateway's :8097 server serves it. The controller
  runs keyed `test-<kind>-<device id or "new">` with `test=True`, which skips
  the published check.
  - `sound` plays for `TEST_SOUND_SECONDS` (6) at volume 100. Each speaker
    then plays at its own stored max.
  - `strobe` flashes for `TEST_LIGHT_SECONDS` (10).
  - A second click renews the run.
- **Firmware:** OTA updates use the shared sensor flow. `fw_catalog.PLATFORMS`
  lists `usl-siren` on platform `st50h`, so a pushed image's md5 resolves to
  its version (1.3.0 at the time of writing).
- **Generated audio only.** No Ubiquiti audio ships or is copied. The tone is
  synthesized from the RTTTL text Protect sends over the wire.

## Admin UI

- The `siren` template in `SUPERLINK_TEMPLATES` becomes:
  - `primary` **Speakers**: media_player, multi-select, stored comma-joined.
    The role has a `volume` flag. The admin shows a 0–100 max-volume slider
    for each checked speaker. A newly added speaker starts at its current HA
    `volume_level`, or at 30 with a warning if it reports none. The device
    is saved as `volumes_<role>` JSON; the server keeps only speakers still
    in the role and clamps values to 0–100.
  - `siren` **HA siren (siren or switch)**: siren or switch domain,
    optional, multi-select. A role `prefer` hint (domain, words) moves siren-domain
    entities and ones named siren/alarm/bell/horn/buzzer/klaxon to the top
    of the candidate list, because the switch pool is large.
  - `light` **Strobe light (light, light switch or outlet)**: light or
    switch domain, optional, multi-select. It has a `color` flag. When any
    chosen entity is a light whose `supported_color_modes` include hs, xy, rgb, rgbw or rgbww
    (the candidate's `color` field), a "Flash in this colour" checkbox and a
    colour picker appear. The device is saved as `color_<role>`. The server
    keeps a valid `#rrggbb` only when the role is mapped.
  - Mapping stays per entity, not per HA device. Colour support is an
    attribute of the light entity, and a device can hold several lights or
    none.
- **Test buttons:** these use the form's current choices, which may be
  unsaved. The request is `POST /siren/test` with kind, device_id, entities,
  volumes and color.
  - Speakers get "Test siren sound". It plays the melody Protect last stored
    for this siren (`lora_sensors.json` property 37) or the fallback.
  - The strobe gets "Test strobe".
  - The HA siren role has no button; test it from HA.
  - The server accepts only media_player entities for sound and only light
    or switch entities for strobe.
- **Pickers and filter:** every role picker is a dropdown
  (`<details class="multi">`). Multi roles list checkboxes. Single roles
  (`class="multi single"`) list radios plus "(none)", and picking one closes
  the dropdown. The first line of the open menu is a filter field, focused on
  open and cleared on close. Typed words match the friendly name and entity
  id, across all candidates for the role rather than just the ranked top
  matches. Checked entities stay listed. The chime page's speaker dropdown
  has the same filter line. The All
  entities page has a client-side text filter with a row count, and its
  domain list now comes from the templates.
- **Strobe interval (0.4.9):** a device may store `intervals` (role →
  seconds) for roles with `interval: True` (the light role). The admin UI
  shows a number box (step 0.1) under the strobe picker; the value is
  rounded to tenths and clamped to 0.5-10 s, and blank or 3 s (the default)
  is not stored. It reaches the siren through `ha_link.linked_devices` →
  `siren.handle_set(intervals=)`, and the strobe test button sends the
  current box value. While flashing, the controller sleeps until the next
  flash rather than the 0.5 s tick, so intervals such as 1.7 s are kept.
- **Siren and strobe lists (0.4.8):** these two roles set `pick` and
  `rank: False`.
  - **pick** (`pick_entity`) lists entities by kind:
    - Siren: `siren.*`, plus switches with siren, horn, buzzer, klaxon or
      bell in the id or name.
    - Strobe: `light.*` except switch indicator LEDs (indicator, ledbar),
      plus switches named as a light, lamp, strobe, flood, bulb, sconce,
      lantern, beacon, plug, socket or outlet.
  - **Never listed, in any view:**
    - config/diagnostic or hidden entities;
    - anything with panic, breaker, pdu, ups, usb or poe in the id or name;
    - switches from the unifi, unifiprotect, span_panel or span_ebus
      integrations.
    - Strobing a PDU outlet or breaker power-cycles what it feeds, and a
      panic switch dispatches help.
  - **"Search all entities"** lists the whole pool minus the never-rules.
  - **Registry data:** category, platform and hidden come from
    `config/entity_registry/list_for_display` (`ha_registry.entity_display`),
    cached for 300 s.
    - On failure the last good map is kept. With none, only the name rules
      apply.
    - The lookup is retried after 60 s.
  - **rank: False** lists the whole picked pool rather than matches against
    the device name. Siren-domain entities come first for the siren role,
    and light-domain entities, then strobe or flood names, for the strobe
    role.
  - **JSON flags:**
    - `unranked: true` hides the "no name match" hint.
    - `complete: true` lets the filter line search the list already loaded
      rather than fetching the whole pool.
- At least one of primary and siren is required (`require_any`).
- Roles gain a `multi` flag. A multi role renders as the same checkbox
  dropdown the chime page uses, and saving joins the checked entities with
  commas. The in-use check splits on commas.

## ha_link

- Add `LINKED_TYPES["siren"] = 44698`. Test sensors accept it too.
- `DEFINING_ROLES[44698] = ("primary", "siren")`. The speaker role is down
  only when every listed speaker is unavailable, and the HA siren role only
  when every listed siren is, so the siren goes offline in
  Protect only when nothing can sound.
- The siren has no state fields to read beyond availability.
- `ha_registry` already disables Protect's HA copy of every linked device.

## Install and deploy

- The firewall note in the deploy script lists TCP 8097 (siren audio) from HA's
  speakers.
- `superbridge.env.example` notes that GATEWAY_IP is also used for siren audio.
- VERSION 0.4.0. Deploy to the dev container only. The prod container waits until you say it's baked.

## Test plan

- Local:
  - Codec round-trip of a captured-shape siren PROPERTY_SET, with both dynamic
    properties.
  - The DEVICE_INFO table advertises 37 and 39 with size 0.
  - The RTTTL parser handles Protect's default melody and the WAV duration is
    right.
  - Admin role form: multi save, require_any, in-use.
- Dev container:
  - Publish a siren mapped to a speaker, then adopt it in Protect.
  - Run Test sound and check the speaker plays about 5 s at about
    max × Protect volume, and its volume is restored.
  - Play until stopped, then stop: playback ends.
  - The admin Test siren sound / Test strobe buttons work before saving. A
    colour light flashes in the chosen colour and gets its old colour back.
  - The filter line in each dropdown narrows the pickers; the All entities
    filter narrows that table.
  - Volume is restored only after the speakers finish playing.
  - Several strobe lights flash in step; only colour lights get the colour.
  - Several HA sirens all turn on and off.
