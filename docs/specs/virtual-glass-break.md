# Virtual glass break sensor

A published SuperBridge device of type **glass_break** shows up in Protect as a
USL GlassBreak (USL-GlassBreak-US, sysId 44712) under the virtual SuperLink
gateway. When the mapped Home Assistant binary sensor turns on, Protect raises a
glass break alarm. That covers the event, notifications, automations and arm
profile breaches. The alarm stays latched until someone clears it in Protect,
as it does on a real sensor.

Today the admin UI has a `glass_break` template, but `ha_link` has no
`LINKED_TYPES` entry for it and the gateway has no profile. A glass break device
can be saved, but it never reaches Protect. This spec closes that gap.

## What Protect does (service.js, Protect 7.4.119)

- **Discovery:** sysId 44712 (EU is 44713) maps to product family
  `usl-glassbreak`, platform st50h, LoRa, marketName "USL GlassBreak", downlink
  PERIODIC. There are no channelNames or propertyRanges. The existing discovery
  and adoption path handles it unchanged.
- **Getter:** `glassBreak` is `GLASS_BREAK_DETECTED` (33) bit0. If a device
  advertises 33, its alarmTypes include `ALARM_TYPE.GLASS_BREAK`.
- **Alarm state:** `SENSOR_ALARM_STATES` has `{GLASS_BREAK, payloadKey
  "glassBreak", triggeredAtField "glassBreakTriggeredAt"}`, the same latched
  model as smoke and CO.
  - A report with detected=1 sets `glassBreakTriggeredAt`.
  - It also emits `SENSOR_ALARM` and `SENSOR_ALARM_GLASS_BREAK`
    ("sensor_alarm_glassbreak"), plus the notification
    TITLE_GLASS_BREAK_DETECTED.
  - It feeds the `sensorsTriggers.glassBreak` automation trigger and the
    "all-glass-break-sensors" scope.
- **Lists:**
  - `glassBreakSensors` = [US, EU]. Arm profiles get a GLASS_BREAK detection
    with its own `glassBreakSettings`.
  - Both models are also in `motionSensors`, because the real unit has a PIR
    as well. The virtual device advertises MOTION_DETECTED/MOTION_CONFIG
    (23/24, same layouts as USL-Motion) and has an optional "motion" role.
- **Defaults (applyDeviceDefaults):** a device with GLASS_BREAK_CONFIG and no
  MOTION_CONFIG gets `scheduleMode = WHEN_ARMED`. updateInterval is 300. Now
  that MOTION_CONFIG is advertised, the default may follow the motion path
  instead; check what Protect picks on adoption.
- **Arming:** `loraBridge.device.glassBreak.setArmed` runs on arm, disarm and
  arm-profile changes. It sends `GLASS_BREAK_CONFIG {enabled, sensitivity}` to
  every sensor that advertises 35, so a WHEN_ARMED sensor is **disabled while
  disarmed**. It sends nothing for scheduleMode ALWAYS without a custom armed
  sensitivity.
- **Clear (user action, `POST /sensors/:id/glass-break/clear`):**
  1. When audio capture applies (featureFlags.glassBreakAudioCaptureEnabled and
     the device advertises SUPPORT_START/SUPPORT_DATA), Protect only sends CLEAR
     with requestSupport. We don't advertise those properties, so this branch
     never runs.
  2. Otherwise it sets `glassBreakTriggeredAt = null` and sends PROPERTY_SET
     `GLASS_BREAK_CLEAR {clear: 1}`.
  3. It then sends PROPERTY_REQUEST [GLASS_BREAK_DETECTED]. If the reply does
     not show detected=0, Protect restores the triggered state and throws
     Conflict "Glass break not cleared. Retry." Status is re-requested with
     2 retries over 30 s.

### Property layouts

| id | name | size | layout |
|----|------|------|--------|
| 33 | GLASS_BREAK_DETECTED | 1 | bit0 detected |
| 34 | GLASS_BREAK_CLEAR | 1 | bit0 clear, bit1 requestSupport (Protect encodes this; the device receives it) |
| 35 | GLASS_BREAK_CONFIG | 2 | byte0 bit0 enabled, byte1 sensitivity u8 |

The device also advertises 23/24 MOTION_DETECTED/CONFIG and 20/21
TAMPER_DETECTED/CONFIG, the same as the motion sensor. It does **not** advertise the following:
- 32 LED_FEEDBACK_CONFIG. There is no LED to drive, and leaving it out keeps
  the settings page clean.
- SUPPORT_START/SUPPORT_DATA. Leaving these out skips the audio capture and
  upload flow.
- MIC_SOUND_LEVEL. There is no live mic level, so test mode is unsupported.
- DEVICE_TEST. Test mode is unsupported.

## Gateway profile (`lora_gateway.py`)

- **New constants:**
  - `PROP_GLASS_BREAK_DETECTED = 33`, `PROP_GLASS_BREAK_CLEAR = 34`,
    `PROP_GLASS_BREAK_CONFIG = 35`.
  - PROPERTY_SIZES gets 33:1, 34:1, 35:2.
