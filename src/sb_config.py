"""Site identity and Protect-derived constants, loaded at runtime.

Nothing site-specific or Protect-derived is hardcoded in the services:

- Site identity (console IP, gateway IP/MAC, device ids) comes from the
  environment, which systemd fills from /etc/superbridge/superbridge.env. When
  a service is run by hand without systemd, the same file is read directly.
- Handshake constants come from /opt/superbridge/protect_js.json, written by
  deploy/extract_protect_js.js from the user's own Protect install.
"""
import json
import os
import uuid

ENV_FILE = os.environ.get("SUPERBRIDGE_ENV", "/etc/superbridge/superbridge.env")
PROTECT_JS_FILE = os.environ.get("SUPERBRIDGE_PROTECT_JS", "/opt/superbridge/protect_js.json")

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


def chime_fw_version(state_file="/opt/superbridge/chime_state.json"):
    """The firmware version the virtual chime reports: the one its last
    simulated update installed (chime_state.json fw_version), else baseline."""
    try:
        with open(state_file) as f:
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
