"""Links published SuperBridge devices (entity_map.json, edited in the admin
UI) to the virtual LoRa sensors lora_gateway presents to Protect.

Each published device becomes one USL sensor of its type (door_window ->
USL Entry, motion -> USL Motion, water_leak -> USL Environmental, smoke_co ->
USL Smoke) whose MAC is derived from the device id, and whose state follows
its mapped Home Assistant entities. HA is polled over REST (no WebSocket
library on the gateway); a changed value is written to sensor state and
pushed to Protect as an unsolicited PROPERTY_REPORT.
"""

import json
import threading
import time
import urllib.error
import urllib.request

HA_CONFIG_FILE = "/opt/superbridge/ha_config.json"
ENTITY_MAP_FILE = "/opt/superbridge/entity_map.json"

POLL_SECONDS = 2
HEARTBEAT_SECONDS = 300  # matches the REPORT_INTERVAL the sensor reports

# Locally administered (bit 1 of the first octet), "S" for SuperBridge,
# then the device's 8-hex-digit id: stable across restarts and renames.
MAC_PREFIX = "0253"

# superlink_type -> Protect sysId (service.js module 38067, SENSOR_TYPES).
LINKED_TYPES = {
    "door_window": 44692,  # USL-Entry-US
    "motion": 44707,       # USL-Motion-US
    "water_leak": 44690,   # USL-Environmental-US (leak is its LEAK_DETECTED)
    "smoke_co": 44694,     # USL-Smoke-US (smoke + CO alarms)
}

# Test sensors: advertised like published devices but backed by no HA
# entities; their state is set through lora_gateway's control endpoint.
# Remove an entry (and the sensor from Protect) once real devices exist.
TEST_SENSORS_FILE = "/opt/superbridge/test_sensors.json"


def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def device_mac(device):
    return (MAC_PREFIX + device["id"]).upper()


def linked_devices():
    """Published devices we can present, as [{mac, sysid, name, roles}]."""
    out = []
    for d in _load_json(ENTITY_MAP_FILE, {}).get("devices", []):
        sysid = LINKED_TYPES.get(d.get("superlink_type"))
        if not d.get("published") or sysid is None:
            continue
        if len(d.get("id", "")) != 8:
            continue
        out.append({"mac": device_mac(d), "sysid": sysid, "name": d.get("name", ""),
                    "roles": d.get("roles", {})})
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


def _fetch_state(cfg, entity_id):
    return _fetch(cfg, entity_id)[0]


def _role_entity(roles, role):
    e = roles.get(role)
    return e if e and not e.startswith("__") else None


def read_device_state(cfg, device):
    """Sensor-state fields from HA. Roles whose entity is missing,
    unavailable or unknown are left out so the last good value stays."""
    roles, fields, sysid = device["roles"], {}, device["sysid"]
    binary = {44692: (("primary", "entry_open"), ("tamper", "tamper")),
              44707: (("primary", "motion"), ("tamper", "tamper")),
              44690: (("primary", "leak"), ("leak_ext", "leak_ext")),
              44694: (("tamper", "tamper"), ("fault", "smoke_fault"),
                      ("co_fault", "co_fault"), ("clean", "smoke_clean"),
                      ("end_of_life", "smoke_eol"))}.get(sysid, ())
    binary += (("battery_low", "battery_low"),)
    for role, field in binary:
        e = _role_entity(roles, role)
        if e:
            s = _fetch_state(cfg, e)
            if s in ("on", "off"):
                fields[field] = s == "on"
    if sysid == 44694:
        # Protect keeps separate smoke and CO alarms. With a "co" entity,
        # primary is smoke; alone, primary's device_class picks the alarm.
        co_e = _role_entity(roles, "co")
        e = _role_entity(roles, "primary")
        if e:
            s, attrs = _fetch(cfg, e)
            if s in ("on", "off"):
                co = not co_e and attrs.get("device_class") in ("carbon_monoxide", "gas")
                fields["co" if co else "smoke"] = s == "on"
        if co_e:
            s = _fetch_state(cfg, co_e)
            if s in ("on", "off"):
                fields["co"] = s == "on"
    e = _role_entity(roles, "temperature") if sysid == 44690 else None
    if e:
        s, attrs = _fetch(cfg, e)
        try:
            t = float(s)
            if attrs.get("unit_of_measurement") == "\u00b0F":
                t = (t - 32) * 5 / 9
            fields["temp"] = round(t, 2)
        except ValueError:
            pass
    numeric = {44690: (("humidity", "humidity", 0, 100),
                       ("illuminance", "light", 0, 65535))}.get(sysid, ())
    for role, field, lo, hi in numeric:
        e = _role_entity(roles, role)
        if e:
            try:
                fields[field] = max(lo, min(hi, round(float(_fetch_state(cfg, e)))))
            except (TypeError, ValueError):
                pass
    e = _role_entity(roles, "button") if sysid == 44692 else None
    if e:
        s = _fetch_state(cfg, e)
        if s not in (None, "unavailable", "unknown"):
            fields["button_state"] = s
    e = _role_entity(roles, "battery")
    if e:
        s = _fetch_state(cfg, e)
        try:
            fields["battery"] = max(0, min(100, round(float(s))))
        except ValueError:
            pass
    return fields


class HALink:
    """Polls HA for every linked device; calls on_change(mac, fields) with
    the fields that changed, and on_heartbeat(mac) every HEARTBEAT_SECONDS.
    current(mac) returns the sensor's stored state, so a restart doesn't
    re-push values Protect already has."""

    def __init__(self, current, on_change, on_heartbeat, log):
        self.current, self.on_change, self.on_heartbeat, self.log = (
            current, on_change, on_heartbeat, log)
        self._errors = {}
        self._last_beat = {}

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
        now = time.monotonic()
        for dev in linked_devices():
            mac = dev["mac"]
            try:
                fields = read_device_state(cfg, dev)
            except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
                if self._errors.get(mac) != repr(e):
                    self.log(f"  ha_link: {dev['name']} [{mac}] HA read failed: {e!r}")
                    self._errors[mac] = repr(e)
                continue
            if mac in self._errors:
                self.log(f"  ha_link: {dev['name']} [{mac}] HA read recovered")
                del self._errors[mac]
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
                self._last_beat[mac] = now
            elif now - self._last_beat.get(mac, now - HEARTBEAT_SECONDS) >= HEARTBEAT_SECONDS:
                self.on_heartbeat(mac)
                self._last_beat[mac] = now
