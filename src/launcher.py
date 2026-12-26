#!/usr/bin/env python3
"""Container supervisor: runs the SuperBridge services in place of systemd.

On the LXC install each service is a systemd unit. In the Docker image this
is the main process (under tini), and it:

- checks that every port Protect, HA and the admin UI use can be bound, and
  exits naming the port if not (never half-starts);
- starts the services with the same arguments as the units, the env file
  loaded into their environment;
- prefixes each service's output with its name, so `docker logs` reads like
  the journal;
- restarts a service that exits: at once if it was killed by a signal (a
  restart asked for through sb_config.restart_services), otherwise with
  backoff from 1 s doubling to 30 s, reset once it has run for 60 s;
- runs the gateway services (sb_config.GATEWAY_SERVICES) only while the
  gateway is enabled, starting or stopping them when the admin UI flips it;
- forwards SIGTERM/SIGINT to all services, waits 10 s, then kills them.
"""
import errno
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import sb_config

SRC = os.path.dirname(os.path.abspath(__file__))
RUN_DIR = os.environ.setdefault("SUPERBRIDGE_RUN_DIR", "/run/superbridge")

# name -> argv after the script, matching deploy/superbridge-<name>.service
SERVICES = {
    "https": ("https_responder.py", ["443"]),
    "ws-listener": ("ws_listener.py", ["8381"]),
    "lora": ("lora_gateway.py", []),
    "ws": ("ws_client.py", ["{CONSOLE_IP}", "{CONSOLE_PORT}"]),
    "discovery": ("discovery_responder.py", []),
    "chime": ("chime.py", []),
    "admin": ("admin_server.py", []),
}

# (proto, host, port, what usually holds it on a shared host, gateway only)
PORTS = [
    ("tcp", "0.0.0.0", 443, "a reverse proxy or another web server", True),
    ("tcp", "0.0.0.0", 8381, "", True),
    ("tcp", "0.0.0.0", 8571, "", True),
    ("tcp", "0.0.0.0", 8080, "the UniFi Network application or a web UI", False),
    ("tcp", "0.0.0.0", 8097, "", True),
    ("tcp", "0.0.0.0", 8098, "", False),
    ("tcp", "0.0.0.0", 8099, "a Home Assistant add-on or another web UI", False),
    ("tcp", "127.0.0.1", 8572, "", True),
    ("udp", "0.0.0.0", 10001, "the UniFi Network application (device discovery)", False),
]

_print_lock = threading.Lock()
_stopping = threading.Event()


def log(msg):
    with _print_lock:
        sys.stdout.write(f"[launcher] {msg}\n")
        sys.stdout.flush()


def port_check():
    busy = []
    gateway = sb_config.gateway_enabled()
    if not gateway:
        log("gateway disabled: skipping its ports (443, 8097, 8381, 8571, 8572)")
    for proto, host, port, hint, gateway_only in PORTS:
        if gateway_only and not gateway:
            continue
        kind = socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM
        s = socket.socket(socket.AF_INET, kind)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
        except OSError as e:
            why = "in use" if e.errno == errno.EADDRINUSE else e.strerror
            busy.append(f"{proto.upper()} {port} ({why}{'; usually ' + hint if hint else ''})")
        finally:
            s.close()
    if busy:
        log("cannot start: these ports are not free on this address:")
        for b in busy:
            log(f"  {b}")
        log("give SuperBridge its own IP (macvlan or ipvlan network), or free the ports")
        sys.exit(2)
    log("port check passed")


def child_env():
    env = dict(os.environ)
    for k, v in sb_config._read_env_file().items():
        env.setdefault(k, v)
    env["PYTHONUNBUFFERED"] = "1"
    return env


class Service:
    def __init__(self, name, script, args):
        self.name, self.script, self.args = name, script, args
        self.proc = None
        self.backoff = 1.0
        self.gated = name in sb_config.GATEWAY_SERVICES
        self.held = False  # gateway service kept stopped while disabled

    def start(self, env):
        argv = [sys.executable, os.path.join(SRC, self.script)]
        argv += [a.format(CONSOLE_IP=env.get("CONSOLE_IP", ""),
                          CONSOLE_PORT=env.get("CONSOLE_PORT", "7442")) for a in self.args]
        self.proc = subprocess.Popen(argv, env=env, cwd=sb_config.DATA_DIR,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL)
        with open(os.path.join(RUN_DIR, f"{self.name}.pid"), "w") as f:
            f.write(str(self.proc.pid))
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
        self.started = time.monotonic()

    def _pump(self, proc):
        prefix = f"[{self.name}] "
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip("\n")
            with _print_lock:
                sys.stdout.write(prefix + line + "\n")
                sys.stdout.flush()


def supervise(services, env):
    gateway = sb_config.gateway_enabled()
    for s in services:
        if s.gated and not gateway:
            s.held = True  # started when the gateway is enabled
        else:
            s.start(env)
    running = [s.name for s in services if not s.held]
    log(f"started {len(running)} services: {', '.join(running)}")
    if not gateway:
        log("gateway disabled: not running " + ", ".join(sb_config.GATEWAY_SERVICES))
    due = {}  # name -> monotonic time to restart
    while not _stopping.is_set():
        now = time.monotonic()
        enabled = sb_config.gateway_enabled()
        if enabled != gateway:
            gateway = enabled
            log("gateway " + ("enabled: starting" if gateway else "disabled: stopping") + " "
                + ", ".join(sb_config.GATEWAY_SERVICES))
        for s in services:
            if s.gated and not gateway:
                s.held = True
                due.pop(s.name, None)
                if s.proc and s.proc.poll() is None:
                    s.proc.terminate()
                    try:  # no stale pid for restart_services to kill
                        os.remove(os.path.join(RUN_DIR, f"{s.name}.pid"))
                    except OSError:
                        pass
                continue
            if s.held:
                if s.proc is None or s.proc.poll() is not None:
                    s.held, s.backoff = False, 1.0
                    s.start(env)
                continue
            if s.name in due:
                if now >= due[s.name]:
                    del due[s.name]
                    s.start(env)
                continue
            rc = s.proc.poll()
            if rc is None:
                if now - s.started > 60:
                    s.backoff = 1.0
                continue
            if rc < 0:  # killed by a signal: a requested restart
                log(f"{s.name} stopped by signal {-rc}; restarting")
                due[s.name] = now + 0.5
            else:
                log(f"{s.name} exited with {rc}; restarting in {s.backoff:.0f}s")
                due[s.name] = now + s.backoff
                s.backoff = min(s.backoff * 2, 30.0)
        _stopping.wait(0.5)


def shutdown(services):
    live = [s for s in services if s.proc and s.proc.poll() is None]
    for s in live:
        s.proc.terminate()
    deadline = time.monotonic() + 10
    for s in live:
        try:
            s.proc.wait(max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            s.proc.kill()
    log("stopped")


def main():
    os.makedirs(RUN_DIR, exist_ok=True)
    port_check()
    env = child_env()
    if not env.get("CONSOLE_IP"):
        log(f"CONSOLE_IP missing from {sb_config.ENV_FILE}")
        sys.exit(1)
    services = [Service(n, *spec) for n, spec in SERVICES.items()]

    def on_signal(signum, _frame):
        log(f"signal {signum}: stopping services")
        _stopping.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    try:
        supervise(services, env)
    finally:
        shutdown(services)


if __name__ == "__main__":
    main()
