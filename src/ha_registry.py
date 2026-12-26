"""Disables the Home Assistant devices that the UniFi Protect integration
creates for SuperBridge's virtual sensors and virtual chime.

Each published sensor is built from HA entities. Once Protect adopts it, the
Protect integration adds it back to HA as a "USL Entry" device, which
duplicates entities HA already has. The virtual chime (chime.py) plays on HA
media players, and Protect's HA integration adds it back as a "Smart PoE
Chime" device; that copy is disabled the same way. This module finds those devices and
disables them (disabled_by "user"), which also disables their entities.

The device registry is only reachable over HA's WebSocket API
(config/device_registry/list and config/device_registry/update). The gateway
has no websocket library, so a minimal stdlib client is used.

A device is disabled only if all of these hold:
  - one of its connections is ("mac", <MAC of a published or test sensor,
    or of the virtual chime>)
  - its manufacturer is Ubiquiti
  - it has not been disabled by this module before (STATE_FILE).
The last check means a device you re-enable by hand stays enabled.
"""

import base64
import json
import os
import socket
import ssl
import struct
import threading
import time
from urllib.parse import urlparse

import ha_link
import sb_config

STATE_FILE = sb_config.data_path("ha_disabled_devices.json")
CHECK_SECONDS = 60


class _WS:
    """Just enough of RFC 6455 for request/response JSON over HA's API."""

    def __init__(self, base_url, timeout=10):
        u = urlparse(base_url)
        host = u.hostname
        port = u.port or (443 if u.scheme == "https" else 80)
        s = socket.create_connection((host, port), timeout=timeout)
        if u.scheme == "https":
            s = ssl.create_default_context().wrap_socket(s, server_hostname=host)
        self.s, self.buf = s, b""
        key = base64.b64encode(os.urandom(16)).decode()
        # The Supervisor's proxy (http://supervisor/core, in the HA add-on)
        # serves the websocket at /core/websocket, HA itself at /api/websocket.
        base = u.path.rstrip("/")
        path = base + "/websocket" if base.endswith("/core") else base + "/api/websocket"
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buf:
            chunk = s.recv(4096)
            if not chunk:
                raise EOFError("closed during upgrade")
            self.buf += chunk
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("websocket upgrade refused")

    def _exact(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise EOFError("connection closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        data = b""
        while True:
            b0, b1 = self._exact(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._exact(8))[0]
            payload = self._exact(n)
            opcode = b0 & 0x0F
            if opcode == 0x8:
                raise EOFError("server closed websocket")
            if opcode in (0x9, 0xA):  # ping/pong: not used by HA here
                continue
            data += payload
            if b0 & 0x80:
                return json.loads(data)

    def send(self, obj):
        p = json.dumps(obj).encode()
        m = os.urandom(4)
        h = bytes([0x81])
        if len(p) < 126:
            h += bytes([0x80 | len(p)])
        elif len(p) < 65536:
            h += bytes([0x80 | 126]) + struct.pack(">H", len(p))
        else:
            h += bytes([0x80 | 127]) + struct.pack(">Q", len(p))
        self.s.sendall(h + m + bytes(b ^ m[i % 4] for i, b in enumerate(p)))

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def _mac_colons(mac12):
    m = mac12.lower()
    return ":".join(m[i:i + 2] for i in range(0, 12, 2))


def _load_state():
    try:
        with open(STATE_FILE) as f:
            return set(json.load(f))
    except (OSError, ValueError):
        return set()


def _save_state(ids):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(sorted(ids), f)
    os.replace(tmp, STATE_FILE)


def _connect(cfg):
    """An authenticated websocket to HA."""
    ws = _WS(cfg["base_url"])
    try:
        if ws.recv().get("type") != "auth_required":
            raise ConnectionError("unexpected HA greeting")
        ws.send({"type": "auth", "access_token": cfg["token"]})
        if ws.recv().get("type") != "auth_ok":
            raise PermissionError("HA auth failed")
    except Exception:
        ws.close()
        raise
    return ws


def entity_display(cfg):
    """{entity_id: {"category": "config" | "diagnostic" | None, "platform":
    integration, "hidden": bool}} for every registered entity, from the
    compact registry listing HA's own frontend uses."""
    ws = _connect(cfg)
    try:
        ws.send({"id": 1, "type": "config/entity_registry/list_for_display"})
        r = ws.recv()
    finally:
        ws.close()
    if not r.get("success"):
        raise RuntimeError(f"entity_registry/list_for_display failed: {r.get('error')}")
    names = {str(k): v for k, v in (r["result"].get("entity_categories") or {}).items()}
    return {e["ei"]: {"category": None if e.get("ec") is None else names.get(str(e["ec"]), "config"),
                      "platform": e.get("pl", ""),
                      "hidden": bool(e.get("hb"))}
            for e in r["result"].get("entities", []) if e.get("ei")}


def disable_once(log):
    """One pass: disable matching devices not handled before. Returns the
    list of (device_id, mac) disabled in this pass."""
    cfg = ha_link._load_json(ha_link.HA_CONFIG_FILE, {})
    if not cfg.get("base_url") or not cfg.get("token"):
        return []
    macs = {_mac_colons(d["mac"]) for d in ha_link.linked_devices() + ha_link.test_sensors()}
    # The chime's MAC is fixed per install, so it is matched whether or not
    # the chime is enabled right now: a device left over from an earlier
    # adoption is still a copy of HA's own speakers.
    macs.add(_mac_colons(sb_config.chime_mac()))
    handled = _load_state()
    ws = _connect(cfg)
    try:
        ws.send({"id": 1, "type": "config/device_registry/list"})
        r = ws.recv()
        if not r.get("success"):
            raise RuntimeError(f"device_registry/list failed: {r.get('error')}")
        done, msg_id = [], 1
        for d in r["result"]:
            if d["id"] in handled or d.get("manufacturer") != "Ubiquiti":
                continue
            mac = next((c[1].lower() for c in d.get("connections") or []
                        if c[0] == "mac" and c[1].lower() in macs), None)
            if not mac:
                continue
            if d.get("disabled_by") is None:
                msg_id += 1
                ws.send({"id": msg_id, "type": "config/device_registry/update",
                         "device_id": d["id"], "disabled_by": "user"})
                u = ws.recv()
                if not u.get("success"):
                    log(f"  ha_registry: disable {mac} failed: {u.get('error')}")
                    continue
                done.append((d["id"], mac))
                log(f"  ha_registry: disabled Protect's HA device for {mac} "
                    f"({d.get('name_by_user') or d.get('name')}, {d['id']})")
            # Already disabled (by us or by hand) also counts as handled, so
            # a later manual re-enable is left alone.
            handled.add(d["id"])
        _save_state(handled)
        return done
    finally:
        ws.close()


def start(log):
    def run():
        while True:
            try:
                disable_once(log)
            except Exception as e:  # never let the thread die
                log(f"  ha_registry: pass failed: {e!r}")
            time.sleep(CHECK_SECONDS)
    threading.Thread(target=run, daemon=True).start()
