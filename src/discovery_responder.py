#!/usr/bin/env python3
"""Ubiquiti v1 UDP discovery responder for port 10001.

Mirrors keystone-src/src/keystone/discovery.py's DiscoveryProtocol: Protect
actively probes the LAN (command 0 = broadcast query, command 4 = targeted
query naming a specific MAC) and expects a unicast TLV reply sent straight
back to the querying address - it does not just passively collect
unsolicited announces.
"""
import socket
import struct
import sys
import time
import ipaddress
import json

PORT = 10001
MAC = "02:00:00:53:42:f5"
ADVERTISE_IP = "192.168.1.20"
HOSTNAME = "USL Gateway"
FWVERSION = "LS.sav530q.v1.10.0.0.161ecd7.260305.0704"
SYSID = 0xae90
STATE_FILE = "/opt/superbridge/state.json"  # owned by ws_client.py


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
DEVICE_ID = "22222222-3333-4444-5555-666666666666"
GUID = bytes.fromhex("11111111222233334444555555555555"[:32])
# This NVR's own stable controller id - observed both in the real adopted
# capture's controller_id field and in our own ws_listener authSecret
# handshake's clientID, so it is this specific console's fixed identity.
CONTROLLER_ID = bytes.fromhex("00000000000000000000000000000000")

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


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", PORT))
    print(f"listening on 0.0.0.0:{PORT}", flush=True)
    while True:
        data, addr = sock.recvfrom(2048)
        cmd = parse_query(data, MAC)
        if cmd is None:
            print(f"ignored {len(data)}B from {addr}: {data.hex()}", flush=True)
            continue
        reply = build_response(cmd)
        sock.sendto(reply, addr)
        print(f"replied cmd={cmd} to {addr} ({len(reply)}B)", flush=True)


if __name__ == "__main__":
    main()
