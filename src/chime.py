#!/usr/bin/env python3
"""Virtual UniFi Chime (UP Chime PoE) backed by Home Assistant media players.

Protect adopts it like a real chime: discovery (discovery_responder.py) shows
an adoptable "UP Chime PoE"; adoption POSTs the token to https://<ip>:8080/api/adopt;
the chime then dials the console's wss :7442 with subprotocol ucp4 and serves
Protect's requests. Protect pushes its ringtones (the four built-in ones and
any custom uploads) to the chime's HTTPS API, as it does to a real chime; they
are stored under ringtones/ and served over plain HTTP for HA media players.
A doorbell ring or Protect's test tone arrives as a playSpeaker request naming
a track, which is played on the configured HA media players. Firmware
updates are simulated: the version Protect installs is named by its md5 and
persisted, then the chime "reboots" (reconnects reporting the new version).

Spec: docs/specs/virtual-chime.md
"""
import base64
import datetime
import hashlib
import http.server
import json
import os
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.request
import zlib

import fw_catalog
import sb_config
from ws_client import encode_ws_frame, decode_frame

BASE = sb_config.DATA_DIR
CERT = f"{BASE}/cert.pem"
KEY = f"{BASE}/key.pem"
STATE_FILE = f"{BASE}/chime_state.json"
CONFIG_FILE = f"{BASE}/chime.json"
HA_CONFIG_FILE = f"{BASE}/ha_config.json"
RINGTONE_DIR = f"{BASE}/ringtones"
RINGTONE_INDEX = f"{RINGTONE_DIR}/index.json"

API_PORT = sb_config.port("CHIME_API_PORT")  # Protect dials 8080; the add-on redirects it here
RINGTONE_PORT = sb_config.port("CHIME_RINGTONE_PORT")  # plain HTTP: HA media players fetch ringtones from here
RINGTONE_MIN_TRACK, RINGTONE_MAX_TRACK = 1, 10  # Protect: 1-4 built-in, 5-10 custom
RINGTONE_MAX_BYTES = 5 * 1024 * 1024
CONSOLE_IP = sb_config.env("CONSOLE_IP")
CONSOLE_PORT = int(sb_config.env("CONSOLE_PORT", "7442"))
GATEWAY_IP = sb_config.env("GATEWAY_IP")
CHIME_MAC = sb_config.chime_mac()
DEVICE_ID, GUID = sb_config.chime_identity()
DEVICE_TYPE = "UP Chime PoE"
HARDWARE_REVISION = "1"
FUS_PRODUCT = "up-chime"
REBOOT_SECONDS = 15
FW_MAX_BYTES = 16 * 1024 * 1024
LINK_SPEED_MBPS = 1000

RING_MAX_SECONDS = 30
DEBOUNCE_SECONDS = 3
_START = time.time()


def log(msg):
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    print(f"{ts} {msg}", flush=True)


def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


_state_lock = threading.Lock()


def load_state():
    return _load_json(STATE_FILE, {"adopted": False, "token": None})


def update_state(**changes):
    """Merge changes into chime_state.json (adoption and firmware share it)."""
    with _state_lock:
        state = _load_json(STATE_FILE, {})
        if not isinstance(state, dict):
            state = {}
        state.update(changes)
        _save_json(STATE_FILE, state)
        return state


def current_version():
    return sb_config.chime_fw_version(STATE_FILE)


def load_config():
    return _load_json(CONFIG_FILE, {"enabled": False, "media_players": []})


def config_players(cfg):
    """The speakers every ringtone plays on.

    Older chime.json files kept speakers per track (`tracks[].media_players`,
    or a single `media_player`); their union is used until the file is saved.
    """
    players = cfg.get("media_players")
    if players is None:
        players = []
        for t in cfg.get("tracks", []):
            tp = t.get("media_players")
            if tp is None:
                tp = [t["media_player"]] if t.get("media_player") else []
            players += [p for p in tp if p not in players]
    return [p for p in players if p]


