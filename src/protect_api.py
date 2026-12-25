#!/usr/bin/env python3
"""Read-only client for the UniFi Protect Integration API on the console.

The key lives in /opt/superbridge/protect_config.json (mode 600), set from the
admin UI. It is never logged or echoed. Stdlib only, so every service can
import it.

    python3 protect_api.py probe   # per sensor: MAC, name, version-like fields
"""
import json
import os
import ssl
import sys
import urllib.request

import sb_config

PROTECT_CONFIG_FILE = "/opt/superbridge/protect_config.json"
BASE_PATH = "/proxy/protect/integration/v1"


def load_key():
    try:
        with open(PROTECT_CONFIG_FILE) as f:
            return (json.load(f).get("api_key") or "").strip()
    except Exception:
        return ""


def save_key(key):
    """Write (or with key="" remove) the key; the file is always mode 600."""
    if not key:
        try:
            os.remove(PROTECT_CONFIG_FILE)
        except FileNotFoundError:
            pass
        return
    tmp = PROTECT_CONFIG_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"api_key": key}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PROTECT_CONFIG_FILE)


def get(path, key=None, timeout=5):
    """GET BASE_PATH+path on CONSOLE_IP; raises on any failure."""
    key = key if key is not None else load_key()
    if not key:
        raise RuntimeError("no Protect API key set")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # console certificate is self-signed
    req = urllib.request.Request(
        f"https://{sb_config.env('CONSOLE_IP')}{BASE_PATH}{path}",
        headers={"X-API-KEY": key, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.load(r)


def _norm_mac(mac):
    return "".join(c for c in (mac or "") if c.isalnum()).upper()


def sensor(mac, key=None):
    """The Integration API record for this sensor MAC, or None."""
    want = _norm_mac(mac)
    data = get("/sensors", key=key)
    for rec in data if isinstance(data, list) else data.get("data", []):
        if _norm_mac(rec.get("mac")) == want:
            return rec
    return None


def _version_fields(rec):
    return {k: v for k, v in rec.items() if "irmware" in k or "ersion" in k}


def main(argv):
    if argv[1:] != ["probe"]:
        print(__doc__.strip())
        return 2
    print("meta/info:", get("/meta/info"))
    data = get("/sensors")
    recs = data if isinstance(data, list) else data.get("data", [])
    for rec in recs:
        print(rec.get("mac"), repr(rec.get("name")), _version_fields(rec) or "(no version fields)")
    if recs:
        print("fields of a sensor record:", sorted(recs[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
