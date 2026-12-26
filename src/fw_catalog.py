#!/usr/bin/env python3
"""Local copy of Ubiquiti's firmware catalogue for the devices SuperBridge emulates
(SuperLink sensors and the virtual chime).

An OTA push never states its version, so SuperBridge names it by the image
md5. The firmware update service (FUS) maps md5 to version, but Protect VLANs
often have no internet. This file keeps a local copy, refreshed whenever the
container can reach FUS (install, or a deploy-script upgrade, which can hop
to an install network for it).

    python3 fw_catalog.py refresh   # fetch every product and merge; exit 1 on failure
    python3 fw_catalog.py show      # print the catalogue

Stdlib only; never imports Protect-derived code, so it runs from the bundle.
"""
import datetime
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import sb_config

CATALOG_FILE = os.environ.get("SUPERBRIDGE_FW_CATALOG", sb_config.data_path("fw_catalog.json"))
FUS_URL = "https://fw-update.ui.com/api/firmware-latest"
# FUS product -> platform: each USL sensor type (lora_gateway SENSOR_PROFILES,
# all st50h per module 38067) and the UP Chime PoE (chime.py).
PLATFORMS = {
    "usl-entry": "st50h",
    "usl-motion": "st50h",
    "usl-environmental": "st50h",
    "usl-smoke": "st50h",
    "usl-siren": "st50h",
    "usl-glassbreak": "st50h",
    "up-chime": "esp32-d0wd",
}
PRODUCTS = tuple(PLATFORMS)


def _parse_version(s):
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", str(s or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def load():
    try:
        with open(CATALOG_FILE) as f:
            data = json.load(f)
        if isinstance(data.get("firmware"), dict):
            return data
    except Exception:
        pass
    return {"fetched_at": None, "firmware": {}}


def _save(data):
    tmp = CATALOG_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.chmod(tmp, 0o644)
    os.replace(tmp, CATALOG_FILE)


def fetch(product, timeout=8):
    """{md5: {"product", "version"}} of FUS's latest release records for product."""
    q = urllib.parse.urlencode([("filter", f"eq~~product~~{product}"),
                                ("filter", f"eq~~platform~~{PLATFORMS[product]}"),
                                ("filter", "eq~~channel~~release")])
    req = urllib.request.Request(f"{FUS_URL}?{q}", headers={"User-Agent": "SuperBridge"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        records = json.load(r).get("_embedded", {}).get("firmware", [])
    out = {}
    for rec in records:
        md5 = (rec.get("md5") or "").lower()
        ver = _parse_version(rec.get("version"))
        if md5 and ver:
            out[md5] = {"product": product, "version": ".".join(map(str, ver))}
    return out


def refresh(timeout=8):
    """Fetch every product and merge. Raises (file untouched) if any fetch fails."""
    found = {}
    for product in PRODUCTS:
        found.update(fetch(product, timeout))
    data = load()
    data["firmware"].update(found)
    data["fetched_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    _save(data)
    return found


def lookup(md5):
    """(major, minor, patch) for this md5 from the local catalogue, else None."""
    rec = load()["firmware"].get(md5.lower())
    return _parse_version(rec["version"]) if rec else None


def version_for(image, product, timeout=4):
    """Installed version of an OTA image: local catalogue, then live FUS.

    Returns (version or None, source). Raises only if the catalogue misses
    and the live query fails, so the caller can say why."""
    return version_for_md5(hashlib.md5(image).hexdigest(), product, timeout)


def version_for_md5(md5, product, timeout=4):
    """As version_for, for an image known only by its md5."""
    md5 = md5.lower()
    ver = lookup(md5)
    if ver:
        return ver, "catalogue"
    live = fetch(product, timeout)
    if live:
        data = load()
        data["firmware"].update(live)
        try:
            _save(data)
        except OSError:
            pass  # the answer stands; caching it is a bonus
    rec = live.get(md5)
    return (_parse_version(rec["version"]) if rec else None), "fw-update.ui.com"


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "refresh":
        try:
            found = refresh()
        except Exception as e:
            print(f"firmware catalogue not refreshed: {e!r}", file=sys.stderr)
            return 1
        latest = {}
        for rec in found.values():
            latest[rec["product"]] = max(latest.get(rec["product"], "0"), rec["version"],
                                         key=lambda v: _parse_version(v) or (0,))
        print("firmware catalogue refreshed: " +
              ", ".join(f"{p} {latest.get(p, '?')}" for p in PRODUCTS))
        return 0
    if cmd == "show":
        data = load()
        print(f"fetched_at: {data['fetched_at']}")
        for md5, rec in sorted(data["firmware"].items(), key=lambda kv: (kv[1]["product"], kv[1]["version"])):
            print(f"  {rec['product']:20} {rec['version']:10} {md5}")
        return 0
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
