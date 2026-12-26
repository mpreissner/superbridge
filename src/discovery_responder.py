#!/usr/bin/env python3
"""Ubiquiti v1 UDP discovery responder for port 10001.

Mirrors keystone-src/src/keystone/discovery.py's DiscoveryProtocol: Protect
actively probes the LAN (command 0 = broadcast query, command 4 = targeted
query naming a specific MAC) and expects a unicast TLV reply sent straight
back to the querying address - it does not just passively collect
unsolicited announces.

Protect probes broadcast and multicast with TTL 1, so a probe never leaves its
own VLAN. Across VLANs, Protect still takes a reply on its discovery socket (a
fixed UDP port it opens at startup and scans from every minute) from any
source, and then connects to the IP the reply claims. While the gateway or the
chime is unadopted, the announcer thread sends that reply unicast to the
console: the port comes from ANNOUNCE_PORT, or with ANNOUNCE_PORT=auto (the
default) from `ss` on the console over SSH, when an NVR SSH password is
available (the container keeps one; the LXC install does not).
"""
import re
import socket
import struct
import sys
import threading
import time
import ipaddress
import json

import sb_config

PORT = sb_config.port("DISCOVERY_PORT")  # the console sends to 10001; the add-on redirects it here
MAC = sb_config.env("GATEWAY_MAC")
ADVERTISE_IP = sb_config.env("GATEWAY_IP")
HOSTNAME = sb_config.env("HOSTNAME_TAG", "USL Gateway")
FWVERSION = "LS.sav530q.v1.10.0.0.161ecd7.260305.0704"
SYSID = 0xae90
STATE_FILE = sb_config.data_path("state.json")  # owned by ws_client.py

# Virtual chime (chime.py): a second device on the same IP with its own MAC.
# Protect resolves it from the PLATFORM TLV (an "UP Chime PoE" SKU), not sysid.
CHIME_MAC = sb_config.chime_mac()
CHIME_PLATFORM = "UP Chime PoE"
CHIME_HOSTNAME = "SuperBridge Chime"
CHIME_STATE_FILE = sb_config.data_path("chime_state.json")  # owned by chime.py
CHIME_CONFIG_FILE = sb_config.data_path("chime.json")
CHIME_DEVICE_ID, _chime_guid = sb_config.chime_identity()
CHIME_GUID = bytes.fromhex(_chime_guid.replace("-", "")[:32])


def _read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def chime_enabled():
    return bool(_read_json(CHIME_CONFIG_FILE).get("enabled"))


def chime_adopted():
    return bool(_read_json(CHIME_STATE_FILE).get("adopted"))


def is_adopted():
    # Read on every reply so the advertised flag always tracks the real
    # adoption state: Protect skips auto-readopt when an adopted device
    # advertises itself as adoptable, and won't offer adoption for one that
    # advertises adopted.
    try:
        with open(STATE_FILE) as f:
            return bool(json.load(f).get("adopted"))
    except (OSError, ValueError):
        return False
DEVICE_ID, _guid = sb_config.identity("DISCOVERY")
GUID = bytes.fromhex(_guid.replace("-", "")[:32])
# The console's own anonymous device id (unifi-core settings.yaml
# anonymous_device_id), as observed in the real adopted capture's
# controller_id field and in the ws_listener authorize clientID.
CONTROLLER_ID = bytes.fromhex(sb_config.env("CONTROLLER_ID").replace("-", ""))

_HEADER = struct.Struct(">BBH")
_TLV = struct.Struct(">BH")
_START = time.time()


def mac_bytes(mac):
    return bytes.fromhex(mac.replace(":", ""))


def parse_query(wire, mac):
    if len(wire) < 4 or len(wire) > 64:
        return None
    version, command, length = _HEADER.unpack_from(wire)
    if version != 1 or len(wire) != 4 + length:
        return None
    if command == 0 and length == 0:
        return 0
    if command == 4 and length == 6 and wire[4:] == mac_bytes(mac):
        return 4
    return None


def build_chime_response(command):
    adopted = chime_adopted()
    macb = mac_bytes(CHIME_MAC)
    addr = ipaddress.IPv4Address(ADVERTISE_IP).packed
    uptime = int(time.time() - _START)
    fields = [
        (0x02, macb + addr),  # IPINFO
        (0x2F, macb + addr),  # PRIMARY_ADDRESS
        (0x01, macb),
        (0x0A, struct.pack(">I", uptime)),
        (0x0B, CHIME_HOSTNAME.encode()),
        (0x0C, CHIME_PLATFORM.encode()),  # PLATFORM -> chime SKU
        (0x14, CHIME_PLATFORM.encode()),  # MODEL
        (0x17, struct.pack(">I", int(not adopted))),
        (0x03, sb_config.chime_fw_version(CHIME_STATE_FILE).encode()),
        (0x20, CHIME_DEVICE_ID.encode()),
    ]
    if adopted:
        fields.append((0x26, CONTROLLER_ID))
    fields.append((0x2B, CHIME_GUID))
    payload = b"".join(_TLV.pack(k, len(v)) + v for k, v in fields)
    return _HEADER.pack(1, command, len(payload)) + payload


