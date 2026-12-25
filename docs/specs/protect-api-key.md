# Protect API key: installed firmware version from the NVR

## Problem

When Protect finishes an OTA push to a sensor, SuperBridge has to report the
new version, or Protect pushes the same image again and again. The OTA never
names its version, so `lora_gateway._apply_installed_version` asks the
firmware update service (`fw-update.ui.com`) which version has that image's md5.

Protect VLANs often have no internet. In that case the lookup fails, the sensor
stays at 1.0.0, and Protect keeps re-pushing (seen on CT 137, 2026-12-25).

## Approach

The NVR already knows the answer. Protect pushes an update only when a sensor
is behind that sensor's `latestFirmwareVersion`. So once a transfer COMPLETES,
the installed version is whatever Protect lists as that sensor's latest. We
ask Protect for it with an API key the user makes in UniFi OS (Integrations).
No UniFi OS login is involved.

Order after COMPLETED:

1. Protect API key set: GET `https://<CONSOLE_IP>/proxy/protect/integration/v1/sensors`
   with header `X-API-KEY`. Match the sensor by MAC, then read
   `latestFirmwareVersion` (falling back to `firmwareVersion`).
2. Otherwise, or if step 1 returns nothing: the existing FUS md5 lookup.
3. Both fail: keep the current version and log it, as today.

Unverified: whether the Integration API exposes firmware fields for sensors.
`protect_api.py probe` prints, for each sensor, which version-like fields
Protect returns, so this can be checked on a live NVR. If the fields are
missing, step 1 logs that and falls through to step 2.

## Storage and handling

- `/opt/superbridge/protect_config.json` holds `{"api_key": "..."}` and is
  created mode 600. `install.sh --upgrade` replaces only code, so the file survives.
- The key is entered only in the admin UI. It never goes on a command line or
  into a log, and the UI never sends it back to the browser. The field shows
  whether a key is saved; leaving it blank keeps the saved key, and a
  "Remove key" checkbox clears it.
- NVR TLS is self-signed, so certificates are not verified. The request goes
  only to CONSOLE_IP from the env file.

## Admin UI

The Settings page gets a "UniFi Protect" section: an API key field, Save & Test,
and a status line. The status comes from GET `/proxy/protect/integration/v1/meta/info`,
showing the Protect version on success or the HTTP error otherwise.

## Network

Firmware version lookups need one of: the Protect API key (traffic from the
CT to the NVR on TCP 443, which is on the same VLAN), or HTTPS to
`fw-update.ui.com`. The docs that say "no internet at runtime" need correcting.
