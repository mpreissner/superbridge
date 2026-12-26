#!/usr/bin/env python3
"""Source-based port redirect for the Home Assistant add-on.

The add-on runs on the HA host's network, where 443, 8080 or 10001 may
already belong to another add-on (a TLS proxy, the UniFi Network
application). SuperBridge listens on offset ports instead, and nat rules send
only the console's traffic for the fixed ports to them:

    -s <console> -p tcp --dport 443 -j REDIRECT --to-ports <HTTPS_PORT>

Everyone else still reaches whatever owns the fixed port. The rules live in
our own chain, SUPERBRIDGE, reached by one jump at the top of nat PREROUTING,
so they are easy to find, replace and remove.

Used only when PORT_REDIRECT=1 (the add-on sets it). The launcher calls
apply() at start, check() every 60 s and when the gateway is switched, and
remove() at shutdown. By hand: port_redirect.py show|apply|remove.
"""
import shutil
import subprocess
import sys

import sb_config

CHAIN = "SUPERBRIDGE"

# (proto, the fixed port the console uses, listen port env name, gateway only)
REDIRECTS = [
    ("tcp", 443, "HTTPS_PORT", True),
    ("tcp", 8381, "WS_LISTENER_PORT", True),
    ("tcp", 8571, "LORA_PORT", True),
    ("tcp", 8080, "CHIME_API_PORT", False),
    ("udp", 10001, "DISCOVERY_PORT", False),
]

_ipt = None


def iptables():
    """The iptables binary whose nat table Docker uses: the one in which its
    DOCKER chain is visible (nft on HA OS today), else plain iptables."""
    global _ipt
    if _ipt is None:
        found = [b for b in ("iptables-nft", "iptables-legacy") if shutil.which(b)]
        _ipt = "iptables"
        for b in found:
            if subprocess.run([b, "-w", "-t", "nat", "-S", "DOCKER"],
                              capture_output=True).returncode == 0:
                _ipt = b
                break
    return _ipt


def _run(*args, check=True):
    r = subprocess.run([iptables(), "-w", "-t", "nat", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"{iptables()} -t nat {' '.join(args)}: {r.stderr.strip()}")
    return r


def wanted(gateway=None):
    """The chain's rules, as `iptables -S` prints them."""
    if gateway is None:
        gateway = sb_config.gateway_enabled()
    console = sb_config.env("CONSOLE_IP")
    rules = []
    for proto, public, name, gateway_only in REDIRECTS:
        if gateway_only and not gateway:
            continue
        listen = sb_config.port(name)
        if listen == public:
            continue
        rules.append(f"-A {CHAIN} -s {console}/32 -p {proto} -m {proto} --dport {public} "
                     f"-j REDIRECT --to-ports {listen}")
    return rules


def current():
    r = _run("-S", CHAIN, check=False)
    if r.returncode != 0:
        return None
    return [ln for ln in r.stdout.splitlines() if ln.startswith(f"-A {CHAIN} ")]


def _jumped():
    return _run("-C", "PREROUTING", "-j", CHAIN, check=False).returncode == 0


def apply(gateway=None):
    """Replace the chain's rules and make sure the jump is first in
    PREROUTING. Returns the rules applied."""
    rules = wanted(gateway)
    if current() is None:
        _run("-N", CHAIN)
    else:
        _run("-F", CHAIN)
    for rule in rules:
        _run(*rule.split())
    if not _jumped():
        _run("-I", "PREROUTING", "1", "-j", CHAIN)
    return rules


def check(gateway=None):
    """Put back anything a network reset removed. True if it had to."""
    if current() == wanted(gateway) and _jumped():
        return False
    apply(gateway)
    return True


def remove():
    while _jumped():
        _run("-D", "PREROUTING", "-j", CHAIN)
    if current() is not None:
        _run("-F", CHAIN)
        _run("-X", CHAIN)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "show"
    if cmd == "apply":
        for rule in apply():
            print(rule)
    elif cmd == "remove":
        remove()
        print("removed")
    elif cmd == "show":
        print(f"backend: {iptables()}")
        print(f"jump: {'yes' if _jumped() else 'no'}")
        for rule in current() or ["(no chain)"]:
            print(rule)
    else:
        sys.exit(f"usage: {sys.argv[0]} show|apply|remove")


if __name__ == "__main__":
    main()
