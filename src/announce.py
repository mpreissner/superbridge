#!/usr/bin/env python3
"""SuperBridge discovery announcer: sends a UniFi discovery packet (UDP 10001)
to the console so Protect lists the gateway as pending adoption.

Usage: announce.py TARGET_IP TARGET_PORT CLAIMED_IP [MAC] [HOSTNAME] [DEVICE_ID] [GUID]
Set ANNOUNCE_INTERVAL=<seconds> to repeat forever (used by
superbridge-announce.service); otherwise sends once.
"""
import os, socket, struct, sys, time, uuid

# TLV types confirmed from real factory-gateway capture (captures/discovery-factory.json)
HWADDR = 1
IPINFO = 2
FWVERSION = 3
UPTIME = 10
HOSTNAME = 11
PLATFORM = 12
SYSTEM_ID = 16
MGMT_IS_DEFAULT = 23
DEVICE_ID = 32
GUID = 43
DEFAULT_CREDENTIALS = 44
# Trailing opaque field seen verbatim in every real capture (factory + adopted).
# Unknown meaning; mirrored as-is since the real device sends identical bytes
# in both discovery states, so it does not appear to be a checksum over the
# rest of the packet's (varying) content.
UNKNOWN_130 = bytes.fromhex("01000220bd020002217b")


def tlv(t, v: bytes) -> bytes:
    return struct.pack(">BH", t, len(v)) + v


def mac_bytes(mac_str):
    return bytes(int(x, 16) for x in mac_str.split(":"))


def build_packet(ip, mac, hostname, device_id, guid, fw="1.10.0"):
    macb = mac_bytes(mac)
    ipb = bytes(int(x) for x in ip.split("."))
    # Real capture's GUID (type 43) is 16 raw bytes (binary UUID), not an
    # ASCII dashed string - previously we sent guid.encode() (36 ASCII
    # bytes), which is malformed and likely caused Protect's discovery
    # parser to silently reject the whole packet.
    guid_bytes = uuid.UUID(guid).bytes
    body = b""
    body += tlv(IPINFO, macb + ipb)
    body += tlv(HWADDR, macb)
    body += tlv(UPTIME, struct.pack(">I", 120))
    body += tlv(HOSTNAME, hostname.encode())
    body += tlv(PLATFORM, hostname.encode())
    body += tlv(MGMT_IS_DEFAULT, struct.pack(">I", 1))  # unmanaged/adoptable
    body += tlv(FWVERSION, fw.encode())
    body += tlv(SYSTEM_ID, struct.pack("<H", 0xae90))  # little-endian, matches real USL Gateway capture
    body += tlv(DEVICE_ID, device_id.encode())
    body += tlv(GUID, guid_bytes)
    body += tlv(DEFAULT_CREDENTIALS, b"\x03")
    body += UNKNOWN_130
    header = struct.pack(">BBH", 1, 0, len(body))
    return header + body


if __name__ == "__main__":
    target_ip = sys.argv[1]
    target_port = int(sys.argv[2])
    claimed_ip = sys.argv[3]
    mac = sys.argv[4] if len(sys.argv) > 4 else "02:00:00:53:42:aa"
    hostname = sys.argv[5] if len(sys.argv) > 5 else "USL Gateway"
    device_id = sys.argv[6] if len(sys.argv) > 6 else "superbridge-0002"
    guid = sys.argv[7] if len(sys.argv) > 7 else "11111111-2222-3333-4444-555555555555"

    pkt = build_packet(claimed_ip, mac, hostname, device_id, guid)
    interval = float(os.environ.get("ANNOUNCE_INTERVAL", "0"))
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    while True:
        try:
            s.sendto(pkt, (target_ip, target_port))
            print(f"sent {len(pkt)}B to {target_ip}:{target_port} claiming ip={claimed_ip} mac={mac} hostname={hostname}", flush=True)
        except OSError as e:
            print(f"send failed: {e}", flush=True)
        if interval <= 0:
            break
        time.sleep(interval)
