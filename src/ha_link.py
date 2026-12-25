"""Links published SuperBridge devices (entity_map.json, edited in the admin
UI) to the virtual LoRa sensors lora_probe_server presents to Protect.

Each published door_window device becomes one USL-Entry sensor whose MAC is
derived from the device id, and whose entry/tamper/battery state follows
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

# superlink_type -> (Protect sysId, roles we follow). 44692 is USL-Entry-US
# (service.js module 38067, SENSOR_TYPES) - the only type we emulate so far.
LINKED_TYPES = {"door_window": 44692}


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


def linked_device(mac):
    mac = mac.replace(":", "").upper()
    return next((d for d in linked_devices() if d["mac"] == mac), None)


def _fetch_state(cfg, entity_id):
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/api/states/" + entity_id,
        headers={"Authorization": "Bearer " + cfg["token"]})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)["state"]


def _role_entity(roles, role):
    e = roles.get(role)
    return e if e and not e.startswith("__") else None


def read_device_state(cfg, device):
    """Sensor-state fields from HA. Roles whose entity is missing,
    unavailable or unknown are left out so the last good value stays."""
    roles, fields = device["roles"], {}
    for role, field in (("primary", "entry_open"), ("tamper", "tamper")):
        e = _role_entity(roles, role)
        if e:
            s = _fetch_state(cfg, e)
            if s in ("on", "off"):
                fields[field] = s == "on"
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
            if changed:
                self.log(f"  ha_link: {dev['name']} [{mac}] changed {changed}")
                self.on_change(mac, changed)
                self._last_beat[mac] = now
            elif now - self._last_beat.get(mac, now - HEARTBEAT_SECONDS) >= HEARTBEAT_SECONDS:
                self.on_heartbeat(mac)
                self._last_beat[mac] = now
