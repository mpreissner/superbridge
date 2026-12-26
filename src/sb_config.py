"""Site identity and Protect-derived constants, loaded at runtime.

Nothing site-specific or Protect-derived is hardcoded in the services:

- Site identity (console IP, gateway IP/MAC, device ids) comes from the
  environment, which systemd fills from /etc/superbridge/superbridge.env. When
  a service is run by hand without systemd, the same file is read directly.
- Handshake constants come from <data dir>/protect_js.json, written by
  deploy/extract_protect_js.js from the user's own Protect install.
"""
import json
import os
import subprocess
import uuid

# Where state, certs, config and the extracted Protect JS live. The LXC
# install keeps code and state together in /opt/superbridge; the container
# image sets SUPERBRIDGE_DATA=/data.
DATA_DIR = os.environ.get("SUPERBRIDGE_DATA", "/opt/superbridge")


def data_path(*parts):
    return os.path.join(DATA_DIR, *parts)


# Set by the container launcher (src/launcher.py): it keeps <name>.pid files
# here and restarts any service that exits. Unset under systemd.
RUN_DIR = os.environ.get("SUPERBRIDGE_RUN_DIR", "")


def restart_services(*names, delay=0):
    """Restart services by short name ("ws", "lora", "chime", ...), detached,
    after `delay` seconds, so the caller can restart itself and still finish
    its reply. systemd units on the LXC; the launcher's children in Docker."""
    if RUN_DIR:
        pids = " ".join(f'"$(cat {RUN_DIR}/{n}.pid 2>/dev/null)"' for n in names)
        cmd = f"sleep {delay}; kill {pids}"
    else:
        cmd = f"sleep {delay}; systemctl restart " + " ".join(f"superbridge-{n}.service" for n in names)
    subprocess.Popen(["sh", "-c", cmd], start_new_session=True)


ENV_FILE = os.environ.get("SUPERBRIDGE_ENV", "/etc/superbridge/superbridge.env")
PROTECT_JS_FILE = os.environ.get("SUPERBRIDGE_PROTECT_JS", data_path("protect_js.json"))

_file_env = None


def _read_env_file():
    global _file_env
    if _file_env is None:
        _file_env = {}
        try:
            with open(ENV_FILE) as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    value = value.strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                        value = value[1:-1]
                    _file_env[key.strip()] = value
        except OSError:
            pass
    return _file_env


def env(name, default=None):
    """Environment first, then the env file, then default. A required value
    (default None) that is missing raises with a pointer to the env file."""
    value = os.environ.get(name)
    if value is None:
        value = _read_env_file().get(name)
    if value is None or value == "":
        if default is None:
            raise RuntimeError(f"{name} is not set (expected in {ENV_FILE})")
        return default
    return value


def debug():
    """SUPERBRIDGE_DEBUG=1 logs raw protocol frames. They carry the handshake
    and pairing secrets, so it is off by default."""
    return env("SUPERBRIDGE_DEBUG", "0").lower() in ("1", "true", "yes", "on")


# Listen ports. The defaults are the fixed ports Protect and the HA speakers
# use. The HA add-on moves the console-facing ones to offset ports and
# redirects the console's traffic to them (port_redirect.py), and moves the
# speaker and admin ports clear of other add-ons. What we advertise to Protect
# never changes: only the bind does.
PORT_DEFAULTS = {
    "HTTPS_PORT": 443,
    "WS_LISTENER_PORT": 8381,
    "LORA_PORT": 8571,
    "CHIME_API_PORT": 8080,
    "DISCOVERY_PORT": 10001,
    "SIREN_AUDIO_PORT": 8097,
    "CHIME_RINGTONE_PORT": 8098,
    "ADMIN_PORT": 8099,
    "CONTROL_PORT": 8572,
}


def port(name):
    """A listen port by env name (see PORT_DEFAULTS)."""
    value = env(name, str(PORT_DEFAULTS[name]))
    try:
        n = int(value)
    except ValueError:
        raise RuntimeError(f"{name}={value!r} is not a port number") from None
    if not 0 < n < 65536:
        raise RuntimeError(f"{name}={n} is out of range")
    return n


def port_redirect():
    """True in the HA add-on: console traffic reaches us through nat REDIRECT."""
    return env("PORT_REDIRECT", "0") == "1"


