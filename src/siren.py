"""Virtual USL Siren playback, run inside lora_gateway.

Protect sounds a siren with one PROPERTY_SET (service.js loraSirenPlay):
ALARM_SOUND_CONFIG carries an RTTTL melody, ALARM_SOUND_CONTROL {enabled,
volume, duration ms}, and ALARM_LIGHT_CONFIG / ALARM_LIGHT_CONTROL do the same
for the light. loraSirenStop sends both controls disabled. lora_gateway hands
every applied siren PROPERTY_SET to handle_set().

Sound: the RTTTL is rendered to a WAV by our own synthesizer (no Ubiquiti
audio is shipped or copied), served over plain HTTP on SIREN_AUDIO_PORT, and
played on the device's mapped HA media players at Protect's volume, again and
again until the deadline. A renewal ("until stopped" re-sends every 300 s)
only moves the deadline. The optional HA siren entity is turned on for the
same span, the optional light while LIGHT_CONTROL is on.
"""

import array
import hashlib
import http.server
import json
import math
import os
import re
import struct
import threading
import time
import urllib.request
import wave

import ha_link
import sb_config

BASE = sb_config.DATA_DIR
HA_CONFIG_FILE = f"{BASE}/ha_config.json"
AUDIO_DIR = f"{BASE}/siren_audio"
SIREN_AUDIO_PORT = sb_config.port("SIREN_AUDIO_PORT")  # plain HTTP: HA media players fetch the tone here
GATEWAY_IP = sb_config.env("GATEWAY_IP")

PROP_ALARM_SOUND_CONTROL = 36
PROP_ALARM_SOUND_CONFIG = 37
PROP_ALARM_LIGHT_CONTROL = 38
PROP_ALARM_LIGHT_CONFIG = 39
SOUND_PATTERN_RTTTL = 1

SAMPLE_RATE = 22050
CLIP_MAX_SECONDS = 30
MIN_CLIP_SECONDS = 1
TICK_SECONDS = 0.5
FLASH_SECONDS = 3.0  # strobe default: on/off this often while the light control runs
MIN_FLASH_SECONDS, MAX_FLASH_SECONDS = 0.5, 10.0


def flash_seconds(value):
    """A strobe interval in tenths of a second, clamped; FLASH_SECONDS when
    blank or not a number."""
    try:
        secs = round(float(value), 1)
    except (TypeError, ValueError):
        return FLASH_SECONDS
    if secs != secs:  # NaN
        return FLASH_SECONDS
    return max(MIN_FLASH_SECONDS, min(MAX_FLASH_SECONDS, secs))
MAX_AUDIO_FILES = 20
TEST_SOUND_SECONDS = 6   # admin "Test siren sound"
TEST_LIGHT_SECONDS = 10  # admin "Test strobe": a few on/off flashes
# Speakers act on media_stop a little late: their volume is put back only
# once none reports playing, plus this settle time, or after the cap.
RESTORE_SETTLE_SECONDS = 1.5
RESTORE_WAIT_MAX_SECONDS = 10
COLOR_MODES = {"hs", "xy", "rgb", "rgbw", "rgbww"}
# Attributes that put a colour light back the way it was, by color_mode.
_RESTORE_COLOR_ATTR = {"color_temp": "color_temp_kelvin", "hs": "hs_color", "xy": "xy_color",
                       "rgb": "rgb_color", "rgbw": "rgbw_color", "rgbww": "rgbww_color"}
# Our own fallback when Protect sent no usable melody: a slow hi-lo.
FALLBACK_RTTTL = ":d=4,o=6,b=100:a,e,a,e"

_log = print


# --- RTTTL -------------------------------------------------------------------

_NOTE_INDEX = {"c": 0, "c#": 1, "d": 2, "d#": 3, "e": 4, "f": 5, "f#": 6,
               "g": 7, "g#": 8, "a": 9, "a#": 10, "b": 11}
_NOTE_RE = re.compile(r"^(\d{1,2})?([a-gp])(#?)(\.?)([4-8]?)(\.?)$")