# --- Ringtones (pushed by Protect) ------------------------------------------

_ringtone_lock = threading.Lock()


def load_ringtones():
    """{track_no: {"name", "md5", "size", "received_at"}} for stored ringtones."""
    raw = _load_json(RINGTONE_INDEX, {})
    out = {}
    for k, v in (raw.items() if isinstance(raw, dict) else []):
        try:
            n = int(k)
        except ValueError:
            continue
        if isinstance(v, dict) and os.path.exists(ringtone_path(n)):
            out[n] = v
    return out


def ringtone_path(track_no):
    return f"{RINGTONE_DIR}/{int(track_no)}.mp3"


def ringtone_url(track_no, entry):
    # The md5 query busts speaker-side caches when Protect replaces a track.
    return f"http://{GATEWAY_IP}:{RINGTONE_PORT}/ringtones/{int(track_no)}.mp3?v={entry.get('md5', '')[:8]}"


def store_ringtone(track_no, filename, data):
    """Save a ringtone Protect uploaded; its name is the filename minus .mp3,
    which is how Protect maps a ringtone to a track (speakerTrackList name)."""
    name = os.path.basename(filename)
    if name.lower().endswith(".mp3"):
        name = name[:-4]
    md5 = hashlib.md5(data).hexdigest()
    with _ringtone_lock:
        os.makedirs(RINGTONE_DIR, exist_ok=True)
        tmp = ringtone_path(track_no) + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, ringtone_path(track_no))
        index = _load_json(RINGTONE_INDEX, {})
        index = index if isinstance(index, dict) else {}
        index[str(int(track_no))] = {
            "name": name, "md5": md5, "size": len(data),
            "received_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
        _save_json(RINGTONE_INDEX, index)
    log(f"  stored ringtone {track_no} {name!r} ({len(data)} bytes, md5 {md5})")


def delete_ringtone(track_no):
    with _ringtone_lock:
        index = _load_json(RINGTONE_INDEX, {})
        index = index if isinstance(index, dict) else {}
        entry = index.pop(str(int(track_no)), None)
        if os.path.isdir(RINGTONE_DIR):
            _save_json(RINGTONE_INDEX, index)
        try:
            os.remove(ringtone_path(track_no))
        except FileNotFoundError:
            pass
    log(f"  deleted ringtone {track_no} {(entry or {}).get('name')!r}")


def clear_ringtones():
    with _ringtone_lock:
        index = _load_json(RINGTONE_INDEX, {})
        tracks = set(index) if isinstance(index, dict) else set()
        if os.path.isdir(RINGTONE_DIR):
            tracks |= {f[:-4] for f in os.listdir(RINGTONE_DIR) if f.endswith(".mp3")}
            _save_json(RINGTONE_INDEX, {})
        for t in tracks:
            try:
                os.remove(ringtone_path(int(t)))
            except (ValueError, FileNotFoundError):
                pass
    return len(tracks)


# --- factory reset -----------------------------------------------------------

# Protect's unadopt ("Remove" on the chime) publishes devices.factoryReset, which
# sends a chime the UCP4 request "factoryReset" with an empty body. The others
# are accepted in case a firmware or console revision renames it.
RESET_ACTIONS = ("factoryReset", "resetToDefaults", "ResetToDefaults", "unadopt")


def factory_reset(reason):
    """Forget the adoption as a real chime does: drop the adopted flag and any
    token (discovery then shows the chime as adoptable again) and the ringtones
    Protect pushed (it pushes them again after the next adoption). The installed
    firmware version survives, as it does on hardware; chime.json (the admin's
    speakers and name) is not Protect's and is kept."""
    update_state(adopted=False, token=None)
    removed = clear_ringtones()
    log(f"factory reset ({reason}); cleared {removed} ringtone(s); "
        "advertising for adoption again")


def cert_fingerprint():
    with open(CERT) as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    h = hashlib.sha256(der).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


# --- UCP packet codec (service.js module 58738) ----------------------------
# A packet is a header partial then a body partial, each
# [type 1|2][format 1=json 2=string 3=buffer][compressed 0|1][0][u32 BE len][data].

def _partial(ptype, obj):
    if isinstance(obj, (bytes, bytearray)):
        fmt, data = 3, bytes(obj)
    elif isinstance(obj, str):
        fmt, data = 2, obj.encode()
    else:
        fmt, data = 1, json.dumps(obj, separators=(",", ":")).encode()
    return bytes([ptype, fmt, 0, 0]) + struct.pack(">I", len(data)) + data


def pack(header, body):
    return _partial(1, header) + _partial(2, body)


def unpack(buf):
    out = {}
    off = 0
    while off + 8 <= len(buf):
        ptype, fmt, compressed = buf[off], buf[off + 1], buf[off + 2]
        (length,) = struct.unpack_from(">I", buf, off + 4)
        data = bytes(buf[off + 8:off + 8 + length])
        off += 8 + length
        if compressed:
            data = zlib.decompress(data)
        if fmt == 1:
            val = json.loads(data) if data else None
        elif fmt == 2:
            val = data.decode(errors="replace")
        else:
            val = data
        out["header" if ptype == 1 else "body"] = val
    return out.get("header"), out.get("body")


# --- Home Assistant ----------------------------------------------------------

def _ha(method, path, payload=None):
    cfg = _load_json(HA_CONFIG_FILE, {})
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


def _states(players):
    out = {}
    for p in players:
        try:
            out[p] = _ha("GET", f"/api/states/{p}")
        except Exception as e:  # noqa: BLE001 - one bad speaker must not stop the rest
            log(f"  HA state {p} failed: {e}")
    return out


def play_track(track_no, volume=None, repeat=1, apply_volume=None):
    """Play a ringtone on every configured speaker, `repeat` times, at most RING_MAX_SECONDS."""
    cfg = load_config()
    players = config_players(cfg)
    if not players:
        log("  no media players configured in chime.json")
        return False
    ringtones = load_ringtones()
    try:
        track_no = int(track_no)
    except (TypeError, ValueError):
        track_no = RINGTONE_MIN_TRACK
    if track_no not in ringtones:
        fallback = RINGTONE_MIN_TRACK if RINGTONE_MIN_TRACK in ringtones else None
        log(f"  no ringtone {track_no} from Protect yet"
            + (f"; playing {fallback}" if fallback else ""))
        if fallback is None:
            return False
        track_no = fallback
    entry = ringtones[track_no]
    media = ringtone_url(track_no, entry)
    if apply_volume is None:
        apply_volume = bool(cfg.get("apply_volume"))
    repeat = max(1, min(int(repeat or 1), 10))

    restore = {}
    if apply_volume and volume is not None:
        for p, st in _states(players).items():
            level = (st.get("attributes") or {}).get("volume_level")
            if level is not None:
                restore[p] = level
        try:
            _ha("POST", "/api/services/media_player/volume_set",
                {"entity_id": players, "volume_level": max(0, min(int(volume), 100)) / 100})
        except Exception as e:  # noqa: BLE001
            log(f"  volume_set failed: {e}")

    deadline = time.time() + RING_MAX_SECONDS
    try:
        for n in range(repeat):
            log(f"  play ringtone {track_no} {entry.get('name')!r} ({n + 1}/{repeat}) on {', '.join(players)}")
            _ha("POST", "/api/services/media_player/play_media",
                {"entity_id": players, "media_content_id": media,
                 "media_content_type": "music"})
            if n + 1 == repeat and not restore:
                break
            _wait_until_done(players, deadline)
            if time.time() >= deadline:
                log("  ring time cap reached")
                break
    except Exception as e:  # noqa: BLE001
        log(f"  play failed: {e}")
        return False
    finally:
        for p, level in restore.items():
            try:
                _ha("POST", "/api/services/media_player/volume_set",
                    {"entity_id": p, "volume_level": level})
            except Exception as e:  # noqa: BLE001
                log(f"  volume restore {p} failed: {e}")
    return True


def _wait_until_done(players, deadline):
    """Wait for playback to start (up to 5 s), then for every player to stop."""
    started = time.time()
    seen_playing = False
    while time.time() < deadline:
        time.sleep(0.5)
        playing = any(st.get("state") in ("playing", "buffering")
                      for st in _states(players).values())
        if playing:
            seen_playing = True
        elif seen_playing or time.time() - started > 5:
            return


_last_ring = {}
_ring_lock = threading.Lock()


def ring(track_no, volume=None, repeat=1):
    """Debounced, off the WebSocket thread."""
    with _ring_lock:
        now = time.time()
        if now - _last_ring.get(track_no, 0) < DEBOUNCE_SECONDS:
            log(f"  ring track {track_no} debounced")
            return
        _last_ring[track_no] = now
    threading.Thread(target=play_track, args=(track_no, volume, repeat), daemon=True).start()


# --- Protect requests --------------------------------------------------------

def info_body():
    return {
        "version": current_version(),
        "sw_version": current_version(),
        "uptime": int(time.time() - _START),
        "hardwareRevision": HARDWARE_REVISION,
        # supportCustomRingtone: Protect then syncs its ringtones to us over
        # :8080/api/uploadRingtone, built-in ones included when we lack them.
        "featureFlags": {"hasHttpsClientOTA": True, "supportCustomRingtone": True},
        "anonymousDeviceId": DEVICE_ID,
        "mac": CHIME_MAC,
        "type": DEVICE_TYPE,
        "name": "SuperBridge Chime",
        "ip": GATEWAY_IP,
        "guid": GUID,
    }


def audio_info_body():
    """The ringtones we hold. Protect matches md5 + track_no against its own
    and uploads whatever is missing or different (and deletes stale custom ones)."""
    speaker = [{"name": e.get("name", f"Track {n}"), "track_no": n, "state": "exist", "md5": e.get("md5", "")}
               for n, e in sorted(load_ringtones().items())]
    return {"status": "ok", "speaker": speaker}


# --- Firmware update (simulated) --------------------------------------------

_reboot_until = 0.0
_update_lock = threading.Lock()


def _download_md5(uri, timeout):
    """md5 of the image at uri (Protect's /internal/update), not kept on disk."""
    if urllib.parse.urlparse(uri).scheme not in ("http", "https"):
        raise ValueError(f"refusing firmware URI scheme: {uri[:40]}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(uri, headers={"User-Agent": "SuperBridge-Chime"})
    h, size = hashlib.md5(), 0
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            size += len(chunk)
            if size > FW_MAX_BYTES:
                raise ValueError(f"image larger than {FW_MAX_BYTES} bytes")
            h.update(chunk)
    return h.hexdigest(), size


def _uri_version(uri):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(uri or "").query)
    ver = fw_catalog._parse_version((q.get("version") or [""])[0])
    return ".".join(map(str, ver)) if ver else None


def _resolve_version(md5, uri):
    """(version, source): catalogue (local, then live FUS) by md5, else the
    version Protect put in the update URI."""
    if md5:
        try:
            ver, source = fw_catalog.version_for_md5(md5, FUS_PRODUCT)
            if ver:
                return ".".join(map(str, ver)), source
        except Exception as e:  # noqa: BLE001
            log(f"  firmware catalogue lookup failed: {e!r}")
    ver = _uri_version(uri)
    return (ver, "update URI") if ver else (None, None)


def _run_update(body, image=None):
    global _reboot_until
    if not _update_lock.acquire(blocking=False):
        log("  firmware update already running; ignoring")
        return
    try:
        time.sleep(1)  # let the response reach Protect first
        uri = body.get("uri") if isinstance(body, dict) else None
        md5 = (body.get("md5") or "").lower() if isinstance(body, dict) else ""
        if image is not None:
            md5 = hashlib.md5(image).hexdigest()
            log(f"  firmware image pushed inline: {len(image)} bytes md5={md5}")
        elif uri:
            safe_uri = uri.split("?", 1)[0]
            timeout = min(max(float(body.get("timeoutMs") or 60000) / 1000, 10), 300)
            try:
                got, size = _download_md5(uri, timeout)
                log(f"  downloaded {size} bytes from {safe_uri}, md5={got}")
                if md5 and got != md5:
                    log(f"  md5 mismatch (expected {md5}); update failed, staying on {current_version()}")
                    return
                md5 = got
            except Exception as e:  # noqa: BLE001
                log(f"  download from {safe_uri} failed ({e!r}); trusting Protect's md5")
        ver, source = _resolve_version(md5, uri)
        if not ver:
            log(f"  could not name firmware md5={md5 or '?'}; staying on {current_version()}")
            return
        old = current_version()
        update_state(fw_version=ver, fw_md5=md5 or None,
                     fw_updated_at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"))
        log(f"  firmware {old} -> {ver} (from {source}); rebooting for {REBOOT_SECONDS}s")
        _reboot_until = time.time() + REBOOT_SECONDS
        _reconnect.set()
    finally:
        _update_lock.release()


def start_update(body):
    image = body if isinstance(body, (bytes, bytearray)) else None
    if image is None and not isinstance(body, dict):
        body = {}
    threading.Thread(target=_run_update, args=({} if image is not None else body, image),
                     daemon=True).start()


def handle_request(action, body):
    if action in ("updateFirmware", "updateSoftware"):
        start_update(body)
        return {"status": "ok"}
    body = body if isinstance(body, dict) else {}
    if action == "changeUserPassword":
        return {}  # nothing to protect; never log the body (it holds passwords)
    if action in RESET_ACTIONS:
        return {}  # the reset itself runs after the reply is sent (connect_once)
    if action == "networkStatus":
        return {"linkSpeedMbps": LINK_SPEED_MBPS}
    if action == "getInfo":
        return info_body()
    if action == "getAudioInfo":
        return audio_info_body()
    if action in ("playSpeaker", "playBuzzer"):
        track_no = body.get("track_no", 1)
        ring(track_no, body.get("volume"), body.get("repeat", 1))
        return {"status": "ok"}
    log(f"  unhandled action {action}: {json.dumps(body)[:500]}")
    return {}


# --- UCP4 client -------------------------------------------------------------

_reconnect = threading.Event()


def _recv_frames(conn, buf):
    """Yields (opcode, payload) for complete frames; reassembles continuations."""
    frag_op, frag = None, b""
    while True:
        while True:
            res = decode_frame(buf)
            if res is None:
                break
            fin, opcode, payload, used = res
            buf = buf[used:]
            if opcode == 0:
                frag += payload
                if fin:
                    yield frag_op, frag
                    frag_op, frag = None, b""
                continue
            if opcode in (1, 2) and not fin:
                frag_op, frag = opcode, payload
                continue
            yield opcode, payload
        if _reconnect.is_set():
            return
        try:
            chunk = conn.recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            return
        buf += chunk


def connect_once(state):
    adopted = bool(state.get("adopted"))
    token = state.get("token")
    if not adopted and not token:
        log("not adopted and no token; waiting for /api/adopt")
        _reconnect.wait(30)
        return
    log(f"dialing {CONSOLE_IP}:{CONSOLE_PORT} as {DEVICE_TYPE} {CHIME_MAC} "
        f"fw {current_version()} (adopted={adopted})")
    raw = socket.create_connection((CONSOLE_IP, CONSOLE_PORT), timeout=10)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain(CERT, KEY)
    conn = ctx.wrap_socket(raw, server_hostname=CONSOLE_IP)
    try:
        headers = {
            "x-ident": CHIME_MAC,
            "x-mode": "0",
            "x-type": DEVICE_TYPE,
            "x-fingerprint": cert_fingerprint(),
            "x-adopted": "true" if adopted else "false",
            "x-ip": GATEWAY_IP,
            "x-device-id": DEVICE_ID,
            "x-version": current_version(),
            "x-guid": GUID,
        }
        if token and not adopted:
            headers["x-token"] = token
        lines = [
            "GET / HTTP/1.1",
            f"Host: {CONSOLE_IP}:{CONSOLE_PORT}",
            "Connection: Upgrade",
            "Upgrade: websocket",
            "Sec-WebSocket-Version: 13",
            f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}",
            "Sec-WebSocket-Protocol: ucp4",
        ] + [f"{k}: {v}" for k, v in headers.items()]
        conn.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        buf = b""
        conn.settimeout(10)
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b" 101" not in status:
            log(f"  upgrade refused: {head[:400]!r} {rest[:200]!r}")
            parts = status.split()
            code = parts[1] if len(parts) > 1 else b""
            if adopted and code == b"403" and b"not adopted" in head + rest:
                # Removed from Protect while we were not connected (so the
                # factoryReset request never arrived): it no longer knows us.
                factory_reset("console says not adopted")
            elif not adopted and token and code.startswith(b"4"):
                # The adoption token was rejected (revoked, expired, or the
                # adoption was cancelled): stop retrying it, wait for a new one.
                update_state(token=None)
                log("  adoption token rejected; dropped, waiting for /api/adopt")
            return
        log("  connected")
        if not adopted:
            state = update_state(adopted=True, token=None)
            log("  adopted; token dropped")

        conn.settimeout(1)
        send_lock = threading.Lock()

        def send(opcode, payload):
            with send_lock:
                conn.sendall(encode_ws_frame(opcode, payload))

        for opcode, payload in _recv_frames(conn, rest):
            if opcode == 8:
                code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else None
                log(f"  close from console: {code} {payload[2:]!r}")
                try:
                    send(8, payload[:2])
                except OSError:
                    pass
                return
            if opcode == 9:
                send(10, payload)
                continue
            if opcode in (10,):
                continue
            try:
                header, body = unpack(payload)
            except Exception as e:  # noqa: BLE001
                log(f"  undecodable frame op={opcode} {payload[:120]!r}: {e}")
                continue
            if not isinstance(header, dict):
                log(f"  frame without header: {payload[:120]!r}")
                continue
            mtype = header.get("type")
            action = header.get("action") or header.get("name")
            if mtype == "request":
                log(f"  <- request {action}")
                try:
                    resp, err, code = handle_request(action, body), None, 0
                except Exception as e:  # noqa: BLE001
                    log(f"  {action} failed: {e}")
                    resp, err, code = {}, str(e), 1
                rh = {"id": header.get("id"), "type": "response", "action": action,
                      "errorCode": code, "timestamp": int(time.time() * 1000)}
                if err:
                    rh["error"] = err
                send(2, pack(rh, resp))
                if action in RESET_ACTIONS and not err:
                    factory_reset(f"{action} from console")
                    return
            else:
                log(f"  <- {mtype} {action}: {json.dumps(body, default=str)[:300]}")
    finally:
        try:
            conn.close()
        except OSError:
            pass


def client_loop():
    backoff = 1
    while True:
        rebooting = _reboot_until - time.time()
        if rebooting > 0:
            time.sleep(rebooting)
            log(f"  rebooted on firmware {current_version()}")
        _reconnect.clear()
        if not load_config().get("enabled"):
            _reconnect.wait(30)
            continue
        began = time.time()
        try:
            connect_once(load_state())
        except Exception as e:  # noqa: BLE001
            log(f"  connection error: {e}")
        if _reconnect.is_set():
            backoff = 1
            continue
        backoff = 1 if time.time() - began > 30 else min(backoff * 2, 30)
        _reconnect.wait(backoff)


# --- HTTPS API (:8080) -------------------------------------------------------

class ApiHandler(http.server.BaseHTTPRequestHandler):
    def _reply(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _status(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _raw(self, limit):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            return None
        if length < 0 or length > limit:
            return None
        return self.rfile.read(length) if length else b""

    def _ringtone_target(self, path):
        """(track_no, filename) from /api/uploadRingtone/<n>[/<filename>]."""
        parts = path.split("/")
        try:
            i = parts.index("uploadRingtone")
            track_no = int(parts[i + 1])
        except (ValueError, IndexError):
            return None, None
        if not RINGTONE_MIN_TRACK <= track_no <= RINGTONE_MAX_TRACK:
            return None, None
        filename = urllib.parse.unquote(parts[i + 2]) if len(parts) > i + 2 else ""
        return track_no, filename

    def _body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return {}

    def do_GET(self):
        log(f"api GET {self.path}")
        self._reply(info_body() if self.path.rstrip("/").endswith("/info") else {})

    def do_DELETE(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        log(f"api DELETE {path}")
        track_no, _ = self._ringtone_target(path)
        if track_no is None:
            self._status(404)
            return
        delete_ringtone(track_no)
        self._reply({})

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if "/uploadRingtone/" in path:
            track_no, filename = self._ringtone_target(path)
            log(f"api POST {path}")
            if track_no is None or not filename:
                self._status(400)
                return
            data = self._raw(RINGTONE_MAX_BYTES)
            if not data:
                log(f"  ringtone {track_no} empty or over {RINGTONE_MAX_BYTES} bytes; refused")
                self._status(413 if data is None else 400)
                return
            store_ringtone(track_no, filename, data)
            self._reply({})
            return
        body = self._body()
        keys = sorted(body) if isinstance(body, dict) else []
        log(f"api POST {path} keys={keys}")
        if path.endswith("/adopt") or path.endswith("/readopt"):
            mgmt = body.get("mgmt") if isinstance(body.get("mgmt"), dict) else body
            token = mgmt.get("token")
            if not token:
                log("  adopt without token; ignoring")
                self._reply({})
                return
            update_state(adopted=False, token=token)
            log(f"  stored adoption token; hosts={mgmt.get('hosts')}")
            self._reply({})
            _reconnect.set()
            return
        if path.endswith("/info"):
            self._reply(info_body())
            return
        self._reply({})

    def log_message(self, fmt, *args):
        pass


class RingtoneHandler(http.server.BaseHTTPRequestHandler):
    """Plain HTTP for HA media players: GET/HEAD /ringtones/<n>.mp3."""

    def _send_file(self, head):
        path = self.path.split("?", 1)[0]
        name = path.rsplit("/", 1)[-1]
        track = name[:-4] if path.startswith("/ringtones/") and name.endswith(".mp3") else ""
        if not track.isdigit() or int(track) not in load_ringtones():
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with open(ringtone_path(int(track)), "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def do_GET(self):
        self._send_file(False)

    def do_HEAD(self):
        self._send_file(True)

    def log_message(self, fmt, *args):
        pass


def serve_ringtones():
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", RINGTONE_PORT), RingtoneHandler)
    log(f"ringtones served on http://{GATEWAY_IP}:{RINGTONE_PORT}/ringtones/")
    httpd.serve_forever()


def serve_api():
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", API_PORT), ApiHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    log(f"api listening on :{API_PORT}")
    httpd.serve_forever()


def main():
    log(f"virtual chime {CHIME_MAC} fw {current_version()} device_id={DEVICE_ID} "
        f"enabled={bool(load_config().get('enabled'))} ringtones={sorted(load_ringtones())}")
    threading.Thread(target=serve_api, daemon=True).start()
    threading.Thread(target=serve_ringtones, daemon=True).start()
    client_loop()


if __name__ == "__main__":
    main()