# The virtual USL Gateway (https, ws-listener, lora, ws and its discovery
# replies) can be switched off on the admin SuperLink page, which writes
# gateway.json. Enabled when the file is missing.
GATEWAY_CONFIG_FILE = data_path("gateway.json")
GATEWAY_SERVICES = ("https", "ws-listener", "lora", "ws")


def gateway_enabled():
    try:
        with open(GATEWAY_CONFIG_FILE) as f:
            value = json.load(f).get("enabled")
        if isinstance(value, bool):
            return value
    except (OSError, ValueError, AttributeError):
        pass
    return True


def identity(prefix):
    """(device_id, guid) for one service. <PREFIX>_DEVICE_ID / <PREFIX>_GUID
    override the shared DEVICE_ID / GUID; legacy installs set the overrides to
    keep each service's original identity."""
    device_id = env(f"{prefix}_DEVICE_ID", "") or env("DEVICE_ID")
    guid = env(f"{prefix}_GUID", "") or env("GUID")
    return device_id, guid



def chime_mac():
    """The virtual chime's MAC: 12 upper-case hex digits, no separators."""
    return env("CHIME_MAC", "0253C1A1E000").replace(":", "").replace("-", "").upper()


def chime_identity():
    """(device_id, guid) for the virtual chime. CHIME_DEVICE_ID / CHIME_GUID
    override; otherwise both are derived from the shared DEVICE_ID, so they are
    stable but never equal the gateway's own (Protect keys records on them)."""
    base = env("DEVICE_ID")
    device_id = env("CHIME_DEVICE_ID", "") or str(uuid.uuid5(uuid.NAMESPACE_OID, base + ":chime"))
    guid = env("CHIME_GUID", "") or str(uuid.uuid5(uuid.NAMESPACE_OID, base + ":chime-guid"))
    return device_id, guid


# A real UP Chime PoE release (FUS up-chime / esp32-d0wd), one behind the
# latest, so Protect shows a plausible version and offers its update path.
CHIME_BASELINE_FW = "1.7.18"


def chime_fw_version(state_file=None):
    """The firmware version the virtual chime reports: the one its last
    simulated update installed (chime_state.json fw_version), else baseline."""
    try:
        with open(state_file or data_path("chime_state.json")) as f:
            ver = json.load(f).get("fw_version")
        if isinstance(ver, str) and ver.count(".") == 2:
            return ver
    except (OSError, ValueError, AttributeError):
        pass
    return CHIME_BASELINE_FW


_protect = None


def protect_constants():
    """Handshake constants extracted from the local Protect install."""
    global _protect
    if _protect is None:
        try:
            with open(PROTECT_JS_FILE) as f:
                meta = json.load(f)
        except (OSError, ValueError) as e:
            raise RuntimeError(
                f"{PROTECT_JS_FILE} missing or unreadable ({e}); "
                "re-run the installer to extract it from Protect"
            ) from e
        _protect = {
            "salt": bytes.fromhex(meta["bridge_handshake_salt_hex"]),
            "nonce": bytes.fromhex(meta["bridge_handshake_nonce_hex"]),
            "magic": int(meta["bridge_info_magic"]),
        }
    return _protect


# ---------------------------------------------------------------- console SSH
# The container keeps the NVR SSH password (it re-extracts the Protect JS after
# Protect upgrades); the LXC install does not, and these return None there.

def nvr_password():
    path = os.environ.get("NVR_SSH_PASSWORD_FILE")
    if path:
        try:
            with open(path) as f:
                return f.read().strip() or None
        except OSError:
            return None
    return env("NVR_SSH_PASSWORD", "") or None


def nvr_ssh(command, timeout=20):
    """Run `command` on the console over SSH; return stdout, or None when no
    password is available or the command fails. The password travels in
    SSHPASS (environment), never argv."""
    password = nvr_password()
    if not password:
        return None
    argv = ["sshpass", "-e", "ssh", "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={data_path('known_hosts')}",
            "-o", "ConnectTimeout=10", "-o", "PubkeyAuthentication=no", "-o", "LogLevel=ERROR",
            f"{env('NVR_SSH_USER', 'root')}@{env('CONSOLE_IP')}", command]
    try:
        r = subprocess.run(argv, env={**os.environ, "SSHPASS": password},
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


if __name__ == "__main__":
    # systemd ExecCondition for the gateway units: exit 1 skips the unit.
    import sys
    if sys.argv[1:] == ["gateway-enabled"]:
        sys.exit(0 if gateway_enabled() else 1)
    sys.exit(f"usage: {sys.argv[0]} gateway-enabled")
