#!/usr/bin/env bash
# SuperBridge container entrypoint: first-start setup and Protect JS upkeep
# (install.sh --container-init), then the service supervisor (launcher.py).
set -Eeuo pipefail

export SUPERBRIDGE_DATA=${SUPERBRIDGE_DATA:-/data}
export SUPERBRIDGE_ENV=${SUPERBRIDGE_ENV:-$SUPERBRIDGE_DATA/superbridge.env}
export SUPERBRIDGE_RUN_DIR=${SUPERBRIDGE_RUN_DIR:-/run/superbridge}
# install.sh deletes its answers file on exit; there is none in the image.
export SUPERBRIDGE_ANSWERS=$SUPERBRIDGE_RUN_DIR/answers.env

if [[ -n "${NVR_SSH_PASSWORD_FILE:-}" && -z "${NVR_SSH_PASSWORD:-}" ]]; then
    [[ -r "$NVR_SSH_PASSWORD_FILE" ]] || { echo "[entrypoint] cannot read NVR_SSH_PASSWORD_FILE" >&2; exit 1; }
    NVR_SSH_PASSWORD=$(<"$NVR_SSH_PASSWORD_FILE")
    export NVR_SSH_PASSWORD
fi

mkdir -p "$SUPERBRIDGE_DATA" "$SUPERBRIDGE_RUN_DIR"
if ! /app/deploy/install.sh --container-init; then
    # Don't let the restart policy retry SSH every few seconds: bursts of SSH
    # logins can get this IP blocked by an IPS or lock out the console.
    echo "[entrypoint] setup failed; waiting 60 s before exiting" >&2
    sleep 60
    exit 1
fi
exec python3 /app/src/launcher.py
