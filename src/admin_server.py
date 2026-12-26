#!/usr/bin/env python3
"""SuperBridge admin web UI: connect to Home Assistant, enumerate its entities,
and assemble virtual SuperLink devices out of them.

A real SuperLink sensor (entry/motion/leak/smoke/etc.) reports several
properties at once - primary state, battery, signal, sometimes tamper or
temperature. Those properties don't have to come from the same HA device, so
the mapping model here is: a *virtual SuperLink device* with named role slots,
each slot filled by picking one HA entity. Entities that cannot fill any role
of any SuperLink type (e.g. backup-manager sensors, sun almanac sensors,
voltage/energy sensors) are excluded from consideration entirely, not just
filtered by domain.

Workflow is device-first: the user names a virtual device (e.g. "Front
Door") and picks its SuperLink type, then for each role slot the candidate
HA entities are ranked by how well their entity_id/friendly_name match the
device name ("front", "door" -> binary_sensor.front_door_contact ranks over
binary_sensor.garage_door_contact). "Desired entity not shown here" expands
to the full role-matching list, unranked.

Pure stdlib http.server + requests (for the HA REST calls) - no other deps.

Config/state files (all in the data dir, /opt/superbridge or /data, same convention as
ws_client.py's state.json):
  ha_config.json  -> {"base_url": "...", "token": "..."}
  entity_map.json -> {"devices": [{"id","name","superlink_type","published": bool,
                                   "roles": {role: entity_id|"__synthetic__"|null}}]}

"published" gates whether ws_client.py advertises a device to Protect - lets a
device be built and tested as a draft before it goes live.
"""
import json
import os
import re
import html
import threading
import time
import uuid
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

import sb_config

HA_CONFIG_FILE = sb_config.data_path("ha_config.json")
ENTITY_MAP_FILE = sb_config.data_path("entity_map.json")
CHIME_CONFIG_FILE = sb_config.data_path("chime.json")
CHIME_STATE_FILE = sb_config.data_path("chime_state.json")
PORT = sb_config.port("ADMIN_PORT")
# The HA add-on shares the host's network, so the admin port is on the LAN:
# it only answers the Supervisor's ingress proxy there.
ALLOW = set(filter(None, sb_config.env("ADMIN_ALLOW", "").replace(",", " ").split()))

# Sentinel role value meaning "no HA entity backs this slot - synthesize a
# plausible value instead" (only offered for roles with "synthesizable": True,
# e.g. signal strength, so Protect always sees a complete-looking device).
SYNTHETIC = "__synthetic__"

# Each SuperLink device type's role slots. "match" lists (ha_domain, device_classes)
# pairs an HA entity must satisfy to fill that role; device_classes=None means any
# device_class in that domain qualifies (e.g. a media_player for a siren).
# The chime is not a SuperLink sensor: it has its own page (/chime, chime.json).
SUPERLINK_TEMPLATES = {
    "door_window": {
        "label": "Entry Sensor (door/window)",
        "roles": {
            "primary": {"label": "Contact state", "required": True,
                        # A garage door opener's cover (e.g. ratgdo) counts;
                        # other covers (blinds, shades, gates) do not.
                        "match": [("binary_sensor", {"door", "window", "garage_door", "opening"}),
                                  ("cover", {"garage"})]},
            "tamper": {"label": "Tamper", "required": False,
                       "match": [("binary_sensor", {"tamper"})]},
            # Protect raises a "button pressed" trigger. A binary_sensor
            # presses on off -> on; an event/button entity on every new state.
            "button": {"label": "Button press", "required": False,
                       "match": [("event", None), ("input_button", None), ("button", None),
                                 ("binary_sensor", None)]},
            "battery": {"label": "Battery", "required": False,
                        "match": [("sensor", {"battery"})]},
            "battery_low": {"label": "Battery low (only if no battery % entity)", "required": False,
                            "match": [("binary_sensor", {"battery"})]},
            "signal": {"label": "Signal strength", "required": False, "synthesizable": True,
                       "match": [("sensor", {"signal_strength"})]},
        },
    },
    "motion": {
        "label": "Motion Sensor",
        "roles": {
            "primary": {"label": "Motion detected", "required": True,
                        "match": [("binary_sensor", {"motion"})]},
            "tamper": {"label": "Tamper", "required": False,
                       "match": [("binary_sensor", {"tamper"})]},
            "battery": {"label": "Battery", "required": False,
                        "match": [("sensor", {"battery"})]},
            "battery_low": {"label": "Battery low (only if no battery % entity)", "required": False,
                            "match": [("binary_sensor", {"battery"})]},
            "signal": {"label": "Signal strength", "required": False, "synthesizable": True,
                       "match": [("sensor", {"signal_strength"})]},
        },
    },
    "water_leak": {
        "label": "Environmental Sensor (leak/temperature/humidity/light)",
        # Any one reading is enough: a freezer thermometer needs no leak
        # entity. Unmapped readings report placeholders (lora_gateway).
        "require_any": ("primary", "leak_ext", "temperature", "humidity", "illuminance"),
        "roles": {
            "primary": {"label": "Leak detected", "required": False,
                        "match": [("binary_sensor", {"moisture"})]},
            "leak_ext": {"label": "Leak detected (external probe)", "required": False,
                         "match": [("binary_sensor", {"moisture"})]},
            # A freeze binary_sensor (device_class cold, e.g. Ring flood/freeze)
            # stands in for a thermometer with synthetic readings (ha_link).
            "temperature": {"label": "Temperature (or freeze sensor)", "required": False,
                            "match": [("sensor", {"temperature"}),
                                      ("binary_sensor", {"cold"})]},
            "humidity": {"label": "Humidity", "required": False,
                         "match": [("sensor", {"humidity"})]},
            "illuminance": {"label": "Ambient light (lux)", "required": False,
                            "match": [("sensor", {"illuminance"})]},
            "battery": {"label": "Battery", "required": False,
                        "match": [("sensor", {"battery"})]},
            "battery_low": {"label": "Battery low (only if no battery % entity)", "required": False,
                            "match": [("binary_sensor", {"battery"})]},
            "signal": {"label": "Signal strength", "required": False, "synthesizable": True,
                       "match": [("sensor", {"signal_strength"})]},
        },
    },
    "smoke_co": {
        "label": "Smoke/CO Sensor",
        "roles": {
            # Protect raises smoke and CO as separate alarms. Map a separate
            # CO entity to "co"; with only "primary", its device_class decides.
            "primary": {"label": "Smoke detected", "required": True,
                        "match": [("binary_sensor", {"smoke", "gas", "carbon_monoxide"})]},
            "co": {"label": "CO detected", "required": False,
                   "match": [("binary_sensor", {"carbon_monoxide", "gas"})]},
            "tamper": {"label": "Tamper", "required": False,
                       "match": [("binary_sensor", {"tamper"})]},
            # Protect's smoke troubles (SMOKE_STATUS trouble flags).
            "fault": {"label": "Smoke sensor fault", "required": False,
                      "match": [("binary_sensor", {"problem"})]},
            "co_fault": {"label": "CO sensor fault", "required": False,
                         "match": [("binary_sensor", {"problem"})]},
            "clean": {"label": "Clean sensor warning", "required": False,
                      "match": [("binary_sensor", {"problem"})]},
            "end_of_life": {"label": "End of life", "required": False,
                            "match": [("binary_sensor", {"problem"})]},
            "battery": {"label": "Battery", "required": False,
                        "match": [("sensor", {"battery"})]},
            "battery_low": {"label": "Battery low (only if no battery % entity)", "required": False,
                            "match": [("binary_sensor", {"battery"})]},
            "signal": {"label": "Signal strength", "required": False, "synthesizable": True,
                       "match": [("sensor", {"signal_strength"})]},
        },
    },
    "glass_break": {
        "label": "Glass Break Sensor",
        "roles": {
            # Integrations give glass break sensors no common device_class
            # (sound, vibration, safety, tamper, none), so the name decides:
            # only entities called glass are listed ("search all" lists every
            # binary sensor that isn't diagnostic or hidden).
            "primary": {"label": "Glass break detected", "required": True,
                        "match": [("binary_sensor", None)], "pick": "glass"},
            # The real unit has a PIR too; Protect raises its motion events.
            "motion": {"label": "Motion detected", "required": False,
                       "match": [("binary_sensor", {"motion"})]},
            "tamper": {"label": "Tamper", "required": False,
                       "match": [("binary_sensor", {"tamper"})]},
            "battery": {"label": "Battery", "required": False,
                        "match": [("sensor", {"battery"})]},
            "battery_low": {"label": "Battery low (only if no battery % entity)", "required": False,
                            "match": [("binary_sensor", {"battery"})]},
            "signal": {"label": "Signal strength", "required": False, "synthesizable": True,
                       "match": [("sensor", {"signal_strength"})]},
        },
    },
    "siren": {
        # Protect sounds a USL Siren; SuperBridge plays a tone synthesized from
        # Protect's melody on the speakers, and drives the optional HA siren
        # and strobe light (siren.py).
        "label": "Siren (speakers / HA siren)",
        "require_any": ("primary", "siren"),
        "roles": {
            # volume: each checked speaker gets a max-volume slider, seeded
            # from its current level (stored in the device's "volumes").
            # test: the admin shows a button that tries the role out
            # (siren.test); color: a colour picker when the light can do RGB.
            "primary": {"label": "Speakers", "required": False, "multi": True, "volume": True,
                        "test": "sound", "match": [("media_player", None)]},
            # Integrations expose a siren either in the siren domain (ZHA,
            # Z-Wave JS, MQTT siren, Ring cameras) or as a plain switch
            # (ring-mqtt, Konnected, deCONZ). Never an alarm panel: triggering
            # one can dispatch monitoring.
            # pick: which entities are listed (see pick_entity): sirens and
            # lights by kind, never config/diagnostic or hidden entities,
            # and never infrastructure a strobe would power-cycle. rank:
            # False lists the whole picked pool instead of ranking it by the
            # device's name, which says nothing about which siren or light.
            "siren": {"label": "HA siren (siren or switch)", "required": False, "multi": True,
                      "pick": "siren", "rank": False,
                      "match": [("siren", None), ("switch", None)],
                      "prefer": ("siren", {"siren", "alarm", "bell", "horn", "buzzer", "klaxon"})},
            "light": {"label": "Strobe light (light, light switch or outlet)", "required": False, "multi": True,
                      "test": "strobe", "color": True, "interval": True,
                      "pick": "strobe", "rank": False,
                      "prefer": ("light", {"strobe", "flood", "floodlight"}),
                      "match": [("light", None), ("switch", None)]},
        },
    },
}