def parse_rtttl(text):
    """[(frequency Hz or 0 for a rest, seconds)], or [] when unusable."""
    try:
        _, defaults, body = str(text).split(":", 2)
    except ValueError:
        return []
    d, o, b = 4, 6, 63
    for part in defaults.split(","):
        key, _, val = part.strip().lower().partition("=")
        if val.isdigit():
            if key == "d":
                d = int(val)
            elif key == "o":
                o = int(val)
            elif key == "b":
                b = int(val)
    if d not in (1, 2, 4, 8, 16, 32, 64) or not 4 <= o <= 8 or not 1 <= b <= 2000:
        return []
    whole = 4 * 60 / b
    notes = []
    for tok in body.lower().replace(" ", "").split(",")[:256]:
        m = _NOTE_RE.match(tok)
        if not m:
            return []
        dur = int(m.group(1)) if m.group(1) else d
        if dur not in (1, 2, 4, 8, 16, 32, 64):
            return []
        secs = whole / dur * (1.5 if m.group(4) or m.group(6) else 1)
        if m.group(2) == "p":
            notes.append((0.0, secs))
            continue
        octave = int(m.group(5)) if m.group(5) else o
        idx = _NOTE_INDEX.get(m.group(2) + m.group(3))
        if idx is None:  # e# / b#
            return []
        notes.append((440.0 * 2 ** ((idx - 9) / 12 + (octave - 4)), secs))
    if sum(s for _, s in notes) < 0.02:
        return []
    return notes


