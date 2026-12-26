"""Links published SuperBridge devices (entity_map.json, edited in the admin
UI) to the virtual LoRa sensors lora_gateway presents to Protect.

Each published device becomes one USL sensor of its type (door_window ->
USL Entry, motion -> USL Motion, water_leak -> USL Environmental, smoke_co ->
USL Smoke, siren -> USL Siren) whose MAC is derived from the device id, and whose state follows
its mapped Home Assistant entities. HA is polled over REST (no WebSocket
library on the gateway); a changed value is written to sensor state and
pushed to Protect as an unsolicited PROPERTY_REPORT.
"""

import json
import threading
import time
import urllib.error
import urllib.request
import sb_config

HA_CONFIG_FILE = sb_config.data_path("ha_config.json")
ENTITY_MAP_FILE = sb_config.data_path("entity_map.json")

POLL_SECONDS = 2

# Locally administered (bit 1 of the first octet), "S" for SuperBridge,
# then the device's 8-hex-digit id: stable across restarts and renames.
MAC_PREFIX = "0253"

# superlink_type -> Protect sysId (service.js module 38067, SENSOR_TYPES).
LINKED_TYPES = {
    "door_window": 44692,  # USL-Entry-US
    "motion": 44707,       # USL-Motion-US
    "water_leak": 44690,   # USL-Environmental-US (leak is its LEAK_DETECTED)
    "smoke_co": 44694,     # USL-Smoke-US (smoke + CO alarms)
    "siren": 44698,        # USL-Siren-US (played on HA speakers, siren.py)
    "glass_break": 44712,  # USL-GlassBreak-US (latched until cleared in Protect)
}

# Test sensors: advertised like published devices but backed by no HA
# entities; their state is set through lora_gateway's control endpoint.
# Remove an entry (and the sensor from Protect) once real devices exist.
TEST_SENSORS_FILE = sb_config.data_path("test_sensors.json")


def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def device_mac(device):
    return (MAC_PREFIX + device["id"]).upper()


def linked_devices():
    """Published devices we can present, as [{mac, sysid, name, roles, volumes, colors, intervals}]."""
    out = []
    for d in _load_json(ENTITY_MAP_FILE, {}).get("devices", []):
        sysid = LINKED_TYPES.get(d.get("superlink_type"))
        if not d.get("published") or sysid is None:
            continue
        if len(d.get("id", "")) != 8:
            continue
        out.append({"mac": device_mac(d), "sysid": sysid, "name": d.get("name", ""),
                    "roles": d.get("roles", {}), "volumes": d.get("volumes", {}),
                    "colors": d.get("colors", {}), "intervals": d.get("intervals", {})})
    return out


def test_sensors():
    """[{mac, sysid, name}] from TEST_SENSORS_FILE, known sysIds only."""
    out = []
    for e in _load_json(TEST_SENSORS_FILE, {}).get("sensors", []):
        mac = str(e.get("mac", "")).replace(":", "").upper()
        if len(mac) == 12 and e.get("sysid") in LINKED_TYPES.values():
            out.append({"mac": mac, "sysid": e["sysid"], "name": e.get("name", "")})
    return out


def linked_device(mac):
    mac = mac.replace(":", "").upper()
    return next((d for d in linked_devices() if d["mac"] == mac), None)


def _fetch(cfg, entity_id):
    """(state, attributes) of an entity."""
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/api/states/" + entity_id,
        headers={"Authorization": "Bearer " + cfg["token"]})
    with urllib.request.urlopen(req, timeout=5) as r:
        obj = json.load(r)
    return obj["state"], obj.get("attributes", {})


# Roles that make a sensor what it is. A sensor goes offline in Protect when
# every one of its mapped defining roles is unavailable: a real sensor whose
# sensing has died stops reporting. Other roles (tamper, battery, button,
# faults) hold their last good value instead.
DEFINING_ROLES = {
    44692: ("primary",),                                   # contact
    44707: ("primary",),                                   # motion
    44694: ("primary", "co"),                              # smoke, CO
    44690: ("primary", "leak_ext", "temperature", "humidity", "illuminance"),
    44698: ("primary", "siren"),                           # speakers, HA siren
    44712: ("primary",),                                   # glass break
}
UNAVAILABLE = (None, "unavailable", "unknown")
# Garage door cover state -> contact open. A moving door is not secure.
COVER_OPEN = {"closed": False, "open": True, "opening": True, "closing": True}
# Synthetic temperature for a freeze binary_sensor in the temperature role.
FREEZE_TEMP_C = 1.67      # 35 °F
NO_FREEZE_TEMP_C = 15.56  # 60 °F