def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def load_ha_config():
    return _load_json(HA_CONFIG_FILE, {"base_url": "", "token": ""})


def save_ha_config(cfg):
    _save_json(HA_CONFIG_FILE, cfg)


def load_devices():
    return _load_json(ENTITY_MAP_FILE, {"devices": []})["devices"]


def save_devices(devices):
    _save_json(ENTITY_MAP_FILE, {"devices": devices})


def fetch_ha_states(cfg):
    base_url = cfg["base_url"].rstrip("/")
    resp = requests.get(
        f"{base_url}/api/states",
        headers={"Authorization": f"Bearer {cfg['token']}", "Content-Type": "application/json"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def check_ha_connection(cfg):
    base_url = cfg["base_url"].rstrip("/")
    resp = requests.get(
        f"{base_url}/api/",
        headers={"Authorization": f"Bearer {cfg['token']}"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def role_match(entity_id, attrs, role_matchers):
    domain = entity_id.split(".", 1)[0]
    device_class = attrs.get("device_class")
    for want_domain, want_classes in role_matchers:
        if domain == want_domain and (want_classes is None or device_class in want_classes):
            return True
    return False


def matching_roles(entity_id, attrs):
    """Every (superlink_type, role_key) this entity could fill, across all
    templates. Empty means the entity cannot represent any part of any
    SuperLink device."""
    out = []
    state = {"entity_id": entity_id, "attributes": attrs}
    for st, tmpl in SUPERLINK_TEMPLATES.items():
        for role_key, role in tmpl["roles"].items():
            if role_match(entity_id, attrs, role["match"]) and (
                    not role.get("pick") or pick_entity(role["pick"], state, {})):
                out.append((st, role_key))
    return out


def role_candidates(states, superlink_type, role_key):
    role = SUPERLINK_TEMPLATES[superlink_type]["roles"][role_key]
    return [s for s in states if role_match(s["entity_id"], s.get("attributes", {}), role["match"])]


def tokenize(text):
    return set(t for t in re.split(r"[^a-z0-9]+", text.lower()) if t)


def rank_candidates(pool, name):
    """Rank a role's candidate pool by relevance to a device name. Returns
    (ordered_list, filtered) - filtered is True when the order reflects a
    real name match, False when it fell back to the full pool (no name
    given, or nothing in the pool matched any name token)."""
    tokens = tokenize(name)
    if not tokens:
        return sorted(pool, key=lambda s: s["entity_id"]), False
    scored = []
    for s in pool:
        attrs = s.get("attributes", {})
        haystack = tokenize(f"{s['entity_id']} {attrs.get('friendly_name', '')}")
        score = len(tokens & haystack)
        if score:
            scored.append((score, s))
    if not scored:
        return sorted(pool, key=lambda s: s["entity_id"]), False
    scored.sort(key=lambda x: (-x[0], x[1]["entity_id"]))
    return [s for _, s in scored], True


def preferred_first(ordered, prefer):
    """Stable-sort a role's likely entities to the front: those in the
    preferred domain or with a preferred word in their id or name (the
    switch domain holds far more than sirens)."""
    if not prefer:
        return ordered
    domain, words = prefer
    def likely(s):
        if s["entity_id"].split(".", 1)[0] == domain:
            return True
        attrs = s.get("attributes", {})
        return bool(words & tokenize(f"{s['entity_id']} {attrs.get('friendly_name', '')}"))
    return sorted(ordered, key=lambda s: not likely(s))


def split_role(value):
    """Entities in a role value: one entity id, or a comma list for a
    multi role. SYNTHETIC is not an entity."""
    return [e for e in (p.strip() for p in str(value or "").split(","))
            if e and e != SYNTHETIC]


def build_in_use(devices):
    in_use = {}
    for d in devices:
        for role_key, value in d["roles"].items():
            for entity_id in split_role(value):
                in_use.setdefault(entity_id, []).append(f"{d['name']} / {role_key}")
    return in_use


# Picking sirens and strobe lights. The switch domain holds everything from
# appliance settings to breakers, so a switch is listed only when its name
# says siren (or light/plug), and some are never listed: switching a PDU
# outlet or a breaker every 3 s takes down whatever it powers, and a panic
# switch dispatches help.
SIREN_WORDS = {"siren", "sirens", "horn", "buzzer", "klaxon", "bell"}
STROBE_WORDS = {"light", "lights", "lamp", "lamps", "strobe", "flood", "floodlight",
                "bulb", "sconce", "lantern", "beacon", "plug", "socket", "outlet", "outlets"}
NEVER_WORDS = {"panic", "breaker", "pdu", "ups", "usb", "poe"}
NEVER_PLATFORMS = {"unifi", "unifiprotect", "span_panel", "span_ebus"}
INDICATOR_WORDS = {"indicator", "ledbar"}  # switch status LEDs, not lamps
GLASS_WORDS = {"glass", "glassbreak"}


def pick_entity(pick, state, reg, wide=False):
    """Whether an entity belongs in a picked role. reg is its registry
    entry (category, platform, hidden), or {} when unknown. wide is the
    "search all entities" view: only the never-rules apply."""
    if reg.get("category") or reg.get("hidden"):
        return False
    eid = state["entity_id"]
    domain = eid.split(".", 1)[0]
    words = tokenize(f"{eid} {state.get('attributes', {}).get('friendly_name', '')}")
    if words & NEVER_WORDS or (domain == "switch" and reg.get("platform") in NEVER_PLATFORMS):
        return False
    if wide:
        return True
    if pick == "siren":
        return domain == "siren" or bool(words & SIREN_WORDS)
    if pick == "glass":
        return bool(words & GLASS_WORDS)
    if pick == "strobe":
        if domain == "light":
            return not words & INDICATOR_WORDS
        return bool(words & STROBE_WORDS)
    return True


# HA's entity registry changes only when integrations add entities, so the
# lookup is cached. If HA's websocket fails, the name rules still apply and
# the lookup is retried sooner.
REGISTRY_TTL_SECONDS = 300
REGISTRY_RETRY_SECONDS = 60
_registry = {"at": 0.0, "ttl": 0, "map": {}}
_registry_lock = threading.Lock()


def entity_registry(cfg):
    now = time.time()
    with _registry_lock:
        if now - _registry["at"] < _registry["ttl"]:
            return _registry["map"]
        try:
            import ha_registry  # deferred: only the candidate API needs it
            _registry.update(map=ha_registry.entity_display(cfg), ttl=REGISTRY_TTL_SECONDS)
        except Exception as e:  # noqa: BLE001
            print(f"entity registry unavailable: {e!r}", flush=True)
            _registry.update(ttl=REGISTRY_RETRY_SECONDS)
        _registry["at"] = now
        return _registry["map"]


def candidate_json(states, superlink_type, role_key, name, show_all, devices, registry=None):
    role = SUPERLINK_TEMPLATES[superlink_type]["roles"][role_key]
    pool = role_candidates(states, superlink_type, role_key)
    if role.get("pick"):
        registry = registry or {}
        pool = [s for s in pool
                if pick_entity(role["pick"], s, registry.get(s["entity_id"], {}), show_all)]
    in_use = build_in_use(devices)
    if show_all or role.get("rank") is False:
        ordered, filtered = sorted(pool, key=lambda s: s["entity_id"]), False
        ordered = preferred_first(ordered, role.get("prefer"))
    else:
        ordered, filtered = rank_candidates(pool, name)
        ordered = preferred_first(ordered, role.get("prefer"))[:25]
    out = []
    if role.get("synthesizable"):
        out.append({
            "entity_id": SYNTHETIC,
            "friendly_name": "Synthetic - no HA entity, always report a strong/healthy value",
            "state": "n/a",
            "in_use": [],
        })
    for s in ordered:
        eid = s["entity_id"]
        attrs = s.get("attributes", {})
        out.append({
            "entity_id": eid,
            "friendly_name": attrs.get("friendly_name", eid),
            "state": s.get("state", ""),
            "in_use": in_use.get(eid, []),
            "volume": current_volume(s),
            "color": supports_color(s),
        })
    return {"candidates": out, "filtered": filtered, "total_available": len(pool),
            "unranked": role.get("rank") is False,
            "complete": bool(show_all or role.get("rank") is False)}


def current_volume(state):
    """A media player's current volume as 0-100, or None when it reports
    none (off or unavailable)."""
    if not state["entity_id"].startswith("media_player."):
        return None
    level = state.get("attributes", {}).get("volume_level")
    try:
        return max(0, min(100, round(float(level) * 100)))
    except (TypeError, ValueError):
        return None


COLOR_MODES = {"hs", "xy", "rgb", "rgbw", "rgbww"}
HEX_COLOR = re.compile(r"#[0-9a-f]{6}")


def supports_color(state):
    """Whether an HA light can be set to an RGB colour (same test as siren.py)."""
    if not state["entity_id"].startswith("light."):
        return False
    modes = state.get("attributes", {}).get("supported_color_modes") or []
    return bool(COLOR_MODES & set(modes))


def colors_from_form(superlink_type, form, roles):
    """{role_key: "#rrggbb"} from color_<key> fields of colour roles that
    have an entity mapped; blank means keep the light's own colour."""
    out = {}
    for role_key, role in SUPERLINK_TEMPLATES[superlink_type]["roles"].items():
        val = form.get(f"color_{role_key}", "").strip().lower()
        if role.get("color") and roles.get(role_key) and HEX_COLOR.fullmatch(val):
            out[role_key] = val
    return out


# Strobe flash interval, same rule as siren.flash_seconds (siren.py needs
# the gateway env, so it isn't imported here).
FLASH_SECONDS, MIN_FLASH_SECONDS, MAX_FLASH_SECONDS = 3.0, 0.5, 10.0


def parse_interval(value):
    """Seconds between strobe flashes in tenths, clamped to 0.5-10; None
    when blank or not a number."""
    try:
        secs = round(float(str(value).strip()), 1)
    except (TypeError, ValueError):
        return None
    if secs != secs or secs in (float("inf"), float("-inf")):
        return None
    return max(MIN_FLASH_SECONDS, min(MAX_FLASH_SECONDS, secs))


def intervals_from_form(superlink_type, form, roles):
    """{role_key: seconds} from interval_<key> fields of interval roles that
    have an entity mapped; blank or the default is left out."""
    out = {}
    for role_key, role in SUPERLINK_TEMPLATES[superlink_type]["roles"].items():
        if not (role.get("interval") and roles.get(role_key)):
            continue
        secs = parse_interval(form.get(f"interval_{role_key}", ""))
        if secs is not None and secs != FLASH_SECONDS:
            out[role_key] = secs
    return out


def volumes_from_form(superlink_type, form, roles):
    """{entity_id: 0-100} from volumes_<key> JSON fields of volume roles,
    kept only for entities still mapped to that role."""
    out = {}
    for role_key, role in SUPERLINK_TEMPLATES[superlink_type]["roles"].items():
        if not role.get("volume"):
            continue
        try:
            raw = json.loads(form.get(f"volumes_{role_key}") or "{}")
        except ValueError:
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        for entity_id in split_role(roles.get(role_key)):
            try:
                out[entity_id] = max(0, min(100, int(raw[entity_id])))
            except (KeyError, TypeError, ValueError):
                pass
    return out


TEST_LABELS = {"sound": "Test siren sound", "strobe": "Test strobe"}


def role_extras_html(widget_id, role, device_id, color, interval=None):
    """Colour picker, flash interval and test button after a role's widget
    (mirrored in roleExtrasHtml for the create dialog)."""
    out = ""
    if role.get("interval"):
        secs = parse_interval(interval) if interval is not None else None
        out += (f'<div class="interval-pick" id="{widget_id}-interval">'
                f'<label class="inline">Flash every <input type="number" min="{MIN_FLASH_SECONDS:g}" '
                f'max="{MAX_FLASH_SECONDS:g}" step="0.1" value="{secs or FLASH_SECONDS:g}"> s</label>'
                f'<span class="hint">On, then off, at this interval: {MIN_FLASH_SECONDS:g}-{MAX_FLASH_SECONDS:g} s, '
                f'tenths allowed (e.g. 1.7).</span></div>')
    if role.get("color"):
        checked = " checked" if color else ""
        out += (f'<div class="color-pick" id="{widget_id}-color" hidden>'
                f'<label class="inline"><input type="checkbox"{checked}> Flash in this colour</label> '
                f'<input type="color" value="{html.escape(color or "#ff0000")}">'
                f'<span class="hint">Unchecked: the light keeps its own colour.</span></div>')
    if role.get("test"):
        out += (f'<div class="test-row"><button class="btn small" type="button" '
                f'onclick="testRole(\'{widget_id}\',\'{role["test"]}\',\'{device_id}\')">'
                f'{TEST_LABELS[role["test"]]}</button> '
                f'<span class="hint" id="{widget_id}-testmsg"></span></div>')
    return out


def missing_roles(superlink_type, roles):
    """Why a device of this type can't be published with these roles: a list
    of messages, empty when it can."""
    tmpl = SUPERLINK_TEMPLATES[superlink_type]
    labels = {k: r["label"] for k, r in tmpl["roles"].items()}
    out = [f"{labels[k]} is required" for k, r in tmpl["roles"].items()
           if r["required"] and not roles.get(k)]
    group = tmpl.get("require_any")
    if group and not any(roles.get(k) for k in group):
        out.append("Map at least one of: " + ", ".join(labels[k] for k in group))
    return out


def require_any_note(superlink_type):
    group = SUPERLINK_TEMPLATES[superlink_type].get("require_any")
    if not group:
        return ""
    roles = SUPERLINK_TEMPLATES[superlink_type]["roles"]
    return "Map at least one of: " + ", ".join(roles[k]["label"] for k in group) + "."


def roles_from_form(superlink_type, form):
    """Build a complete roles dict from role_<key> form fields. A role left
    blank gets None, unless it's synthesizable (e.g. signal strength), in
    which case it defaults to SYNTHETIC so Protect never sees a missing
    value for something it expects every SuperLink sensor to report."""
    roles = {}
    for role_key, role in SUPERLINK_TEMPLATES[superlink_type]["roles"].items():
        val = form.get(f"role_{role_key}", "").strip()
        if role.get("multi"):
            val = ",".join(dict.fromkeys(split_role(val)))
        if not val and role.get("synthesizable"):
            val = SYNTHETIC
        roles[role_key] = val or None
    return roles


HA_FORM_HTML = """<form method="post" action="/ha/config">
  <p>Home Assistant base URL<br>
  <input type="text" name="base_url" value="{base_url}" placeholder="http://homeassistant.local:8123"></p>
  <p>Long-lived access token<br>
  <input type="password" name="token" value="" autocomplete="off" placeholder="{token_hint}"></p>
  <button class="btn" type="submit">Save &amp; Test</button>
</form>"""

MANAGED_HA_HTML = """<p>Running as a Home Assistant add-on: the connection is managed by the
Supervisor and needs no setup.</p>"""


def ha_managed():
    """In the HA add-on the Supervisor provides the HA connection."""
    return bool(os.environ.get("SUPERVISOR_TOKEN"))


# Behind HA ingress every page is served under /api/hassio_ingress/<token>/,
# so absolute links, form actions and fetch() URLs get that prefix.
_ABS_URL = re.compile(r"""(href=|action=|fetch\(|url = )(["'])/""")
_INGRESS_PATH = re.compile(r"(/[A-Za-z0-9_.-]+)*")

PAGE_HEAD = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>SuperBridge Admin</title>
<style>
:root{
  --bg:#f5f6f8; --surface:#fff; --border:#e2e4e9; --border-soft:#edeef1;
  --text:#1a1d23; --text-soft:#5b6472; --text-faint:#9aa1ad;
  --accent:#2563eb; --accent-dark:#1d4ed8; --accent-soft:#eef2ff;
  --danger:#c0362c; --danger-dark:#a32e25;
  --ok:#0f7a42; --warn-bg:#fff3cd; --warn-text:#7a5b00;
  --radius:10px;
}
*{box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;max-width:1180px;margin:0 auto;padding:1.5rem 1.5rem 4rem;color:var(--text);background:var(--bg);line-height:1.45}
h1{font-size:1.5rem;font-weight:650;margin:0 0 .3rem;letter-spacing:-.01em}
h2{font-size:1.05rem;font-weight:650;margin:2rem 0 .8rem;color:var(--text)}
h3{font-weight:600}
p{color:var(--text-soft)}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}

nav{display:flex;gap:.25rem;margin:0 0 1.75rem;border-bottom:1px solid var(--border);padding-bottom:0}
nav a{margin-right:0;padding:.55rem 1rem;color:var(--text-soft);font-size:.9rem;font-weight:550;border-bottom:2px solid transparent;border-radius:6px 6px 0 0}
nav a:hover{text-decoration:none;color:var(--text);background:var(--border-soft)}
nav a.active{color:var(--accent);border-bottom-color:var(--accent)}

.table-wrap{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);overflow:auto;box-shadow:0 1px 2px rgba(16,24,40,.04)}
table{border-collapse:collapse;width:100%;font-size:.85rem;min-width:600px}
th,td{text-align:left;padding:.65rem .9rem;vertical-align:top}
th{background:var(--border-soft);color:var(--text-soft);font-weight:600;font-size:.76rem;text-transform:uppercase;letter-spacing:.03em;position:sticky;top:0}
tbody tr{border-top:1px solid var(--border-soft)}
tbody tr:hover{background:#fafbfc}
td code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.82em;color:#374151}

input[type=text],input[type=password]{width:100%;padding:.5rem .65rem;box-sizing:border-box;border:1px solid var(--border);border-radius:6px;font-size:.9rem;background:var(--surface);color:var(--text)}
input[type=text]:focus,input[type=password]:focus,select:focus{outline:2px solid var(--accent-soft);border-color:var(--accent)}
select{padding:.4rem .5rem;max-width:320px;border:1px solid var(--border);border-radius:6px;background:var(--surface);font-size:.85rem;color:var(--text)}

.btn{background:var(--accent);color:#fff;border:none;padding:.5rem 1rem;border-radius:6px;cursor:pointer;font-size:.85rem;font-weight:550}
.btn:hover{background:var(--accent-dark)}
.btn.danger{background:var(--danger)} .btn.danger:hover{background:var(--danger-dark)}
.btn.small{padding:.3rem .7rem;font-size:.78rem}

.ok{color:var(--ok)} .err{color:var(--danger)}

.pill{display:inline-block;padding:.15rem .55rem;border-radius:99px;font-size:.72rem;font-weight:600;background:var(--accent-soft);color:#3730a3;margin:0 .25rem .25rem 0;vertical-align:middle}
.pill.published{background:#dcfce7;color:#166534}
.pill.draft{background:var(--warn-bg);color:var(--warn-text)}
.empty-slot{color:var(--text-faint);font-style:italic}

.device-card{border:1px solid var(--border);border-radius:var(--radius);padding:1.1rem 1.3rem;margin-bottom:1.1rem;background:var(--surface);box-shadow:0 1px 2px rgba(16,24,40,.04)}
.device-card h3{margin:0 0 .6rem;display:flex;align-items:center;flex-wrap:wrap;gap:.3rem}
.role-row{display:flex;align-items:flex-start;gap:.6rem;margin:.45rem 0;font-size:.85rem;padding:.3rem 0;border-top:1px solid var(--border-soft)}
.role-row:first-of-type{border-top:none}
.role-label{width:150px;color:var(--text-soft);flex-shrink:0;padding-top:.35rem;font-weight:550}
.role-body{flex:1;min-width:0}

.counts{color:var(--text-faint);font-size:.85rem}
.hint{color:var(--text-faint);font-size:.78rem;margin-top:.25rem;display:block}

dialog{border:none;border-radius:12px;padding:1.4rem 1.6rem;width:540px;max-width:92vw;box-shadow:0 20px 60px rgba(16,24,40,.3)}
dialog::backdrop{background:rgba(16,24,40,.45)}
dialog menu{display:flex;justify-content:flex-end;gap:.5rem;margin-top:1.2rem;padding:0}
dialog p{margin:.7rem 0 .3rem;font-size:.85rem;color:var(--text-soft)}

label.inline{display:flex;align-items:center;gap:.4rem;font-size:.78rem;color:var(--text-soft);margin-top:.3rem}

.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:1.2rem 1.4rem;box-shadow:0 1px 2px rgba(16,24,40,.04)}
details.multi{position:relative;max-width:480px}
details.multi summary{list-style:none;cursor:pointer;padding:.5rem .65rem;border:1px solid var(--border);border-radius:6px;background:var(--surface);font-size:.9rem}
details.multi summary::-webkit-details-marker{display:none}
details.multi summary::after{content:"\\25BE";float:right;color:var(--text-faint)}
details.multi[open] summary{border-color:var(--accent)}
details.multi .menu{position:absolute;z-index:10;left:0;right:0;margin-top:.25rem;max-height:320px;overflow:auto;background:var(--surface);border:1px solid var(--border);border-radius:6px;box-shadow:0 6px 18px rgba(16,24,40,.12);padding:.3rem 0}
details.multi label.opt{display:flex;align-items:center;gap:.5rem;padding:.35rem .7rem;font-size:.86rem;cursor:pointer}
details.multi label.opt:hover{background:var(--accent-soft)}
.vols{max-width:480px;margin-top:.4rem}
.menu-filter{position:sticky;top:-.3rem;display:block;box-sizing:border-box;width:calc(100% - .8rem);margin:0 .4rem .3rem;padding:.35rem .5rem;font-size:.84rem;background:var(--surface);z-index:1}
details.multi summary{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;padding-right:1.6rem}
details.multi summary::after{position:absolute;right:.65rem}
details.multi label.opt[hidden]{display:none}
details.multi .nomatch{display:block;padding:.35rem .7rem}
details.multi .nomatch[hidden]{display:none}
.color-pick{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap;margin-top:.4rem;font-size:.85rem}
.color-pick[hidden]{display:none}
.interval-pick{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap;margin-top:.4rem;font-size:.85rem}
.interval-pick input[type=number]{width:4.5rem}
.color-pick input[type=color]{width:2.4rem;height:1.6rem;padding:0;border:1px solid var(--border);border-radius:4px}
.test-row{margin-top:.4rem}
.ent-tools{display:flex;gap:.6rem;align-items:center;flex-wrap:wrap;margin-bottom:.6rem}
.ent-tools input[type=search]{flex:1;min-width:220px;max-width:420px}
.vol-row{display:flex;align-items:center;gap:.6rem;padding:.2rem 0;font-size:.86rem}
.vol-row .vol-name{flex:0 0 160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.vol-row input[type=range]{flex:1}
.vol-row .vol-num{flex:0 0 3rem;text-align:right;font-variant-numeric:tabular-nums}
</style></head><body>
"""
PAGE_FOOT = "</body></html>"

ENTITY_FILTER_JS = r"""
<script>
function filterEntities(){
  var words = document.getElementById('ent-filter').value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  var shown = 0;
  document.querySelectorAll('tr.ent').forEach(function(tr){
    var hay = tr.textContent.toLowerCase();
    var ok = words.every(function(w){ return hay.indexOf(w) >= 0; });
    tr.style.display = ok ? '' : 'none';
    if (ok) shown++;
  });
  document.getElementById('ent-count').textContent = shown + ' shown';
}
</script>
"""

# Shared client-side logic for ranked-candidate role pickers. Used by both
# the "create device" dialog (name typed live) and each existing device
# card's "assign" widget (name already fixed to the device's own name).
CANDIDATE_JS = r"""
<script>
function fetchCandidates(type, role, name, all, cb){
  var url = "/api/candidates?type=" + encodeURIComponent(type) + "&role=" + encodeURIComponent(role)
          + "&name=" + encodeURIComponent(name) + "&all=" + (all ? "1" : "0");
  fetch(url).then(function(r){ return r.json(); }).then(cb);
}

// Role pickers are a dropdown (<details class="multi">) with a filter line at
// the top of its menu. Multi roles (a siren's speakers) are checkboxes whose
// value is the checked entities, comma-joined; single roles (class "single")
// are radios with a "(none)" choice, and picking one closes the dropdown.
function escAttr(t){ return String(t).replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;'); }
function multiValue(el){
  return Array.prototype.map.call(el.querySelectorAll('.opts input:checked'), function(i){ return i.value; }).filter(Boolean).join(',');
}
function multiSummary(el){
  var on = Array.prototype.map.call(el.querySelectorAll('.opts input:checked'), function(i){ return i.value ? i.dataset.label : ''; }).filter(Boolean);
  el.querySelector('summary').textContent = !on.length ? '(none)'
    : (on.length <= 2 ? on.join(', ') : on.length + ' selected');
}
// The menu's filter line and option list, created on first use.
function menuOpts(el){
  var menu = el.querySelector('.menu');
  var opts = menu.querySelector('.opts');
  if (opts) return opts;
  menu.innerHTML = '<input type="search" class="menu-filter" placeholder="Type to filter by name or entity id" autocomplete="off"><div class="opts"></div>';
  var f = menu.querySelector('.menu-filter');
  f.addEventListener('input', function(){ filterRoleSoon(el.id); });
  f.addEventListener('keydown', function(e){
    if (e.key === 'Enter') e.preventDefault();
    if (e.key === 'Escape'){ e.preventDefault(); el.open = false; }
  });
  el.addEventListener('toggle', function(){
    if (el.open) f.focus();
    else if (f.value){ f.value = ''; applyFilter(el, roleValue(el)); }
  });
  return menu.querySelector('.opts');
}
function rowInfo(c){
  var used = c.in_use && c.in_use.length ? ' [in use: ' + c.in_use.join(', ') + ']' : '';
  return {id: c.entity_id, short: c.friendly_name, vol: c.volume, color: c.color,
          text: c.friendly_name + ' (' + c.entity_id + ') = ' + c.state + used};
}
function populateRole(el, data, current){
  var single = el.classList.contains('single');
  var chosen = (current || '').split(',').map(function(x){ return x.trim(); }).filter(Boolean);
  if (single) chosen = chosen.slice(0, 1);
  el._info = el._info || {};
  var seen = {};
  var rows = data.candidates.map(function(c){
    var r = rowInfo(c); el._info[r.id] = r; seen[r.id] = true; return r;
  });
  chosen.forEach(function(id){
    if (!seen[id]) rows.unshift(el._info[id] || {id: id, short: id, text: id + ' (current - not in these matches)'});
  });
  var type = single ? 'radio' : 'checkbox', name = escAttr('pick-' + el.id);
  var out = rows.map(function(r){
    var on = chosen.indexOf(r.id) >= 0 ? ' checked' : '';
    var vol = (r.vol === null || r.vol === undefined) ? '' : r.vol;
    return '<label class="opt"><input type="' + type + '" name="' + name + '" value="' + escAttr(r.id) + '" data-label="' + escAttr(r.short)
      + '" data-vol="' + vol + '"' + (r.color ? ' data-color="1"' : '') + on + '> ' + escAttr(r.text) + '</label>';
  }).join('');
  if (single) out = '<label class="opt none"><input type="radio" name="' + name + '" value="" data-label="(none)"' + (chosen.length ? '' : ' checked') + '> (none)</label>' + out;
  out += '<span class="hint nomatch"' + (rows.length ? ' hidden' : '') + '>No matching entities.</span>';
  menuOpts(el).innerHTML = out;
  el._populated = true;
  multiSummary(el);
  renderVolumes(el);
  updateColor(el);
  if (!el.dataset.wired){
    el.dataset.wired = '1';
    el.addEventListener('change', function(e){
      if (e.target.classList.contains('menu-filter')) return;
      multiSummary(el); renderVolumes(el); updateColor(el);
      if (single) el.open = false;
    });
    document.addEventListener('click', function(e){ if (el.open && !el.contains(e.target)) el.open = false; });
  }
}
// Speaker volume roles: a max-volume slider per checked speaker. A speaker
// with no saved level starts at its current volume, so adding one never
// jumps it louder than it is now.
var DEFAULT_VOLUME = 30;
function volBox(el){ return el && el.id ? document.getElementById(el.id + '-vols') : null; }
function renderVolumes(el){
  var box = volBox(el); if (!box) return;
  var saved = {};
  try { saved = JSON.parse(el.dataset.volumes || '{}') || {}; } catch (e) {}
  box.querySelectorAll('input[type=range]').forEach(function(r){ saved[r.dataset.entity] = +r.value; });
  el.dataset.volumes = JSON.stringify(saved);
  var checked = el.querySelectorAll('.opts input[type=checkbox]:checked');
  box.innerHTML = Array.prototype.map.call(checked, function(i){
    var v = saved[i.value], note = '';
    if (v === undefined){
      if (i.dataset.vol !== undefined && i.dataset.vol !== ''){ v = +i.dataset.vol; note = 'its current level'; }
      else { v = DEFAULT_VOLUME; note = 'speaker reported no level - check before saving'; }
    }
    return '<div class="vol-row"><span class="vol-name">' + escAttr(i.dataset.label || i.value) + '</span>'
      + '<input type="range" min="0" max="100" step="1" value="' + v + '" data-entity="' + escAttr(i.value) + '">'
      + '<span class="vol-num">' + v + '%</span>'
      + (note ? '<span class="hint">' + note + '</span>' : '') + '</div>';
  }).join('');
  if (checked.length) box.insertAdjacentHTML('afterbegin', '<div class="hint">Max volume per speaker - Protect\'s siren volume scales within it.</div>');
  if (!box.dataset.wired){
    box.dataset.wired = '1';
    box.addEventListener('input', function(e){
      if (e.target.type === 'range') e.target.nextElementSibling.textContent = e.target.value + '%';
    });
  }
}
function volumesValue(el){
  var out = {};
  volBox(el).querySelectorAll('input[type=range]').forEach(function(r){ out[r.dataset.entity] = +r.value; });
  return JSON.stringify(out);
}
function roleValue(el){ return multiValue(el); }
// The role's choice: what is ticked once the menu is built, else the saved one.
function currentOf(el){ return el._populated ? roleValue(el) : (el.dataset.current || ''); }
function fillRole(el, data, current){
  el._data = data; el._all = null; el._showingAll = false;
  populateRole(el, data, current);
  var f = el.querySelector('.menu-filter');
  if (f && f.value.trim()) applyFilter(el, roleValue(el));
}
// The filter line searches every candidate for the role, not just the ranked
// top matches: the first word typed loads them all (a list the server marks
// complete is already all of them), then rows are hidden that don't hold
// every typed word. Ticked entities always stay listed.
var filterTimers = {};
function filterRoleSoon(id){
  clearTimeout(filterTimers[id]);
  filterTimers[id] = setTimeout(function(){
    var el = document.getElementById(id);
    if (el) applyFilter(el, currentOf(el));
  }, 150);
}
function applyFilter(el, current){
  var f = el.querySelector('.menu-filter');
  var q = f ? f.value.trim().toLowerCase() : '';
  if (!q){
    if (el._showingAll && el._data){ el._showingAll = false; populateRole(el, el._data, current); }
    el.querySelectorAll('.opts label.opt').forEach(function(l){ l.hidden = false; });
    var nm = el.querySelector('.opts .nomatch'); if (nm) nm.hidden = !!el.querySelector('.opts label.opt:not(.none)');
    return;
  }
  if (!el._all && el._data && el._data.complete) el._all = el._data;
  if (!el._all){
    if (!el._fetching){
      el._fetching = true;
      fetchCandidates(el.dataset.type, el.dataset.role, '', true, function(d){
        el._all = d; el._fetching = false; applyFilter(el, currentOf(el));
      });
    }
    return;
  }
  if (!el._showingAll){ el._showingAll = true; populateRole(el, el._all, current); }
  var words = q.split(/\s+/), shown = 0;
  el.querySelectorAll('.opts label.opt').forEach(function(l){
    var i = l.querySelector('input');
    var hay = l.textContent.toLowerCase();
    var ok = i.checked || (!l.classList.contains('none') && words.every(function(w){ return hay.indexOf(w) >= 0; }));
    l.hidden = !ok;
    if (ok && !l.classList.contains('none')) shown++;
  });
  el.querySelector('.opts .nomatch').hidden = shown > 0;
}
// Colour strobe: shown when the chosen light supports RGB.
function colorBox(el){ return el && el.id ? document.getElementById(el.id + '-color') : null; }
function updateColor(el){
  var box = colorBox(el); if (!box) return;
  // Shown when any chosen light can do colour; the others just flash.
  box.hidden = !el.querySelector('.opts input:checked[data-color="1"]');
}
function colorValue(el){
  var box = colorBox(el);
  if (!box || box.hidden || !box.querySelector('input[type=checkbox]').checked) return '';
  return box.querySelector('input[type=color]').value;
}
// Strobe flash interval, in tenths of a second.
function intervalBox(el){ return el && el.id ? document.getElementById(el.id + '-interval') : null; }
function intervalValue(el){
  var box = intervalBox(el);
  return box ? box.querySelector('input').value.trim() : '';
}
var TEST_LABELS = {sound: 'Test siren sound', strobe: 'Test strobe'};
function roleExtrasHtml(id, r, deviceId){
  var out = '';
  if (r.interval) out += '<div class="interval-pick" id="' + id + '-interval"><label class="inline">Flash every <input type="number" min="0.5" max="10" step="0.1" value="3"> s</label>'
    + '<span class="hint">On, then off, at this interval: 0.5-10 s, tenths allowed (e.g. 1.7).</span></div>';
  if (r.color) out += '<div class="color-pick" id="' + id + '-color" hidden><label class="inline"><input type="checkbox"> Flash in this colour</label> '
    + '<input type="color" value="#ff0000"><span class="hint">Unchecked: the light keeps its own colour.</span></div>';
  if (r.test) out += '<div class="test-row"><button class="btn small" type="button" onclick="testRole(\'' + id + '\',\'' + r.test + '\',\'' + deviceId + '\')">'
    + TEST_LABELS[r.test] + '</button> <span class="hint" id="' + id + '-testmsg"></span></div>';
  return out;
}
// Test buttons try the current, possibly unsaved, choices.
function testRole(id, kind, deviceId){
  var el = document.getElementById(id), msg = document.getElementById(id + '-testmsg');
  var params = {kind: kind, device_id: deviceId, entities: roleValue(el),
                volumes: volBox(el) ? volumesValue(el) : '', color: colorValue(el),
                interval: intervalValue(el)};
  msg.textContent = 'Starting...';
  fetch('/siren/test', {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'}, body: new URLSearchParams(params)})
    .then(function(r){ return r.json(); })
    .then(function(res){
      msg.textContent = res.ok ? (kind === 'sound' ? 'Playing at each speaker\'s max volume for ' : 'Flashing for ') + res.seconds + ' s.'
                               : 'Not started: ' + res.error;
    })
    .catch(function(){ msg.textContent = 'Test failed.'; });
}
</script>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, body, status=200, content_type="text/html; charset=utf-8"):
        if isinstance(body, str) and content_type.startswith("text/html"):
            # Several containers may each run a chime: the admin-only name in
            # the tab title tells their admin pages apart.
            name = chime_display_name()
            if name:
                body = body.replace("<title>SuperBridge Admin</title>",
                                    f"<title>SuperBridge Admin · {html.escape(name)}</title>", 1)
        prefix = self.ingress_prefix()
        if prefix and isinstance(body, str) and content_type.startswith("text/html"):
            body = _ABS_URL.sub(lambda m: m.group(1) + m.group(2) + prefix + "/", body)
        body = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj, status=200):
        self._send(json.dumps(obj), status=status, content_type="application/json")

    def _read_form(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8")
        # Multi-valued fields (the chime's media player multi-selects) are
        # kept whole here; the plain dict below keeps the first value.
        self.form_multi = urllib.parse.parse_qs(raw, keep_blank_values=True)
        return {k: v[0] for k, v in self.form_multi.items()}

    def ingress_prefix(self):
        """The path HA ingress serves us under (X-Ingress-Path, set by the
        Supervisor), or "" when reached directly."""
        prefix = (self.headers.get("X-Ingress-Path") or "").rstrip("/")
        return prefix if _INGRESS_PATH.fullmatch(prefix) else ""

    def redirect(self, location):
        self.send_response(303)
        self.send_header("Location", self.ingress_prefix() + location)
        self.end_headers()

    def parse_request(self):
        if not super().parse_request():
            return False
        if ALLOW and self.client_address[0] not in ALLOW:
            self.send_error(403, "Open SuperBridge from the Home Assistant sidebar")
            return False
        return True

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/":
            self.page_settings()
        elif parsed.path == "/entities":
            self.page_entities(query)
        elif parsed.path == "/devices":
            self.page_devices(query)
        elif parsed.path == "/api/roles":
            self.api_roles(query)
        elif parsed.path == "/api/candidates":
            self.api_candidates(query)
        elif parsed.path == "/chime":
            self.page_chime(query)
        else:
            self._send("Not found", 404)

    def cross_site(self):
        """True for a browser POST that another site's page sent here (CSRF).

        Browsers send Origin on form and fetch POSTs. Off in the HA add-on:
        there only the ingress proxy reaches us (ADMIN_ALLOW), HA has already
        checked the session, and Origin is HA's host, not ours."""
        if ha_managed() and ALLOW:
            return False
        origin = self.headers.get("Origin") or self.headers.get("Referer")
        if not origin:
            return False  # not a browser: curl and friends
        return urllib.parse.urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if self.cross_site():
            self.send_error(403, "Cross-site request refused")
            return
        form = self._read_form()
        if parsed.path == "/ha/config" and ha_managed():
            self.redirect("/")  # the add-on's connection belongs to the Supervisor
        elif parsed.path == "/ha/config":
            # The saved token is never sent back to the browser, so a blank
            # field means "keep the one we have".
            token = form.get("token", "").strip() or load_ha_config().get("token", "")
            save_ha_config({"base_url": form.get("base_url", "").strip(), "token": token})
            self.redirect("/")
        elif parsed.path == "/devices/create_full":
            self.api_create_full(form)
        elif parsed.path == "/devices/update_full":
            self.api_update_full(form)
        elif parsed.path == "/devices/delete":
            devices = [d for d in load_devices() if d["id"] != form.get("device_id")]
            save_devices(devices)
            self.redirect("/devices")
        elif parsed.path == "/chime/save":
            self.chime_save(form)
        elif parsed.path == "/gateway/save":
            self.gateway_save(form)
        elif parsed.path == "/chime/test":
            self.chime_test(form)
        elif parsed.path == "/siren/test":
            self.siren_test(form)
        elif parsed.path == "/devices/rename":
            devices = load_devices()
            for d in devices:
                if d["id"] == form.get("device_id"):
                    d["name"] = form.get("name", d["name"]).strip() or d["name"]
            save_devices(devices)
            self.redirect("/devices")
        else:
            self._send("Not found", 404)

    # --- JSON API ---

    def api_roles(self, query):
        st = query.get("type", [""])[0]
        tmpl = SUPERLINK_TEMPLATES.get(st)
        if not tmpl:
            self._send_json({"roles": [], "label": ""})
            return
        roles = [{"key": k, "label": r["label"], "required": r["required"],
                  "multi": bool(r.get("multi")),
                  "volume": bool(r.get("volume")), "color": bool(r.get("color")),
                  "interval": bool(r.get("interval")),
                  "test": r.get("test", "")} for k, r in tmpl["roles"].items()]
        self._send_json({"roles": roles, "label": tmpl["label"], "note": require_any_note(st)})

    def api_candidates(self, query):
        st = query.get("type", [""])[0]
        role_key = query.get("role", [""])[0]
        name = query.get("name", [""])[0]
        show_all = query.get("all", ["0"])[0] == "1"
        if st not in SUPERLINK_TEMPLATES or role_key not in SUPERLINK_TEMPLATES[st]["roles"]:
            self._send_json({"candidates": [], "filtered": False, "total_available": 0})
            return
        cfg = load_ha_config()
        try:
            states = fetch_ha_states(cfg)
        except Exception as e:
            self._send_json({"candidates": [], "filtered": False, "total_available": 0, "error": str(e)})
            return
        devices = load_devices()
        registry = (entity_registry(cfg)
                    if SUPERLINK_TEMPLATES[st]["roles"][role_key].get("pick") else None)
        self._send_json(candidate_json(states, st, role_key, name, show_all, devices, registry))

    def api_create_full(self, form):
        st = form.get("superlink_type", "")
        if st not in SUPERLINK_TEMPLATES:
            self._send_json({"ok": False, "error": "unknown type"}, status=400)
            return
        roles, published = roles_from_form(st, form), form.get("published") == "1"
        problems = missing_roles(st, roles) if published else []
        if problems:
            self._send_json({"ok": False, "error": "; ".join(problems)}, status=400)
            return
        devices = load_devices()
        devices.append({
            "id": uuid.uuid4().hex[:8],
            "name": form.get("name", "").strip() or SUPERLINK_TEMPLATES[st]["label"],
            "superlink_type": st,
            "roles": roles,
            "volumes": volumes_from_form(st, form, roles),
            "colors": colors_from_form(st, form, roles),
            "intervals": intervals_from_form(st, form, roles),
            "published": published,
        })
        save_devices(devices)
        self._send_json({"ok": True})

    def api_update_full(self, form):
        device_id = form.get("device_id", "")
        devices = load_devices()
        target = next((d for d in devices if d["id"] == device_id), None)
        if not target:
            self._send_json({"ok": False, "error": "unknown device"}, status=404)
            return
        roles, published = roles_from_form(target["superlink_type"], form), form.get("published") == "1"
        problems = missing_roles(target["superlink_type"], roles) if published else []
        if problems:
            self._send_json({"ok": False, "error": "; ".join(problems)}, status=400)
            return
        target["roles"] = roles
        target["volumes"] = volumes_from_form(target["superlink_type"], form, roles)
        target["colors"] = colors_from_form(target["superlink_type"], form, roles)
        target["intervals"] = intervals_from_form(target["superlink_type"], form, roles)
        target["published"] = published
        save_devices(devices)
        self._send_json({"ok": True})

    # --- pages ---

    def page_settings(self):
        cfg = load_ha_config()
        managed = ha_managed()
        status_html = ""
        if cfg.get("base_url") and cfg.get("token"):
            try:
                info = check_ha_connection(cfg)
                status_html = f'<p class="ok">Connected: {html.escape(str(info.get("message", "ok")))}</p>'
            except Exception as e:
                status_html = f'<p class="err">Connection failed: {html.escape(str(e))}</p>'
        body = PAGE_HEAD + f"""
<nav><a href="/" class="active">Settings</a><a href="/devices">SuperLink</a><a href="/chime">Chime</a><a href="/entities">All entities</a></nav>
<h1>SuperBridge &rarr; Home Assistant</h1>
<h2>Connection</h2>
{status_html}
{MANAGED_HA_HTML if managed else HA_FORM_HTML.format(base_url=html.escape(cfg.get('base_url', '')),
                                                  token_hint="saved; leave blank to keep" if cfg.get('token') else "")}
<p><a href="/devices">&rarr; Create SuperLink devices</a> once connected.</p>
""" + PAGE_FOOT
        self._send(body)

    def page_entities(self, query):
        cfg = load_ha_config()
        if not cfg.get("base_url") or not cfg.get("token"):
            self.redirect("/")
            return
        domain_filter = query.get("domain", [""])[0]
        try:
            states = fetch_ha_states(cfg)
        except Exception as e:
            self._send(PAGE_HEAD + '<nav><a href="/">Settings</a><a href="/devices">SuperLink</a><a href="/chime">Chime</a><a href="/entities" class="active">All entities</a></nav>' + f'<p class="err">Could not fetch entities: {html.escape(str(e))}</p>' + PAGE_FOOT)
            return

        devices = load_devices()
        in_use = build_in_use(devices)

        total_seen = 0
        rows = []
        for s in states:
            entity_id = s["entity_id"]
            domain = entity_id.split(".", 1)[0]
            attrs = s.get("attributes", {})
            roles = matching_roles(entity_id, attrs)
            if not roles:
                continue
            total_seen += 1
            if domain_filter and domain != domain_filter:
                continue

            friendly = attrs.get("friendly_name", entity_id)
            device_class = attrs.get("device_class", "")
            role_labels = ", ".join(f"{SUPERLINK_TEMPLATES[st]['label']} / {SUPERLINK_TEMPLATES[st]['roles'][rk]['label']}" for st, rk in roles)
            used_note = ""
            if entity_id in in_use:
                used_note = f'<div class="counts">in use: {html.escape(", ".join(in_use[entity_id]))}</div>'

            rows.append(f"""
<tr class="ent">
  <td><code>{html.escape(entity_id)}</code></td>
  <td>{html.escape(friendly)}</td>
  <td><code>{html.escape(s.get('state',''))}</code></td>
  <td>{html.escape(device_class)}</td>
  <td>{html.escape(role_labels)}{used_note}</td>
</tr>""")

        domain_opts = ['<option value="">All mappable domains</option>']
        mappable = sorted({dom for t in SUPERLINK_TEMPLATES.values() for r in t["roles"].values()
                           for dom, _ in r["match"]})
        for d in mappable:
            sel = "selected" if d == domain_filter else ""
            domain_opts.append(f'<option value="{d}" {sel}>{d}</option>')

        body = PAGE_HEAD + f"""
<nav><a href="/">Settings</a><a href="/devices">SuperLink</a><a href="/chime">Chime</a><a href="/entities" class="active">All entities</a></nav>
<h1>All SuperLink-mappable entities</h1>
<p class="counts">{total_seen} of {len(states)} entities can fill some SuperLink role; the rest (almanac, backup, voltage/energy
sensors, etc.) are hidden. This is a reference list - go to <a href="/devices">SuperLink</a> to actually assign entities to a
device; each device's own "Desired entity not shown here" search covers this same list, filtered to its type/role.</p>
<form method="get" action="/entities" class="ent-tools">
  <select name="domain" onchange="this.form.submit()">{''.join(domain_opts)}</select>
  <input type="search" id="ent-filter" placeholder="Filter by name, entity id, state or role" oninput="filterEntities()" autofocus>
  <span class="counts" id="ent-count">{len(rows)} shown</span>
</form>
<div class="table-wrap">
<table>
<tr><th>Entity ID</th><th>Name</th><th>State</th><th>Device class</th><th>Could fill</th></tr>
{''.join(rows)}
</table>
</div>
""" + ENTITY_FILTER_JS + PAGE_FOOT
        self._send(body)

    def page_devices(self, query):
        devices = load_devices()
        gw_saved = '<p class="ok">Saved.</p>' if query.get("gateway_saved") else ""
        gateway_form = f"""{gw_saved}<form method="post" action="/gateway/save" class="card">
  <label class="inline"><input type="checkbox" name="enabled" value="1"{" checked" if sb_config.gateway_enabled() else ""}>
    Enabled (advertise the USL Gateway to Protect)</label>
  <span class="hint">When off, the gateway and every device below go offline in Protect.</span>
  <p><button class="btn" type="submit">Save</button></p>
</form>"""
        type_opts = "".join(f'<option value="{code}">{html.escape(t["label"])}</option>' for code, t in SUPERLINK_TEMPLATES.items())
        cards = []
        for d in devices:
            tmpl = SUPERLINK_TEMPLATES.get(d.get("superlink_type"))
            if tmpl is None:
                # e.g. the retired "chime" template: the chime has its own page now
                continue
            role_rows = []
            for role_key, role in tmpl["roles"].items():
                entity_id = d["roles"].get(role_key)
                req = " *" if role["required"] else ""
                widget_id = f"{d['id']}__{role_key}"
                note = ""
                if entity_id == SYNTHETIC:
                    note = ' <span class="pill draft">synthetic</span>'
                attrs = (f'id="sel-{widget_id}" data-role="{role_key}" data-device="{d["id"]}" '
                         f'data-current="{html.escape(entity_id or "")}" data-type="{d["superlink_type"]}"')
                if role.get("multi"):
                    widget = (f'<details class="multi" {attrs}><summary>Loading...</summary>'
                              f'<div class="menu"></div></details>')
                    if role.get("volume"):
                        vols = json.dumps(d.get("volumes", {}))
                        widget = (widget.replace("<details ", f'<details data-volumes="{html.escape(vols)}" ', 1)
                                  + f'<div class="vols" id="sel-{widget_id}-vols"></div>')
                else:
                    widget = (f'<details class="multi single" {attrs}><summary>Loading...</summary>'
                              f'<div class="menu"></div></details>')
                widget = widget + role_extras_html(
                    f"sel-{widget_id}", role, d["id"], d.get("colors", {}).get(role_key, ""),
                    d.get("intervals", {}).get(role_key))
                role_rows.append(f"""<div class="role-row">
  <div class="role-label">{html.escape(role["label"])}{req}</div>
  <div class="role-body">
    {widget}{note}
    <label class="inline"><input type="checkbox" id="wide-{widget_id}" onchange="reloadCardRole('{widget_id}','{d["id"]}','{role_key}','{d["superlink_type"]}')"> Desired entity not shown here - search all entities</label>
    <div class="hint" id="hint-{widget_id}"></div>
  </div>
</div>""")
            published = d.get("published", False)
            status_pill = '<span class="pill published">Published</span>' if published else '<span class="pill draft">Draft</span>'
            cards.append(f"""
<div class="device-card" id="card-{d['id']}" data-name="{html.escape(d['name'])}">
  <h3>{html.escape(d['name'])} <span class="pill">{html.escape(tmpl['label'])}</span> {status_pill}</h3>
  <form method="post" action="/devices/rename" style="margin-bottom:.5rem">
    <input type="hidden" name="device_id" value="{d['id']}">
    <input type="text" name="name" value="{html.escape(d['name'])}" style="width:220px;display:inline-block">
    <button class="btn small" type="submit">Rename</button>
  </form>
  {f'<p class="hint">{html.escape(require_any_note(d["superlink_type"]))}</p>' if require_any_note(d["superlink_type"]) else ''}
  {''.join(role_rows)}
  <label class="inline" style="margin-top:.6rem;font-size:.85rem">
    <input type="checkbox" id="pub-{d['id']}" {"checked" if published else ""}> Publish to Protect (advertise this device from ws_client.py)
  </label>
  <div style="margin-top:.5rem">
    <button class="btn" type="button" onclick="saveDevice('{d['id']}')">Save changes</button>
    <span class="hint" id="savemsg-{d['id']}"></span>
  </div>
  <form method="post" action="/devices/delete" style="margin-top:.5rem" onsubmit="return confirm('Delete this device?')">
    <input type="hidden" name="device_id" value="{d['id']}">
    <button class="btn danger small" type="submit">Delete device</button>
  </form>
</div>""")

        script = CANDIDATE_JS + """
<script>
function reloadCardRole(widgetId, deviceId, role, type){
  var name = document.getElementById('card-' + deviceId).dataset.name;
  var all = document.getElementById('wide-' + widgetId).checked;
  var sel = document.getElementById('sel-' + widgetId);
  var current = currentOf(sel);
  fetchCandidates(type, role, name, all, function(data){
    fillRole(sel, data, current);
    var hint = document.getElementById('hint-' + widgetId);
    if (!data.filtered && !all && !data.unranked) {
      hint.textContent = data.total_available + ' candidate(s) for this role (no name match - showing all).';
    } else if (data.filtered) {
      hint.textContent = 'Ranked by match to "' + name + '". ' + data.total_available + ' total candidate(s) for this role.';
    } else {
      hint.textContent = data.total_available + ' candidate(s) for this role.';
    }
  });
}
function saveDevice(deviceId){
  var card = document.getElementById('card-' + deviceId);
  var selects = card.querySelectorAll('details[id^="sel-' + deviceId + '__"]');
  var params = {device_id: deviceId, published: document.getElementById('pub-' + deviceId).checked ? '1' : '0'};
  selects.forEach(function(sel){
    params['role_' + sel.dataset.role] = roleValue(sel);
    if (volBox(sel)) params['volumes_' + sel.dataset.role] = volumesValue(sel);
    if (colorBox(sel)) params['color_' + sel.dataset.role] = colorValue(sel);
    if (intervalBox(sel)) params['interval_' + sel.dataset.role] = intervalValue(sel);
  });
  var msg = document.getElementById('savemsg-' + deviceId);
  msg.textContent = 'Saving...';
  fetch('/devices/update_full', {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'}, body: new URLSearchParams(params)})
    .then(function(r){ return r.json(); })
    .then(function(res){ if (res.ok) location.reload(); else msg.textContent = 'Not saved: ' + res.error; })
    .catch(function(){ msg.textContent = 'Save failed.'; });
}

var createRoles = []; // [{key,label,required}]
function openCreateDialog(){
  document.getElementById('cd-name').value = '';
  document.getElementById('cd-type').value = '';
  document.getElementById('cd-roles').innerHTML = '';
  document.getElementById('cd-published').checked = false;
  document.getElementById('create-dialog').showModal();
}
function onTypeChange(){
  var type = document.getElementById('cd-type').value;
  var container = document.getElementById('cd-roles');
  if (!type){ container.innerHTML = ''; createRoles = []; return; }
  fetch('/api/roles?type=' + encodeURIComponent(type)).then(function(r){ return r.json(); }).then(function(data){
    createRoles = data.roles;
    var note = data.note ? '<p class="hint">' + data.note + '</p>' : '';
    container.innerHTML = note + data.roles.map(function(r){
      var req = r.required ? ' *' : '';
      return '<div class="role-row">'
        + '<div class="role-label">' + r.label + req + '</div>'
        + '<div class="role-body">'
        + (r.multi ? '<details class="multi" id="cd-role-' + r.key + '" data-type="' + type + '" data-role="' + r.key + '"><summary>(none)</summary><div class="menu"></div></details>'
                     + (r.volume ? '<div class="vols" id="cd-role-' + r.key + '-vols"></div>' : '')
                   : '<details class="multi single" id="cd-role-' + r.key + '" data-type="' + type + '" data-role="' + r.key + '"><summary>(none)</summary><div class="menu"></div></details>')
        + roleExtrasHtml('cd-role-' + r.key, r, '')
        + '<label class="inline"><input type="checkbox" id="cd-wide-' + r.key + '" onchange="reloadCreateCandidates(\\'' + r.key + '\\')"> Desired entity not shown here - search all entities</label>'
        + '<div class="hint" id="cd-hint-' + r.key + '"></div>'
        + '</div></div>';
    }).join('');
    createRoles.forEach(function(r){ reloadCreateCandidates(r.key); });
  });
}
function onNameInput(){
  createRoles.forEach(function(r){ reloadCreateCandidates(r.key); });
}
function reloadCreateCandidates(roleKey){
  var type = document.getElementById('cd-type').value;
  var name = document.getElementById('cd-name').value;
  var all = document.getElementById('cd-wide-' + roleKey).checked;
  var sel = document.getElementById('cd-role-' + roleKey);
  var current = roleValue(sel);
  fetchCandidates(type, roleKey, name, all, function(data){
    fillRole(sel, data, current);
    var hint = document.getElementById('cd-hint-' + roleKey);
    if (!data.filtered && !all && !data.unranked) {
      hint.textContent = data.total_available + ' candidate(s) for this role (no name match yet - showing all).';
    } else if (data.filtered) {
      hint.textContent = 'Ranked by match to "' + name + '". ' + data.total_available + ' total candidate(s) for this role.';
    } else {
      hint.textContent = data.total_available + ' candidate(s) for this role.';
    }
  });
}
function submitCreateDevice(){
  var type = document.getElementById('cd-type').value;
  if (!type){ alert('Choose a SuperLink type first.'); return; }
  var params = {name: document.getElementById('cd-name').value, superlink_type: type,
                 published: document.getElementById('cd-published').checked ? '1' : '0'};
  createRoles.forEach(function(r){
    var el = document.getElementById('cd-role-' + r.key);
    params['role_' + r.key] = roleValue(el);
    if (volBox(el)) params['volumes_' + r.key] = volumesValue(el);
    if (colorBox(el)) params['color_' + r.key] = colorValue(el);
    if (intervalBox(el)) params['interval_' + r.key] = intervalValue(el);
  });
  fetch('/devices/create_full', {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'}, body: new URLSearchParams(params)})
    .then(function(r){ return r.json(); })
    .then(function(res){
      if (res.ok) { document.getElementById('create-dialog').close(); location.reload(); }
      else alert('Not created: ' + res.error);
    });
}
var nameDebounce;
document.addEventListener('DOMContentLoaded', function(){
  var cdName = document.getElementById('cd-name');
  if (cdName) cdName.addEventListener('input', function(){
    clearTimeout(nameDebounce);
    nameDebounce = setTimeout(onNameInput, 300);
  });
  document.querySelectorAll('details[id^="sel-"]').forEach(function(sel){
    var widgetId = sel.id.slice(4);
    var deviceId = sel.dataset.device, role = sel.dataset.role, type = sel.dataset.type;
    var current = sel.dataset.current || null;
    var name = document.getElementById('card-' + deviceId).dataset.name;
    fetchCandidates(type, role, name, false, function(data){
      fillRole(sel, data, current);
    });
  });
});
</script>"""

        body = PAGE_HEAD + f"""
<nav><a href="/">Settings</a><a href="/devices" class="active">SuperLink</a><a href="/chime">Chime</a><a href="/entities">All entities</a></nav>
<h1>Virtual SuperLink devices</h1>
{gateway_form}
<p>Create a device, name it, and pick its type - candidate HA entities for each role slot are ranked by how well
they match the device's name. If the right entity isn't ranked near the top, check "Desired entity not shown here"
to search the full list of entities that could fill that role.</p>
<button class="btn" type="button" onclick="openCreateDialog()">+ New Device</button>

<dialog id="create-dialog">
  <h3 style="margin-top:0">Create SuperLink Device</h3>
  <p>Name<br><input type="text" id="cd-name" placeholder="e.g. Front Door"></p>
  <p>Type<br>
    <select id="cd-type" onchange="onTypeChange()" style="width:100%">
      <option value="">Select a SuperLink type...</option>
      {type_opts}
    </select>
  </p>
  <div id="cd-roles"></div>
  <label class="inline" style="margin-top:.6rem"><input type="checkbox" id="cd-published"> Publish to Protect immediately (leave unchecked to save as a draft)</label>
  <menu>
    <button class="btn danger" type="button" onclick="document.getElementById('create-dialog').close()">Cancel</button>
    <button class="btn" type="button" onclick="submitCreateDevice()">Create</button>
  </menu>
</dialog>

<h2>{len(devices)} device(s)</h2>
{''.join(cards) if cards else '<p class="counts">No virtual devices yet - click "+ New Device" above.</p>'}
{script}
""" + PAGE_FOOT
        self._send(body)

    # --- virtual USL gateway ---

    def gateway_save(self, form):
        enabled = form.get("enabled") == "1"
        changed = enabled != sb_config.gateway_enabled()
        _save_json(sb_config.GATEWAY_CONFIG_FILE, {"enabled": enabled})
        # The container's launcher watches the file itself; systemd needs the
        # units restarted so their ExecCondition is evaluated again.
        if changed and not sb_config.RUN_DIR:
            sb_config.restart_services(*sb_config.GATEWAY_SERVICES)
        self.redirect("/devices?gateway_saved=1")

    # --- virtual chime ---

    def chime_save(self, form):
        old = load_chime_config()
        cfg = {"name": form.get("name", "").strip()[:CHIME_NAME_MAX],
               "enabled": form.get("enabled") == "1",
               "apply_volume": form.get("apply_volume") == "1",
               "media_players": [p for p in self.form_multi.get("players", []) if p]}
        _save_json(CHIME_CONFIG_FILE, cfg)
        # The enabled flag gates the connection to Protect; speakers and volume
        # are read on every ring, the name is the admin's only, and Protect owns
        # the ringtone list.
        if bool(old.get("enabled")) != cfg["enabled"]:
            restart_chime_service()
        self.redirect("/chime?saved=1")

    def chime_test(self, form):
        try:
            track_no = int(form.get("track_no", "0"))
        except ValueError:
            self._send_json({"ok": False, "error": "bad track"}, status=400)
            return
        try:
            import chime  # deferred: needs the gateway env, only on the CT
        except Exception as e:
            self._send_json({"ok": False, "error": f"chime module unavailable: {e}"}, status=500)
            return
        threading.Thread(target=chime.play_track, args=(track_no,),
                         kwargs={"repeat": 1}, daemon=True).start()
        self._send_json({"ok": True})

    def siren_test(self, form):
        """Try a siren's speakers or strobe with the form's current (maybe
        unsaved) choices. The melody is the one Protect last sent this
        device, else the fallback tone."""
        kind = form.get("kind", "")
        if kind == "sound":
            entities = [e for e in split_role(form.get("entities")) if e.startswith("media_player.")]
            roles = {"primary": ",".join(entities)}
        elif kind == "strobe":
            entities = [e for e in split_role(form.get("entities"))
                        if e.startswith(("light.", "switch."))]
            roles = {"light": ",".join(entities)}
        else:
            self._send_json({"ok": False, "error": "unknown test"}, status=400)
            return
        if not entities:
            self._send_json({"ok": False, "error": "choose an entity first"}, status=400)
            return
        try:
            raw = json.loads(form.get("volumes") or "{}")
        except ValueError:
            raw = {}
        volumes = {}
        for e in entities:
            try:
                volumes[e] = max(0, min(100, int(raw[e])))
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
        color = form.get("color", "").strip().lower()
        colors = {"light": color} if HEX_COLOR.fullmatch(color) else {}
        secs = parse_interval(form.get("interval", "")) if kind == "strobe" else None
        intervals = {"light": secs} if secs is not None else {}
        device_id = form.get("device_id", "")
        rtttl = stored_siren_rtttl(device_id) if kind == "sound" else None
        try:
            import siren  # deferred: needs the gateway env, only on the CT
        except Exception as e:
            self._send_json({"ok": False, "error": f"siren module unavailable: {e}"}, status=500)
            return
        siren.test(kind, device_id or "new", roles, volumes, colors, rtttl, intervals)
        self._send_json({"ok": True, "seconds": siren.TEST_SOUND_SECONDS if kind == "sound"
                         else siren.TEST_LIGHT_SECONDS})

    def page_chime(self, query):
        cfg = load_chime_config()
        state = _load_json(CHIME_STATE_FILE, {})
        players = []
        err = ""
        try:
            states = fetch_ha_states(load_ha_config())
            players = sorted((s["entity_id"], s.get("attributes", {}).get("friendly_name") or s["entity_id"])
                             for s in states if s["entity_id"].startswith("media_player."))
        except Exception as e:
            err = f'<p class="err">Could not fetch media players from HA: {html.escape(str(e))}</p>'
        chosen = set(chime_config_players(cfg))
        known = {eid for eid, _ in players}
        choices = [(eid, f"{fn} ({eid})", eid in chosen, fn) for eid, fn in players]
        choices += [(eid, f"{eid} (not in HA)", True, eid) for eid in sorted(chosen - known)]
        opts = "".join(
            f'<label class="opt"><input type="checkbox" name="players" value="{html.escape(eid)}"'
            f' data-label="{html.escape(short)}"{" checked" if on else ""}> {html.escape(text)}</label>'
            for eid, text, on, short in choices) or '<span class="hint">No media players in HA.</span>'
        picked = [short for _, _, on, short in choices if on]
        summary = (", ".join(picked) if len(picked) <= 2 else f"{len(picked)} speakers selected") \
            if picked else "No speakers selected"
        name = str(cfg.get("name") or "")
        rows = []
        for n, e in load_chime_ringtones():
            kb = f"{int(e.get('size', 0)) / 1024:.0f} KB" if e.get("size") else ""
            rows.append(f"""<tr>
<td class="mono">{n}</td><td>{html.escape(str(e.get('name', '')))}</td>
<td>{kb}</td><td class="mono">{html.escape(str(e.get('received_at', '')))}</td>
<td><button class="btn small" type="button" onclick="testTrack({n}, this)">Test</button></td></tr>""")
        if not rows:
            rows.append('<tr><td colspan="5" class="hint">None yet. Protect pushes its ringtones '
                        'shortly after the adopted chime connects.</td></tr>')
        status = ('<span class="pill published">Adopted</span>' if state.get("adopted")
                  else '<span class="pill draft">Not adopted</span>')
        fw = html.escape(sb_config.chime_fw_version(CHIME_STATE_FILE))
        fw_note = (f' (updated {html.escape(str(state["fw_updated_at"]))})'
                   if state.get("fw_updated_at") else "")
        saved = '<p class="ok">Saved.</p>' if query.get("saved") else ""
        body = PAGE_HEAD + f"""
<nav><a href="/">Settings</a><a href="/devices">SuperLink</a><a href="/chime" class="active">Chime</a><a href="/entities">All entities</a></nav>
<h1>{html.escape(name) if name else "Virtual chime"} {status}</h1>
<p>Presents a UniFi <b>Smart PoE Chime</b> to Protect. Adopt it in Protect, pair it with a doorbell,
and pick the doorbell's ringtone there. Protect copies its ringtones (the built-in ones and any you upload)
to the chime, and doorbell rings and the play button on the chime's settings in Protect play the chosen
one on the speakers below. Removing the chime in Protect factory-resets it, and it is offered for adoption again.</p>
<p class="hint">Firmware {fw}{fw_note}. Protect's firmware updates are simulated: the version is named
by the image md5 from the firmware catalogue, then the chime reconnects reporting it.</p>
{err}{saved}
<form method="post" action="/chime/save" class="card">
  <label for="chime-name"><b>Name</b></label>
  <input type="text" id="chime-name" name="name" maxlength="{CHIME_NAME_MAX}" value="{html.escape(name)}"
    placeholder="e.g. Front door chime" style="max-width:480px">
  <span class="hint">Shown only here and in the browser tab, to tell this container's chime apart from others.
  Protect keeps its own name for the device.</span>
  <label class="inline"><input type="checkbox" name="enabled" value="1"{" checked" if cfg.get("enabled") else ""}>
    Enabled (advertise the chime to Protect)</label>
  <label class="inline"><input type="checkbox" name="apply_volume" value="1"{" checked" if cfg.get("apply_volume") else ""}>
    Apply Protect's ring volume to the speakers (restored after the ring)</label>
  <h2>Speakers</h2>
  <details class="multi" id="players">
    <summary>{html.escape(summary)}</summary>
    <div class="menu"><input type="search" class="menu-filter" placeholder="Type to filter by name or entity id" autocomplete="off">{opts}</div>
  </details>
  <span class="hint">Home Assistant media players that play the chime; tick as many as you like.
  They fetch the ringtone from this container over HTTP on port {CHIME_RINGTONE_PORT}.</span>
  <p><button class="btn" type="submit">Save</button></p>
</form>
<div class="card">
  <h2>Ringtones from Protect</h2>
  <div class="table-wrap"><table>
    <thead><tr><th>Track</th><th>Name</th><th>Size</th><th>Received</th><th></th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table></div>
</div>
<script>
(function(){{
  var d = document.getElementById('players');
  if (!d) return;
  var sum = d.querySelector('summary');
  d.addEventListener('change', function(){{
    var on = Array.prototype.map.call(d.querySelectorAll('input:checked'), function(i){{ return i.dataset.label; }});
    sum.textContent = !on.length ? 'No speakers selected'
      : (on.length <= 2 ? on.join(', ') : on.length + ' speakers selected');
  }});
  document.addEventListener('click', function(e){{ if (d.open && !d.contains(e.target)) d.open = false; }});
  var f = d.querySelector('.menu-filter');
  var filt = function(){{
    var words = f.value.trim().toLowerCase().split(/\\s+/).filter(Boolean);
    d.querySelectorAll('label.opt').forEach(function(l){{
      var hay = l.textContent.toLowerCase();
      l.hidden = !(l.querySelector('input').checked || words.every(function(w){{ return hay.indexOf(w) >= 0; }}));
    }});
  }};
  f.addEventListener('input', filt);
  f.addEventListener('keydown', function(e){{ if (e.key === 'Enter') e.preventDefault(); if (e.key === 'Escape') d.open = false; }});
  d.addEventListener('toggle', function(){{ if (d.open) f.focus(); else if (f.value){{ f.value = ''; filt(); }} }});
}})();
function testTrack(n, btn){{
  btn.disabled = true;
  fetch('/chime/test', {{method:'POST', headers:{{'Content-Type':'application/x-www-form-urlencoded'}}, body:'track_no='+n}})
    .then(function(r){{ return r.json(); }})
    .then(function(j){{ btn.textContent = j.ok ? 'Playing' : ('Failed: ' + (j.error||'')); }})
    .finally(function(){{ setTimeout(function(){{ btn.disabled=false; btn.textContent='Test'; }}, 3000); }});
}}
</script>
""" + PAGE_FOOT
        self._send(body)


CHIME_RINGTONE_DIR = sb_config.data_path("ringtones")
CHIME_RINGTONE_PORT = sb_config.port("CHIME_RINGTONE_PORT")


CHIME_NAME_MAX = 64


LORA_SENSORS_FILE = sb_config.data_path("lora_sensors.json")


def stored_siren_rtttl(device_id):
    """The melody Protect last configured on this siren, or None."""
    if not re.fullmatch(r"[0-9a-f]{8}", device_id or ""):
        return None
    entry = _load_json(LORA_SENSORS_FILE, {}).get(("0253" + device_id).upper(), {})
    raw = entry.get("props", {}).get("37")
    try:
        value = bytes.fromhex(raw) if raw else b""
    except ValueError:
        return None
    return value[1:].decode("ascii", "replace") if len(value) > 1 and value[0] == 1 else None


def load_chime_config():
    return _load_json(CHIME_CONFIG_FILE, {"enabled": False, "apply_volume": False, "media_players": []})


def chime_display_name():
    cfg = load_chime_config()
    return str(cfg.get("name") or "").strip() if isinstance(cfg, dict) else ""


def chime_config_players(cfg):
    """Speakers from chime.json: top-level media_players, or (older files) the
    union of the per-track lists."""
    if "media_players" in cfg:
        return [p for p in cfg.get("media_players") or [] if p]
    out = []
    for t in cfg.get("tracks", []):
        players = t.get("media_players")
        if players is None:
            players = [t["media_player"]] if t.get("media_player") else []
        out += [p for p in players if p and p not in out]
    return out


def load_chime_ringtones():
    """[(track_no, entry)] for ringtones Protect has pushed that are on disk."""
    index = _load_json(os.path.join(CHIME_RINGTONE_DIR, "index.json"), {})
    out = []
    for k, e in index.items():
        if k.isdigit() and os.path.exists(os.path.join(CHIME_RINGTONE_DIR, f"{k}.mp3")):
            out.append((int(k), e))
    return sorted(out)


def restart_chime_service():
    sb_config.restart_services("chime")


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"SuperBridge admin UI listening on :{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