def render_wav(notes, seconds, path):
    """Loop the melody for `seconds` into a mono 16-bit WAV at path.
    Phase-continuous so fast warbles don't click; a touch of 3rd harmonic
    gives it a piezo edge."""
    total = int(seconds * SAMPLE_RATE)
    samples = array.array("h")
    phase, n, i = 0.0, 0, 0
    two_pi = 2 * math.pi
    amp = 0.55 * 32767
    while n < total:
        freq, secs = notes[i % len(notes)]
        i += 1
        count = min(max(1, int(secs * SAMPLE_RATE)), total - n)
        if freq <= 0:
            samples.extend([0] * count)
        else:
            step = two_pi * freq / SAMPLE_RATE
            for _ in range(count):
                samples.append(int(amp * (math.sin(phase) + 0.3 * math.sin(3 * phase)) / 1.3))
                phase += step
            phase %= two_pi
        n += count
    if samples.itemsize == 2 and struct.pack("=h", 1) != struct.pack("<h", 1):
        samples.byteswap()
    tmp = path + ".tmp"
    with wave.open(tmp, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(samples.tobytes())
    os.replace(tmp, path)


def clip_for(rtttl, seconds):
    """(file name, seconds) of a clip of the melody, rendered once."""
    notes = parse_rtttl(rtttl) if rtttl else []
    if not notes:
        if rtttl:
            _log(f"  siren: unusable RTTTL {rtttl!r}, playing the fallback tone")
        rtttl, notes = FALLBACK_RTTTL, parse_rtttl(FALLBACK_RTTTL)
    seconds = max(MIN_CLIP_SECONDS, min(CLIP_MAX_SECONDS, int(math.ceil(seconds))))
    name = hashlib.sha1(f"{rtttl}|{seconds}".encode()).hexdigest()[:16] + ".wav"
    os.makedirs(AUDIO_DIR, exist_ok=True)
    path = os.path.join(AUDIO_DIR, name)
    if not os.path.exists(path):
        _prune_audio()
        render_wav(notes, seconds, path)
    return name, seconds


def _prune_audio():
    try:
        files = sorted((os.path.join(AUDIO_DIR, f) for f in os.listdir(AUDIO_DIR)),
                       key=os.path.getmtime)
    except OSError:
        return
    for f in files[:-MAX_AUDIO_FILES]:
        try:
            os.remove(f)
        except OSError:
            pass


def clip_url(name):
    return f"http://{GATEWAY_IP}:{SIREN_AUDIO_PORT}/siren/{name}"


# --- Property values ---------------------------------------------------------

def decode_sound_control(value):
    """(enabled, volume 0-100, duration seconds)."""
    if len(value) != 6:
        return False, 0, 0
    flags, volume, ms = struct.unpack(">BBI", value)
    return bool(flags & 1), min(volume, 100), ms / 1000


def decode_light_control(value):
    """(enabled, duration seconds)."""
    if len(value) != 5:
        return False, 0
    flags, ms = struct.unpack(">BI", value)
    return bool(flags & 1), ms / 1000


def decode_sound_config(value):
    """The RTTTL text, or None."""
    if len(value) > 1 and value[0] == SOUND_PATTERN_RTTTL:
        return value[1:].decode("ascii", "replace")
    return None


# --- Home Assistant ----------------------------------------------------------

def _ha(method, path, payload=None):
    with open(HA_CONFIG_FILE) as f:
        cfg = json.load(f)
    if not cfg.get("base_url") or not cfg.get("token"):
        raise RuntimeError("HA is not configured (ha_config.json)")
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + path, data=data, method=method,
        headers={"Authorization": "Bearer " + cfg["token"],
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        body = r.read()
    return json.loads(body) if body else None


def _call(domain, service, data, what):
    try:
        _ha("POST", f"/api/services/{domain}/{service}", data)
        return True
    except Exception as e:  # noqa: BLE001 - one failure must not stop the alarm
        _log(f"  siren: {what} failed: {e!r}")
        return False


def _state(entity_id):
    try:
        return _ha("GET", f"/api/states/{entity_id}") or {}
    except Exception as e:  # noqa: BLE001
        _log(f"  siren: HA state {entity_id} failed: {e!r}")
        return {}


def split_entities(value):
    return [e.strip() for e in str(value or "").split(",")
            if e.strip() and not e.strip().startswith("__")]


# --- Per-device controller ---------------------------------------------------

_lock = threading.Lock()
_active = {}  # mac -> _Siren


class _Siren:
    """Runs one device's alarm until its sound and light deadlines pass."""

    def __init__(self, mac, roles, volumes=None, colors=None, test=False, intervals=None):
        self.mac, self.test = mac, test
        self.set_roles(roles, volumes, colors, intervals)
        self.sound_until = self.light_until = 0.0
        self.volume, self.rtttl = 100, None
        self.sounding = self.lit = False
        self.restore, self.pending_restore = {}, {}
        self.restore_after = self.restore_by = 0.0
        self.lamps = {}  # light entity -> {"was_on", "restore", "rgb"}
        self.light_on, self.next_flash = False, 0.0
        self.clip_secs, self.played_at, self.seen_playing = 0, 0.0, False

    def set_roles(self, roles, volumes=None, colors=None, intervals=None):
        roles = roles or {}
        self.light_rgb = hex_to_rgb((colors or {}).get("light"))
        self.flash_seconds = flash_seconds((intervals or {}).get("light"))
        self.players = split_entities(roles.get("primary"))
        self.max_volume = {}
        for p, v in (volumes or {}).items():
            try:
                self.max_volume[p] = max(0, min(100, int(v)))
            except (TypeError, ValueError):
                pass
        self.sirens = split_entities(roles.get("siren"))
        self.lights = split_entities(roles.get("light"))

    def run(self):
        try:
            while True:
                if not self.test and not _still_present(self.mac):
                    with _lock:
                        if self.sound_until or self.light_until:
                            _log(f"  siren {self.mac}: unpublished, silencing")
                        self.sound_until = self.light_until = 0.0
                with _lock:
                    now = time.time()
                    want_sound = self.sound_until > now
                    want_light = self.light_until > now
                    if not (want_sound or want_light or self.sounding or self.lit
                            or self.pending_restore):
                        _active.pop(self.mac, None)
                        return
                    remaining = self.sound_until - now
                    volume, rtttl = self.volume, self.rtttl
                if want_sound and not self.sounding:
                    self._begin_sound(volume)
                if want_sound and self.players and remaining >= MIN_CLIP_SECONDS and self._clip_done():
                    self._play(rtttl, remaining)
                if not want_sound and self.sounding:
                    self._end_sound()
                if self.pending_restore and not self.sounding:
                    self._restore_volumes()
                if want_light and not self.lit:
                    self._begin_light()
                elif want_light and self.lights and time.time() >= self.next_flash:
                    self._flash()
                if not want_light and self.lit:
                    self._end_light()
                # While flashing, wake for the next flash so intervals in
                # tenths of a second are kept, not rounded to the tick.
                pause = TICK_SECONDS
                if want_light and self.lights and self.lit:
                    pause = min(pause, max(0.02, self.next_flash - time.time()))
                time.sleep(pause)
        except Exception as e:  # noqa: BLE001
            _log(f"  siren {self.mac}: controller failed: {e!r}")
            with _lock:
                _active.pop(self.mac, None)

    def _begin_sound(self, volume):
        self.sounding, self.played_at, self.seen_playing = True, 0.0, False
        _log(f"  siren {self.mac}: sounding at volume {volume} on "
             f"{', '.join(self.players) or '(no speakers)'}"
             + (f" + {', '.join(self.sirens)}" if self.sirens else ""))
        # Each speaker plays at its own maximum (set in the admin UI) scaled
        # by Protect's siren volume, so Protect at 100 never pushes a speaker
        # past what it was configured for. A speaker with no maximum keeps
        # its current level.
        # Restarted before the last run's volumes were put back: those are
        # still the levels from before the alarm.
        self.restore, self.pending_restore = self.pending_restore, {}
        for p in self.players:
            cap = self.max_volume.get(p)
            if cap is None:
                _log(f"  siren {self.mac}: {p} has no max volume set; leaving its level")
                continue
            if p not in self.restore:
                level = (_state(p).get("attributes") or {}).get("volume_level")
                if level is not None:
                    self.restore[p] = level
            target = round(cap * volume / 100) / 100
            _call("media_player", "volume_set", {"entity_id": p, "volume_level": target},
                  f"volume_set {p} {target:.2f}")
        if self.sirens:
            self._switch_siren("turn_on")

    def _clip_done(self):
        if not self.played_at:
            return True
        playing = any(_state(p).get("state") in ("playing", "buffering") for p in self.players)
        if playing:
            self.seen_playing = True
            return False
        return self.seen_playing or time.time() - self.played_at > self.clip_secs + 3

    def _play(self, rtttl, remaining):
        name, secs = clip_for(rtttl, remaining)
        self.clip_secs, self.played_at, self.seen_playing = secs, time.time(), False
        _log(f"  siren {self.mac}: play {secs} s clip {name}, {remaining:.0f} s left")
        _call("media_player", "play_media",
              {"entity_id": self.players, "media_content_id": clip_url(name),
               "media_content_type": "music"}, "play_media")

    def _end_sound(self):
        self.sounding = False
        _log(f"  siren {self.mac}: stopped")
        if self.players and self.played_at:
            _call("media_player", "media_stop", {"entity_id": self.players}, "media_stop")
        now = time.time()
        self.pending_restore, self.restore = self.restore, {}
        self.restore_after = now + RESTORE_SETTLE_SECONDS
        self.restore_by = now + RESTORE_WAIT_MAX_SECONDS
        self.played_at = 0.0
        if self.sirens:
            self._switch_siren("turn_off")

    def _restore_volumes(self):
        now = time.time()
        if now < self.restore_after:
            return
        if now < self.restore_by and any(
                _state(p).get("state") in ("playing", "buffering") for p in self.pending_restore):
            self.restore_after = now + RESTORE_SETTLE_SECONDS  # settle after it stops
            return
        for p, level in self.pending_restore.items():
            _call("media_player", "volume_set", {"entity_id": p, "volume_level": level},
                  f"volume restore {p}")
        self.pending_restore = {}

    def _switch_siren(self, service):
        # Each a siren entity or a switch (ring-mqtt, Konnected): call
        # every entity's own domain.
        for e in self.sirens:
            domain = e.split(".", 1)[0]
            _call(domain, service, {"entity_id": e}, f"{domain}.{service} {e}")

    def _switch_lights(self, on):
        """Every strobe light on or off together (one flash phase)."""
        for e in self.lights:
            self._switch_lamp(e, on, None)
        self.light_on, self.next_flash = on, time.time() + self.flash_seconds

    def _switch_lamp(self, entity, on, extra):
        domain = entity.split(".", 1)[0]
        service = "turn_on" if on else "turn_off"
        data = {"entity_id": entity}
        if on and domain == "light":
            if extra is not None:
                data.update(extra)
            elif self.lamps.get(entity, {}).get("rgb"):
                data["rgb_color"] = self.light_rgb
        _call(domain, service, data, f"{domain}.{service} {entity}")

    def _begin_light(self):
        # The strobes flash together: on and off every flash_seconds until
        # the light control ends, then each goes back to how it was.
        self.lit = True
        if not self.lights:
            return
        self.lamps = {}
        for e in self.lights:
            state = dict(_state(e), entity_id=e)
            was_on = state.get("state") == "on"
            rgb = bool(self.light_rgb) and supports_color(state)
            self.lamps[e] = {"was_on": was_on, "rgb": rgb,
                             "restore": light_restore_data(state.get("attributes") or {})
                             if was_on and rgb else None}
        on_already = [e for e in self.lights if self.lamps[e]["was_on"]]
        _log(f"  siren {self.mac}: flashing {', '.join(self.lights)} every {self.flash_seconds:g} s"
             + (f" (was on: {', '.join(on_already)})" if on_already else ""))
        # Start with on, unless every light already is.
        self._switch_lights(len(on_already) < len(self.lights)
                            or any(l["rgb"] for l in self.lamps.values()))

    def _flash(self):
        self._switch_lights(not self.light_on)

    def _end_light(self):
        self.lit = False
        for e, lamp in self.lamps.items():
            if lamp["was_on"] and lamp["rgb"]:
                # Flashing changed its colour: put colour and brightness back.
                self._switch_lamp(e, True, lamp["restore"] or {})
            elif self.light_on != lamp["was_on"]:
                self._switch_lamp(e, lamp["was_on"], None)
        if self.lamps:
            _log(f"  siren {self.mac}: strobe lights back as they were")
        self.lamps = {}


def hex_to_rgb(value):
    """[r, g, b] from '#rrggbb', or None."""
    m = re.fullmatch(r"#([0-9a-fA-F]{6})", str(value or ""))
    return [int(m.group(1)[i:i + 2], 16) for i in (0, 2, 4)] if m else None


def supports_color(state):
    """Whether an HA light can be set to an RGB colour."""
    if not str(state.get("entity_id", "")).startswith("light."):
        return False
    modes = (state.get("attributes") or {}).get("supported_color_modes") or []
    return bool(COLOR_MODES & set(modes))


def light_restore_data(attrs):
    """turn_on data that puts a light back to its colour and brightness."""
    out = {}
    if attrs.get("brightness") is not None:
        out["brightness"] = attrs["brightness"]
    key = _RESTORE_COLOR_ATTR.get(attrs.get("color_mode"))
    if key and attrs.get(key) is not None:
        out[key] = attrs[key]
    return out


def _still_present(mac):
    try:
        return (ha_link.linked_device(mac) is not None
                or any(t["mac"] == mac for t in ha_link.test_sensors()))
    except Exception:  # noqa: BLE001 - a bad read must not silence an alarm
        return True


def handle_set(mac, roles, props, stored, volumes=None, colors=None, intervals=None):
    """Act on an applied siren PROPERTY_SET. props: [(pid, ch, value bytes)];
    stored: the device's stored props ({"37": hex, ...}) after the SET;
    volumes: each speaker's maximum volume, {entity_id: 0-100};
    colors: {"light": "#rrggbb"} for a colour strobe;
    intervals: {"light": seconds} between strobe flashes (tenths allowed)."""
    by_pid = {pid: value for pid, ch, value in props if ch == 0}
    sound = by_pid.get(PROP_ALARM_SOUND_CONTROL)
    light = by_pid.get(PROP_ALARM_LIGHT_CONTROL)
    if sound is None and light is None:
        return
    cfg = by_pid.get(PROP_ALARM_SOUND_CONFIG)
    if cfg is None and stored.get(str(PROP_ALARM_SOUND_CONFIG)):
        cfg = bytes.fromhex(stored[str(PROP_ALARM_SOUND_CONFIG)])
    rtttl = decode_sound_config(cfg) if cfg else None
    with _lock:
        now = time.time()
        s = _active.get(mac)
        new = s is None
        if new:
            s = _Siren(mac, roles, volumes, colors, intervals=intervals)
        else:
            s.set_roles(roles, volumes, colors, intervals)
        if sound is not None:
            on, volume, secs = decode_sound_control(sound)
            if on and secs > 0:
                renew = s.sound_until > now
                s.sound_until, s.volume, s.rtttl = now + secs, volume, rtttl
                _log(f"  siren {mac}: sound {'renewed' if renew else 'on'} for {secs:.0f} s, "
                     f"volume {volume}, rtttl {rtttl!r}")
            else:
                s.sound_until = 0.0
                _log(f"  siren {mac}: sound off")
        if light is not None:
            on, secs = decode_light_control(light)
            s.light_until = now + secs if on and secs > 0 else 0.0
        if new and (s.sound_until > now or s.light_until > now):
            _active[mac] = s
            threading.Thread(target=s.run, daemon=True).start()


def test(kind, key, roles, volumes=None, colors=None, rtttl=None, intervals=None):
    """Admin test: kind "sound" plays the melody on the speakers at their
    max volume for TEST_SOUND_SECONDS; "strobe" flashes the light for
    TEST_LIGHT_SECONDS. key names the test so a second click renews it."""
    mac = f"test-{kind}-{key}"
    with _lock:
        now = time.time()
        s = _active.get(mac)
        new = s is None
        if new:
            s = _Siren(mac, roles, volumes, colors, test=True, intervals=intervals)
        else:
            s.set_roles(roles, volumes, colors, intervals)
        if kind == "sound":
            s.sound_until, s.volume, s.rtttl = now + TEST_SOUND_SECONDS, 100, rtttl
        else:
            s.light_until = now + TEST_LIGHT_SECONDS
        _log(f"  siren test {kind} ({key}): {roles}")
        if new:
            _active[mac] = s
            threading.Thread(target=s.run, daemon=True).start()


def stop(mac):
    """Silence a device (unpublished, unadopted)."""
    with _lock:
        s = _active.get(mac)
        if s:
            s.sound_until = s.light_until = 0.0


# --- Audio server ------------------------------------------------------------

class _AudioHandler(http.server.BaseHTTPRequestHandler):
    def _send(self, head):
        path = self.path.split("?", 1)[0]
        name = path.rsplit("/", 1)[-1]
        ok = (path.startswith("/siren/") and re.fullmatch(r"[0-9a-f]{16}\.wav", name)
              and os.path.exists(os.path.join(AUDIO_DIR, name)))
        if not ok:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with open(os.path.join(AUDIO_DIR, name), "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def do_GET(self):
        self._send(False)

    def do_HEAD(self):
        self._send(True)

    def log_message(self, fmt, *args):
        pass


def start(log):
    """Serve siren audio. Called once from lora_gateway.main()."""
    global _log
    _log = log

    def serve():
        try:
            httpd = http.server.ThreadingHTTPServer(("0.0.0.0", SIREN_AUDIO_PORT), _AudioHandler)
        except OSError as e:
            _log(f"  siren: audio server not started on :{SIREN_AUDIO_PORT}: {e!r}")
            return
        _log(f"siren audio served on http://{GATEWAY_IP}:{SIREN_AUDIO_PORT}/siren/")
        httpd.serve_forever()

    threading.Thread(target=serve, daemon=True).start()
