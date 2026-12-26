# Garage door covers as Entry sensors; Environmental sensors without a leak entity

Status: implemented on `feature/garage-cover-env-sensor` (2026-12-26)

## Goals

1. A garage door opener's `cover` entity (for example ratgdo's
   `cover.garage_*_door`) can be the contact state of an Entry sensor.
   No other cover can: window treatments, blinds, shades, awnings and
   gates are excluded.
2. An Environmental sensor can be published with any one of leak,
   external leak, temperature, humidity or ambient light. This unlocks
   temperature-only sensors (freezer, fridge) and room climate sensors
   (temperature, humidity, lux). Today the leak role is marked required.

## Non-goals

- Covers other than `device_class: garage`. Gates (`device_class: gate`)
  are left out for now.
- Hiding readings with no mapped entity from Protect. Leak, humidity and
  light are advertised by every Environmental sensor, as on real hardware;
  unmapped ones report placeholder values (dry, 45 %, 100 lux). That is
  today's behaviour for humidity and light, and leak now joins it. A
  per-device property profile could hide them later.
- Renaming the stored `water_leak` type key (it is in `entity_map.json`).

## Design

### Garage door covers (Entry, sysId 44692)

- `admin_server.SUPERLINK_TEMPLATES["door_window"]["roles"]["primary"]`
  match adds `("cover", {"garage"})`. `role_match` already filters by
  domain plus device_class, so only covers HA classes as garage are
  offered.
- `ha_link.read_device_state`: when the Entry primary entity is in the
  `cover.` domain, map its state to `entry_open`:
  `closed` → False; `open`, `opening`, `closing` → True (a moving door is
  not secure). Any other state is ignored, so the last good value holds.
  `unavailable`/`unknown` already mark the role down, so the sensor goes
  offline as with any contact sensor.
- No change to `lora_gateway`. ENTRY_DETECTED is already reported from
  `entry_open`, and the heartbeat already covers every Entry sensor
  (`all_sensors()`), as required.

### Environmental sensor without leak (sysId 44690)

- Leak `primary` becomes `required: False`.
- Templates may declare `require_any`: role keys of which at least one
  must be mapped. Environmental: `primary`, `leak_ext`, `temperature`,
  `humidity`, `illuminance`.
- Validation, new in `admin_server`: `missing_roles(type, roles)` returns
  the problems for a device: required roles with nothing mapped, or a
  `require_any` group with nothing mapped. Create and update reject a
  **published** device with problems (400, with the error message); drafts
  may stay incomplete. The UI shows the error instead of reloading
  silently, and shows the "at least one of" rule above the role list.
- `ha_link` needs no change. Unmapped roles are skipped, and
  `device_online` already counts only the defining roles that are mapped.
  With no leak entity, `leak` is never set and LEAK_DETECTED reports dry.

## Rollout

Test on the dev container first. Check: a garage cover Entry sensor follows the door
(including opening/closing), and a temperature-only Environmental sensor
adopts, reports temperature, and keeps `lastSeen` advancing past one
report interval. The prod container only after the user calls it baked.
