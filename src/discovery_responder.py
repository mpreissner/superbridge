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

import sb_config

PORT = 10001
MAC = sb_config.env("GATEWAY_MAC")
ADVERTISE_IP = sb_config.env("GATEWAY_IP")
HOSTNAME = sb_config.env("HOSTNAME_TAG", "USL Gateway")
FWVERSION = "LS.sav530q.v1.10.0.0.161ecd7.260305.0704"
SYSID = 0xae90
STATE_FILE = "/opt/superbridge/state.json"  # owned by ws_client.py

# Virtual chime (chime.py): a second device on the same IP with its own MAC.
# Protect resolves it from the PLATFORM TLV (an "UP Chime PoE" SKU), not sysid.
CHIME_MAC = sb_config.chime_mac()
CHIME_PLATFORM = "UP Chime PoE"
CHIME_HOSTNAME = "SuperBridge Chime"
CHIME_STATE_FILE = "/opt/superbridge/chime_state.json"  # owned by chime.py
CHIME_CONFIG_FILE = "/opt/superbridge/chime.json"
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


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", PORT))
    print(f"listening on 0.0.0.0:{PORT}", flush=True)
    while True:
        data, addr = sock.recvfrom(2048)
        replies = []
        cmd = parse_query(data, MAC)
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
            sock.sendto(reply, addr)
            print(f"replied {who} cmd={reply[1]} to {addr} ({len(reply)}B)", flush=True)


if __name__ == "__main__":
    main()
