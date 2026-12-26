#!/usr/bin/env python3
"""Virtual UniFi Chime (UP Chime PoE) backed by Home Assistant media players.

Protect adopts it like a real chime: discovery (discovery_responder.py) shows
an adoptable "UP Chime PoE"; adoption POSTs the token to https://<ip>:8080/api/adopt;
the chime then dials the console's wss :7442 with subprotocol ucp4 and serves
Protect's requests. A doorbell ring arrives as a playSpeaker request, which is
played on the HA media players mapped to the requested track. Firmware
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

BASE = "/opt/superbridge"
CERT = f"{BASE}/cert.pem"
KEY = f"{BASE}/key.pem"
STATE_FILE = f"{BASE}/chime_state.json"
CONFIG_FILE = f"{BASE}/chime.json"
HA_CONFIG_FILE = f"{BASE}/ha_config.json"

API_PORT = 8080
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
    return _load_json(CONFIG_FILE, {"enabled": False, "tracks": []})


def track_players(track):
    """Media players of a track; a legacy single `media_player` string counts as one."""
    players = track.get("media_players")
    if players is None:
        players = [track["media_player"]] if track.get("media_player") else []
    return [p for p in players if p]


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
    """Play a track on all its media players, `repeat` times, at most RING_MAX_SECONDS."""
    cfg = load_config()
    track = next((t for t in cfg.get("tracks", []) if int(t.get("track_no", 0)) == int(track_no)), None)
    if track is None:
        log(f"  no track {track_no} in chime.json")
        return False
    players = track_players(track)
    if not players or not track.get("media"):
        log(f"  track {track_no} has no media players or no media")
        return False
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
            log(f"  play track {track_no} ({n + 1}/{repeat}) on {', '.join(players)}")
            _ha("POST", "/api/services/media_player/play_media",
                {"entity_id": players, "media_content_id": track["media"],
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
        "featureFlags": {"hasHttpsClientOTA": True},
        "anonymousDeviceId": DEVICE_ID,
        "mac": CHIME_MAC,
        "type": DEVICE_TYPE,
        "name": "SuperBridge Chime",
        "ip": GATEWAY_IP,
        "guid": GUID,
    }


def audio_info_body():
    speaker = []
    for t in load_config().get("tracks", []):
        try:
            track_no = int(t.get("track_no"))
        except (TypeError, ValueError):
            continue
        name = t.get("name") or f"Track {track_no}"
        speaker.append({"name": name, "track_no": track_no, "state": "exist",
                        "md5": hashlib.md5(f"{track_no}:{name}:{t.get('media', '')}".encode()).hexdigest()})
    return {"status": "ok", "speaker": speaker}


# --- Firmware update (simulated) --------------------------------------------

_reboot_until = 0.0
_update_lock = threading.Lock()


def _download_md5(uri, timeout):
    """md5 of the image at uri (Protect's /internal/update), not kept on disk."""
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

    def do_POST(self):
        body = self._body()
        path = self.path.split("?", 1)[0].rstrip("/")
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


def serve_api():
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", API_PORT), ApiHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    log(f"api listening on :{API_PORT}")
    httpd.serve_forever()


def main():
    log(f"virtual chime {CHIME_MAC} fw {current_version()} device_id={DEVICE_ID} enabled={bool(load_config().get('enabled'))}")
    threading.Thread(target=serve_api, daemon=True).start()
    client_loop()


if __name__ == "__main__":
    main()