class _Reader:
    """Fetches a device's role entities, noting which roles HA has no value
    for: state unavailable or unknown, or the entity missing (404)."""

    def __init__(self, cfg):
        self.cfg, self.mapped, self.down = cfg, set(), set()

    def fetch(self, role, entity_id):
        """(state, attributes), or (None, {}) when unavailable."""
        self.mapped.add(role)
        try:
            state, attrs = _fetch(self.cfg, entity_id)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            state, attrs = None, {}
        if state in UNAVAILABLE:
            self.down.add(role)
            return None, {}
        return state, attrs


def _role_entity(roles, role):
    e = roles.get(role)
    return e if e and not e.startswith("__") else None


def device_online(sysid, mapped, down):
    """False when every mapped defining role is unavailable."""
    defining = [r for r in DEFINING_ROLES.get(sysid, ()) if r in mapped]
    return not defining or any(r not in down for r in defining)


def read_device_state(cfg, device):
    """(fields, online) from HA. Roles whose entity is missing, unavailable
    or unknown are left out of fields so the last good value stays; online
    is False when all of the device's defining roles are."""
    roles, fields, sysid = device["roles"], {}, device["sysid"]
    r = _Reader(cfg)
    binary = {44692: (("primary", "entry_open"), ("tamper", "tamper")),
              44707: (("primary", "motion"), ("tamper", "tamper")),
              # Raw HA state; lora_gateway latches the off -> on edge.
              44712: (("primary", "glass_break"), ("motion", "motion"), ("tamper", "tamper")),
              44690: (("primary", "leak"), ("leak_ext", "leak_ext")),
              44694: (("tamper", "tamper"), ("fault", "smoke_fault"),
                      ("co_fault", "co_fault"), ("clean", "smoke_clean"),
                      ("end_of_life", "smoke_eol"))}.get(sysid, ())
    binary += (("battery_low", "battery_low"),)
    for role, field in binary:
        e = _role_entity(roles, role)
        if e:
            s, _ = r.fetch(role, e)
            if s in ("on", "off"):
                fields[field] = s == "on"
            elif e.startswith("cover.") and s in COVER_OPEN:
                # Garage door opener: anything but fully closed is open.
                fields[field] = COVER_OPEN[s]
    if sysid == 44694:
        # Protect keeps separate smoke and CO alarms. With a "co" entity,
        # primary is smoke; alone, primary's device_class picks the alarm.
        co_e = _role_entity(roles, "co")
        e = _role_entity(roles, "primary")
        if e:
            s, attrs = r.fetch("primary", e)
            if s in ("on", "off"):
                co = not co_e and attrs.get("device_class") in ("carbon_monoxide", "gas")
                fields["co" if co else "smoke"] = s == "on"
        if co_e:
            s, _ = r.fetch("co", co_e)
            if s in ("on", "off"):
                fields["co"] = s == "on"
    e = _role_entity(roles, "temperature") if sysid == 44690 else None
    if e and e.startswith("binary_sensor."):
        # Freeze sensor, no thermometer: report a reading on the matching side
        # of typical freeze trip points (Ring trips below ~40 °F), so Protect
        # thresholds between the two values follow the freeze state.
        s, _ = r.fetch("temperature", e)
        if s in ("on", "off"):
            fields["temp"] = FREEZE_TEMP_C if s == "on" else NO_FREEZE_TEMP_C
    elif e:
        s, attrs = r.fetch("temperature", e)
        try:
            t = float(s)
            if attrs.get("unit_of_measurement") == "\u00b0F":
                t = (t - 32) * 5 / 9
            fields["temp"] = round(t, 2)
        except (TypeError, ValueError):
            pass
    numeric = {44690: (("humidity", "humidity", 0, 100),
                       ("illuminance", "light", 0, 65535))}.get(sysid, ())
    for role, field, lo, hi in numeric:
        e = _role_entity(roles, role)
        if e:
            try:
                fields[field] = max(lo, min(hi, round(float(r.fetch(role, e)[0]))))
            except (TypeError, ValueError):
                pass
    e = _role_entity(roles, "button") if sysid == 44692 else None
    if e:
        s, _ = r.fetch("button", e)
        if s is not None:
            fields["button_state"] = s
    if sysid == 44698:
        # Siren: no state, only availability. Speakers are a comma list; the
        # role is down only when every speaker is.
        players = [p.strip() for p in (roles.get("primary") or "").split(",")
                   if p.strip() and not p.strip().startswith("__")]
        if players:
            up = 0
            for p in players:
                one = _Reader(cfg)
                one.fetch("primary", p)
                up += not one.down
            r.mapped.add("primary")
            if not up:
                r.down.add("primary")
        # HA sirens likewise: down only when every one is.
        sirens = [p.strip() for p in (roles.get("siren") or "").split(",")
                  if p.strip() and not p.strip().startswith("__")]
        if sirens:
            up = 0
            for p in sirens:
                one = _Reader(cfg)
                one.fetch("siren", p)
                up += not one.down
            r.mapped.add("siren")
            if not up:
                r.down.add("siren")
        return fields, device_online(sysid, r.mapped, r.down), sorted(r.down)
    e = _role_entity(roles, "battery")
    if e:
        s, _ = r.fetch("battery", e)
        try:
            fields["battery"] = max(0, min(100, round(float(s))))
        except (TypeError, ValueError):
            pass
    return fields, device_online(sysid, r.mapped, r.down), sorted(r.down)


