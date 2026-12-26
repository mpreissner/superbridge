#!/usr/bin/env bash
# SuperBridge container entrypoint: first-start setup and Protect JS upkeep
# (install.sh --container-init), then the service supervisor (launcher.py).
set -Eeuo pipefail

export SUPERBRIDGE_DATA=${SUPERBRIDGE_DATA:-/data}
export SUPERBRIDGE_ENV=${SUPERBRIDGE_ENV:-$SUPERBRIDGE_DATA/superbridge.env}
export SUPERBRIDGE_RUN_DIR=${SUPERBRIDGE_RUN_DIR:-/run/superbridge}
# install.sh deletes its answers file on exit; there is none in the image.
export SUPERBRIDGE_ANSWERS=$SUPERBRIDGE_RUN_DIR/answers.env

# Home Assistant add-on: the Supervisor writes the options to
# /data/options.json and provides the HA connection (SUPERVISOR_TOKEN). The
# add-on shares the host's network, so the console-facing services listen on
# offset ports and the console's traffic is redirected to them (PORT_REDIRECT).
OPTIONS=$SUPERBRIDGE_DATA/options.json
if [[ -f $OPTIONS ]]; then
    export SUPERBRIDGE_ADDON=1 PORT_REDIRECT=1
    opt() { jq -r --arg k "$1" '.[$k] // empty | tostring' "$OPTIONS"; }
    CONSOLE_IP=$(opt console_ip); NVR_SSH_USER=$(opt nvr_ssh_user)
    NVR_SSH_PASSWORD=$(opt nvr_ssh_password)
    export CONSOLE_IP NVR_SSH_USER NVR_SSH_PASSWORD
    [[ -n $CONSOLE_IP ]] || { echo "[entrypoint] set console_ip in the add-on options" >&2; sleep 60; exit 1; }
    [[ -n $NVR_SSH_USER ]] || unset NVR_SSH_USER
    [[ -n $NVR_SSH_PASSWORD ]] || unset NVR_SSH_PASSWORD
    if [[ ! -f $SUPERBRIDGE_ENV && -z ${NVR_SSH_PASSWORD:-} ]]; then
        echo "[entrypoint] set nvr_ssh_password in the add-on options: the first start copies Protect's handshake code from the console" >&2
        sleep 60; exit 1
    fi
    # Option name -> env name. ADMIN_PORT is fixed: it is the ingress port.
    ADDON_PORTS=(https_port=HTTPS_PORT ws_listener_port=WS_LISTENER_PORT lora_port=LORA_PORT
        chime_api_port=CHIME_API_PORT discovery_port=DISCOVERY_PORT
        siren_audio_port=SIREN_AUDIO_PORT chime_ringtone_port=CHIME_RINGTONE_PORT
        control_port=CONTROL_PORT)
    for kv in "${ADDON_PORTS[@]}"; do
        v=$(opt "${kv%%=*}")
        if [[ -n $v ]]; then export "${kv#*=}=$v"; fi
    done
    export ADMIN_PORT=${ADMIN_PORT:-18099} ADMIN_ALLOW=172.30.32.2
    # Only used when the identity is created: a locally administered MAC, so
    # UniFi doesn't see a Protect device with the HA host's MAC.
    if [[ ! -f $SUPERBRIDGE_ENV ]]; then
        GATEWAY_MAC=$(python3 -c 'import os; print("02:53:c1:" + ":".join("%02x" % b for b in os.urandom(3)))')
        export GATEWAY_MAC
    fi
    export HA_URL=http://supervisor/core HA_TOKEN=${SUPERVISOR_TOKEN:-}
fi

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
if [[ -n ${SUPERBRIDGE_ADDON:-} ]]; then
    # The healthcheck runs outside this process tree: keep the ports where it
    # (and anything else reading the env file) can see them.
    for kv in "${ADDON_PORTS[@]}" x=ADMIN_PORT x=ADMIN_ALLOW x=PORT_REDIRECT; do
        k=${kv#*=}; v=${!k:-}
        sed -i "/^$k=/d" "$SUPERBRIDGE_ENV"
        if [[ -n $v ]]; then echo "$k=$v" >> "$SUPERBRIDGE_ENV"; fi
    done
fi
exec python3 /app/src/launcher.py
