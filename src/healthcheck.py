#!/usr/bin/env python3
"""Docker HEALTHCHECK: exit 0 when the services are listening and the
console connection is up, 1 otherwise. Reads /proc/net, so it needs no
extra tools. A fresh install not yet adopted still counts as healthy once
everything is listening; the console link is checked only when adopted.
With the gateway disabled, its ports and the console link are not checked.
"""
import json
import os
import sys

import sb_config

TCP_LISTEN = ("CHIME_API_PORT", "ADMIN_PORT")
GATEWAY_TCP_LISTEN = ("HTTPS_PORT", "WS_LISTENER_PORT", "LORA_PORT", "CONTROL_PORT")  # gateway on only
UDP_LISTEN = ("DISCOVERY_PORT",)


def _ports(names):
    return {sb_config.port(n) for n in names}


def _sockets(path):
    out = []
    try:
        with open(path) as f:
            next(f)
            for line in f:
                parts = line.split()
                local, remote, state = parts[1], parts[2], parts[3]
                out.append((int(local.split(":")[1], 16), remote, state))
    except OSError:
        pass
    return out


def _hex_ip(ip):
    return "".join(f"{int(o):02X}" for o in reversed(ip.split(".")))


def main():
    tcp = _sockets("/proc/net/tcp")
    listening = {p for p, _, st in tcp if st == "0A"}
    udp = {p for p, _, _ in _sockets("/proc/net/udp")}
    gateway = sb_config.gateway_enabled()
    want_tcp = _ports(TCP_LISTEN) | (_ports(GATEWAY_TCP_LISTEN) if gateway else set())
    problems = [f"tcp {p}" for p in sorted(want_tcp - listening)]
    problems += [f"udp {p}" for p in sorted(_ports(UDP_LISTEN) - udp)]

    try:
        with open(sb_config.data_path("state.json")) as f:
            adopted = json.load(f).get("adopted")
    except (OSError, ValueError):
        adopted = False
    if gateway and adopted:
        console = sb_config.env("CONSOLE_IP", "")
        port = int(sb_config.env("CONSOLE_PORT", "7442"))
        want = f"{_hex_ip(console)}:{port:04X}" if console.count(".") == 3 else None
        if want is None:
            problems.append(f"CONSOLE_IP not found in {sb_config.ENV_FILE}")
        elif not any(r == want and st == "01" for _, r, st in tcp):
            problems.append(f"no connection to console {console}:{port}")

    if problems:
        print("unhealthy: " + ", ".join(problems))
        sys.exit(1)
    print("ok")


if __name__ == "__main__":
    os.environ.setdefault("SUPERBRIDGE_DATA", "/data")
    main()