class HALink:
    """Polls HA for every linked device; calls on_change(mac, fields) with
    the fields that changed, and on_availability(mac, online) when a device
    goes offline or comes back: all its defining entities unavailable, or HA
    unreachable. Periodic reports are lora_gateway's job.
    current(mac) returns the sensor's stored state, so a restart doesn't
    re-push values Protect already has."""

    def __init__(self, current, on_change, on_availability, log):
        self.current, self.on_change, self.on_availability, self.log = (
            current, on_change, on_availability, log)
        self._errors = {}
        self._online = {}

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                self.poll_once()
            except Exception as e:  # never let the poller die
                self.log(f"  ha_link: poll failed: {e!r}")
            time.sleep(POLL_SECONDS)

    def poll_once(self):
        cfg = _load_json(HA_CONFIG_FILE, {})
        if not cfg.get("base_url") or not cfg.get("token"):
            return
        for dev in linked_devices():
            mac = dev["mac"]
            try:
                fields, online, down = read_device_state(cfg, dev)
            except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
                # HA unreachable (or refusing us): nothing this sensor would
                # report is real, so it goes offline.
                if self._errors.get(mac) != repr(e):
                    self.log(f"  ha_link: {dev['name']} [{mac}] HA read failed: {e!r}")
                    self._errors[mac] = repr(e)
                self._set_online(dev, False, f"HA read failed: {e!r}")
                continue
            if mac in self._errors:
                self.log(f"  ha_link: {dev['name']} [{mac}] HA read recovered")
                del self._errors[mac]
            # Fields first, so a sensor coming back reports current values.
            # Changes while offline are stored but not pushed.
            stored = self.current(mac)
            changed = {k: v for k, v in fields.items() if stored.get(k) != v}
            if "button_state" in changed and stored.get("button_state") is not None:
                # binary_sensor: a press is off -> on. event / input_button /
                # button: the state is the last press time, so any change is one.
                new = changed["button_state"]
                changed["button"] = new == "on" if new in ("on", "off") else True
            if changed:
                self.log(f"  ha_link: {dev['name']} [{mac}] changed {changed}")
                self.on_change(mac, changed)
            self._set_online(dev, online, f"unavailable roles {down}" if down else "")

    def _set_online(self, dev, online, why):
        mac = dev["mac"]
        if self._online.get(mac, True) == online:
            self._online[mac] = online
            return
        self._online[mac] = online
        self.log(f"  ha_link: {dev['name']} [{mac}] "
                 + (f"OFFLINE ({why}): reports stop, Protect marks it offline "
                    "after 3 report intervals" if not online else "back ONLINE"))
        self.on_availability(mac, online)
