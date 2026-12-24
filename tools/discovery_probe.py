#!/usr/bin/env python3
"""Send a UniFi discovery probe and print every TLV in the replies."""
import argparse
import json
import socket
import struct
import time

PORT = 10001
PROBE = bytes([1, 0, 0, 0])
NAMES = {
    1: "hwaddr", 2: "ipinfo", 3: "fwversion", 10: "uptime", 11: "hostname",
    12: "platform", 13: "essid", 14: "wmode", 15: "webui", 16: "system_id",
    20: "model", 21: "model_short", 23: "mgmt_is_default", 32: "device_id",
    38: "controller_id", 43: "guid", 44: "default_credentials",
    46: "adopted_by_uid", 47: "primary_address", 59: "capabilities",
}
TEXT = {3, 11, 12, 13, 20, 21}


def decode(kind, value):
    if kind in TEXT:
        return value.decode(errors="replace")
    if kind == 1 and len(value) == 6:
        return value.hex(":")
    if kind in (2, 47) and len(value) == 10:
        return f"{value[:6].hex(':')} {socket.inet_ntoa(value[6:])}"
    if kind == 16 and len(value) == 2:
        return f"0x{struct.unpack('<H', value)[0]:x}"
    if kind == 10 and len(value) == 4:
        return struct.unpack(">I", value)[0]
    return value.hex()


def parse(packet):
    """Return the TLVs of a discovery reply, or None if it is not one."""
    if len(packet) <= 4 or packet[0] not in (1, 2):
        return None
    end = min(len(packet), 4 + struct.unpack(">H", packet[2:4])[0])
    pos, fields = 4, []
    while pos + 3 <= end:
        kind, size = struct.unpack(">BH", packet[pos:pos + 3])
        value = packet[pos + 3:pos + 3 + size]
        fields.append({"type": kind, "name": NAMES.get(kind, "unknown"),
                       "value": decode(kind, value), "hex": value.hex()})
        pos += 3 + size
    return fields


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", action="append",
                        help="IP to probe (default: broadcast and multicast)")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--save", help="write replies to this JSON file")
    args = parser.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    for target in args.target or ["255.255.255.255", "233.89.188.1"]:
        try:
            sock.sendto(PROBE, (target, PORT))
        except OSError as error:
            print(f"send to {target} failed: {error}")

    replies, deadline = {}, time.monotonic() + args.timeout
    while (left := deadline - time.monotonic()) > 0:
        sock.settimeout(left)
        try:
            packet, (address, _) = sock.recvfrom(65535)
        except socket.timeout:
            break
        fields = parse(packet)
        if fields is None or address in replies:
            continue
        replies[address] = {"raw": packet.hex(), "fields": fields}
        print(f"\n{address} (version {packet[0]}, cmd {packet[1]})")
        for field in fields:
            print(f"  {field['type']:>3} {field['name']:<20} {field['value']}")

    print(f"\n{len(replies)} device(s) replied")
    if args.save:
        with open(args.save, "w") as handle:
            json.dump(replies, handle, indent=2)


if __name__ == "__main__":
    main()