def build_response(command):
    adopted = is_adopted()
    macb = mac_bytes(MAC)
    addr = ipaddress.IPv4Address(ADVERTISE_IP).packed
    uptime = int(time.time() - _START)
    fields = [
        (0x02, macb + addr),  # IPINFO
        (0x2F, macb + addr),  # PRIMARY_ADDRESS - required for host/ip on Protect 7.4+
        (0x01, macb),
        (0x0A, struct.pack(">I", uptime)),
        (0x0B, HOSTNAME.encode()[:63]),
        (0x0C, HOSTNAME.encode()[:63]),
        (0x17, struct.pack(">I", int(not adopted))),
        (0x03, FWVERSION.encode()[:127]),
        (0x10, struct.pack("<H", SYSID)),
        (0x20, DEVICE_ID.encode()),
    ]
    if adopted:
        fields.append((0x26, CONTROLLER_ID))
    fields.append((0x2B, GUID))
    fields.append((0x2C, b"\x03"))
    fields.append((0x82, bytes.fromhex("01000220bd020002217b")))
    payload = b"".join(_TLV.pack(k, len(v)) + v for k, v in fields)
    return _HEADER.pack(1, command, len(payload)) + payload


ANNOUNCE_PORT = sb_config.env("ANNOUNCE_PORT", "auto").strip().lower()
ANNOUNCE_EVERY_S = 5
RELEARN_S = 120  # Protect picks a new port each time it starts


def protect_discovery_port():
    """Protect's discovery socket on the console, from `ss` over SSH: the
    unifi-protect UDP socket bound to the console's own address (its other
    UDP socket, bound to 0.0.0.0, is the syslog sender)."""
    out = sb_config.nvr_ssh("ss -Hulpn")
    if out is None:
        return None
    console = sb_config.env("CONSOLE_IP")
    fallback = None
    for line in out.splitlines():
        if '"unifi-protect"' not in line:
            continue
        m = re.search(r"\s(\d+\.\d+\.\d+\.\d+):(\d+)\s", line)
        if not m or m.group(1).startswith(("0.", "127.")):
            continue
        if m.group(1) == console:
            return int(m.group(2))
        fallback = fallback or int(m.group(2))
    return fallback


def announcer(sock):
    if ANNOUNCE_PORT == "off":
        print("cross-VLAN announce off (ANNOUNCE_PORT=off)", flush=True)
        return
    console = sb_config.env("CONSOLE_IP")
    port, learned_at, told, sent = None, 0.0, False, 0
    while True:
        pending = []
        if sb_config.gateway_enabled() and not is_adopted():
            pending.append(("gateway", build_response))
        if chime_enabled() and not chime_adopted():
            pending.append(("chime", build_chime_response))
        if not pending:
            sent = 0
            time.sleep(ANNOUNCE_EVERY_S)
            continue
        if ANNOUNCE_PORT.isdigit():
            port = int(ANNOUNCE_PORT)
        elif port is None or time.monotonic() - learned_at > RELEARN_S:
            new = protect_discovery_port()
            learned_at = time.monotonic()
            if new is None and port is None:
                if not told:
                    print("cross-VLAN announce idle: no NVR SSH password to find Protect's "
                          "discovery port (set ANNOUNCE_PORT to send without SSH); "
                          "discovery works on the console's own VLAN regardless", flush=True)
                    told = True
                time.sleep(60)
                continue
            if new is not None and new != port:
                print(f"Protect discovery port on {console}: {new}", flush=True)
                port = new
        for who, build in pending:
            try:
                sock.sendto(build(0), (console, port))
            except OSError as e:
                print(f"announce {who} to {console}:{port} failed: {e}", flush=True)
                continue
            if sent % 12 == 0:  # about once a minute
                print(f"announcing {who} to {console}:{port} (unadopted)", flush=True)
        sent += 1
        time.sleep(ANNOUNCE_EVERY_S)


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", PORT))
    print(f"listening on 0.0.0.0:{PORT}", flush=True)
    # Under the add-on's nat REDIRECT, a reply from the listening socket to a
    # redirected broadcast gets the broadcast address as its source (conntrack
    # reverses the redirect) and the console drops it. Protect takes replies
    # from any source, so send from a second socket with an ephemeral port.
    out = sock
    if sb_config.port_redirect():
        out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        print("port redirect on: replying from a separate socket", flush=True)
    threading.Thread(target=announcer, args=(out,), daemon=True).start()
    while True:
        data, addr = sock.recvfrom(2048)
        replies = []
        cmd = parse_query(data, MAC) if sb_config.gateway_enabled() else None
        if cmd is not None:
            replies.append(("gateway", build_response(cmd)))
        if chime_enabled():
            ccmd = parse_query(data, CHIME_MAC)
            # A targeted query (cmd 4) names exactly one MAC; a broadcast
            # (cmd 0) gets both replies.
            if ccmd is not None:
                replies.append(("chime", build_chime_response(ccmd)))
        if not replies:
            print(f"ignored {len(data)}B from {addr}: {data.hex()}", flush=True)
            continue
        for who, reply in replies:
            out.sendto(reply, addr)
            print(f"replied {who} cmd={reply[1]} to {addr} ({len(reply)}B)", flush=True)


if __name__ == "__main__":
    main()