- **New profile:**
  - 44712 `USL-GlassBreak-US` / `usl-glassbreak`.
  - props: `_COMMON` + 33, 34, 35, 23, 24, 20, 21.
  - report: [33, 23, 20].
- `CONFIG_OF[33] = 35`:
  - A disabled sensor reports detected=0. Disarming with WHEN_ARMED therefore
    silences it, as on real hardware.
  - Re-enabling pushes 33 through the existing "affected detections" path. A
    latch set while disabled is dropped (see below), so arming never fires a
    stale alarm.
- **Latch semantics** (sensor entry fields `glass_break` for the HA raw state
  and `glass_break_latched` for the latch):
  - **HA off→on edge while enabled:** set the latch and push a report with 33.
    The edge is detected against the previous raw value, which is not a
    steady state. A sensor that is already "on" at startup or adoption does not
    latch.
  - **HA on→off:** no change. The latch holds until cleared, like the real
    sensor.
  - **Edge while disabled:** ignored. A real sensor with detection off hears
    nothing.
  - **Value of 33:** `latched and enabled`.
  - **PROPERTY_SET 34 with clear bit set:** clear the latch. Like the smoke
    commands, 34 is a momentary command:
    - It is not stored in `props`.
    - The echo replaces it with a GLASS_BREAK_DETECTED report (0).
    - The follow-up PROPERTY_REQUEST gets 0 even if HA is still "on". The
      clear must succeed, or Protect throws Conflict. Only a new off→on edge
      re-triggers.
  - **CONFIG 35 written with enabled=0:** also clears the latch. Protect sends
    this on disarm, when it has already ended the breach.
- **Default CONFIG:** `01 32` (enabled, sensitivity 50) until Protect writes
  one. 35 is stored and echoed like any other setting.
- **Unhandled input:** a CLEAR with requestSupport=1 is treated as a plain
  clear and logged. Nothing is uploaded.
- **Battery** uses the normal battery path (role or 100 %), not mains.

## HA link (`ha_link.py`)

- **LINKED_TYPES:** add `"glass_break": 44712,  # USL-GlassBreak-US`.
- **DEFINING_ROLES:** add `44712: ("primary",)`.
- **binary map:** add `44712: (("primary", "glass_break"), ("tamper", "tamper"))`.
  `read_device_state` stays stateless: it reports the raw HA value. Edge
  detection and latching happen in the gateway when it applies the new
  `glass_break` field. The gateway already sees old and new values, and that
  is where the push is triggered.
- **Online:** offline when the primary entity is unavailable. That is the
  existing defining-role rule.

## Admin template (`admin_server.py`)

The current template pre-dates this spec. Replace it with:

| role | label | required | matches |
|------|-------|----------|---------|
| primary | Glass break detected | yes | any binary_sensor whose entity id or name contains "glass" or "glassbreak" ("search all" lists every non-diagnostic, non-hidden binary_sensor) |
| motion | Motion detected | no | binary_sensor `motion` |
| tamper | Tamper | no | binary_sensor `tamper` |
| battery | Battery | no | sensor `battery` |
| signal | Signal strength | no, synthesizable | sensor `signal_strength` |

Kind-based picks (0.4.8) keep the dropdown short. The filter line and
single-select behaviour are unchanged.

## Firmware catalogue

Add `"usl-glassbreak": "st50h"` to `fw_catalog.PLATFORMS`. Firmware updates use
the same flow as the other st50h sensors.

## Version and rollout

- Bump VERSION to 0.5.0, because this adds a new device type.
- Deploy to the Proxmox host and have the user run the deploy script for the dev container. The prod container
  gets nothing until the user says it's baked.

## Test plan

**Local:**
- Profile and DEVICE_INFO advertise 33/34/35/20/21 with the right sizes.
- Off→on latches and reports 1. On→off still reports 1.
- CLEAR echoes 33=0. PROPERTY_REQUEST then returns 0 while HA is still on.
  The next off→on reports 1 again.
- CONFIG enabled=0 reports 0 and clears the latch. Edges while disabled are
  ignored. Re-enabling reports 0.
- Startup with HA already on does not latch.

**Dev container, Protect:**
- Adopt. The device shows as USL GlassBreak with schedule "When armed".
- Arm, flip the HA entity on, and check for the glass break event,
  notification and arm-profile breach.
- Clear in Protect. The clear succeeds with no "Retry" error, and the device
  returns to normal.
- Disarm, flip the entity, and check that no alarm fires.
- Set the schedule to Always, flip the entity, and check that the alarm fires
  while disarmed.
- Firmware update to the catalogue version.
- Remove from Protect, re-adopt, and check that the state carries over.

## Open questions

- The real device's advertised property list is unverified. Nobody has a
  capture, and superlink2mqtt only has the ID table. The list above is the
  minimum Protect needs. If Protect expects 32 (LED) in the settings page
  without it, add it with a default `01`.
- Sensitivity is stored but ignored, because HA gives us no analogue signal.
- Protect also has camera audio-detection glass break triggers
  (`audioAlarmGlassBreak`). Those are separate from this sensor and out of
  scope.
