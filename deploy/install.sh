#!/usr/bin/env bash
# SuperBridge in-container installer (any Debian 13 host; Proxmox not required).
#
#   install.sh --new              fresh install; refuses if already installed
#   install.sh --upgrade          replace code + units, keep identity and state
#   install.sh --migrate-preview  print the env file a legacy upgrade would write
#   install.sh --health           run the health check only
#   install.sh --packages         install missing packages only (needs internet)
#   install.sh --missing-packages print the packages not yet installed
#   install.sh --refresh-catalog  refresh the sensor firmware catalogue (needs fw-update.ui.com)
#   install.sh --container-init   Docker entrypoint: first-start identity, Protect JS upkeep
#
# --new and --upgrade also refresh the catalogue when fw-update.ui.com answers.
#
# Run from an unpacked bundle (src/, deploy/, VERSION side by side).
#
# Answers come from /root/.superbridge-install.env (mode 600), never argv:
#   CONSOLE_IP           Protect console IP (required for --new)
#   NVR_SSH_USER         default root
#   NVR_SSH_PASSWORD     needed whenever the Protect JS is extracted
#   GATEWAY_IP           default: this host's source IP towards CONSOLE_IP
#   GATEWAY_MAC          default: MAC of the default-route interface
#   HA_URL, HA_TOKEN     optional; written to ha_config.json
#   REEXTRACT            auto (default) | yes | no   (--upgrade only)
#   MIGRATION_CONFIRMED  must be 1 for a legacy upgrade to write the env file
#
# Exit codes: 0 ok, 1 error, 10 health check failed, 11 health check warned (new deploy, WS only).
#
# Never prints secrets. The caller sanitizes the stream anyway.
set -Eeuo pipefail
umask 022
# pct exec passes the node's LANG through; the CT rarely has that locale.
export LANG=C.UTF-8 LC_ALL=C.UTF-8

# The Docker image points these at /data; the LXC install uses the defaults.
APP=${SUPERBRIDGE_DATA:-/opt/superbridge}
ENV_FILE=${SUPERBRIDGE_ENV:-/etc/superbridge/superbridge.env}
ETC=$(dirname "$ENV_FILE")
ANSWERS=${SUPERBRIDGE_ANSWERS:-/root/.superbridge-install.env}
UNITS=(admin chime discovery https lora ws-listener ws)
# Retired units, stopped and removed on upgrade.
OLD_UNITS=(announce)
BUNDLE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_JS=""
HEALTH_RC=0

log()  { printf '[install] %s\n' "$*"; }
die()  { printf '[install] ERROR: %s\n' "$*" >&2; exit 1; }

# shellcheck disable=SC2329  # invoked by the EXIT trap
cleanup() {
    [[ -n "$SERVICE_JS" ]] && rm -f "$SERVICE_JS"
    rm -f "$ANSWERS"
}
trap cleanup EXIT
trap 'printf "[install] ERROR: line %s: %s (exit %s)\n" "$LINENO" "$BASH_COMMAND" "$?" >&2' ERR

load_answers() {
    if [[ -f "$ANSWERS" ]]; then
        set -a
        # shellcheck disable=SC1090
        . "$ANSWERS"
        set +a
    fi
    NVR_SSH_USER=${NVR_SSH_USER:-root}
    REEXTRACT=${REEXTRACT:-auto}
}

# True if the command prints anything. (Not `cmd | grep -q .`: under pipefail
# grep's early exit can SIGPIPE the producer and fail the pipeline.)
has_output() { [[ -n $("$@" 2>/dev/null) ]]; }

valid_ip()  { [[ $1 =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; }
valid_mac() { [[ ${1,,} =~ ^([0-9a-f]{2}:){5}[0-9a-f]{2}$ ]]; }

# ---------------------------------------------------------------- packages

PKGS=(python3 nodejs openssl python3-cryptography python3-openssl python3-nacl
      python3-requests sshpass openssh-client iproute2 ca-certificates)

missing_packages() {  # prints the packages that are not installed, one per line
    local p
    for p in "${PKGS[@]}"; do
        [[ $(dpkg-query -W -f='${Status}' "$p" 2>/dev/null) == "install ok installed" ]] || echo "$p"
    done
}

# Needs the internet (Debian mirrors). At runtime only the firmware catalogue
# does, and refresh_catalog can top it up whenever the internet is reachable.
install_packages() {
    local missing=()
    mapfile -t missing < <(missing_packages)
    if ((${#missing[@]})); then
        log "installing packages: ${missing[*]}"
        export DEBIAN_FRONTEND=noninteractive
        local why="the container needs outbound internet (Debian mirrors) while packages install"
        apt-get update -q -o APT::Update::Error-Mode=any || die "apt-get update failed: $why"
        apt-get install -y -q --no-install-recommends "${missing[@]}" || die "package install failed: $why"
    else
        log "packages already installed"
    fi
}

# Firmware catalogue (src/fw_catalog.py): md5 -> version of each USL sensor and
# UP Chime image, so a completed OTA can be named without the internet.
fus_reachable() { timeout 4 bash -c 'exec 3<>/dev/tcp/fw-update.ui.com/443' 2>/dev/null; }

refresh_catalog() {  # [optional]: skip quietly when unreachable, never fail
    mkdir -p "$APP"
    if [[ ${1:-} == optional ]] && ! fus_reachable; then
        log "fw-update.ui.com unreachable: firmware catalogue not refreshed"
        return 0
    fi
    if python3 "$BUNDLE/src/fw_catalog.py" refresh; then
        return 0
    fi
    [[ ${1:-} == optional ]] && { log "firmware catalogue not refreshed (continuing)"; return 0; }
    die "firmware catalogue refresh failed: the container needs HTTPS to fw-update.ui.com"
}

# ---------------------------------------------------------------- code + units

install_code() {
    log "installing code from bundle $(cat "$BUNDLE/VERSION")"
    mkdir -p "$APP/kdf" "$APP/crypto_helper" "$APP/tools"
    install -m 644 "$BUNDLE"/src/*.py "$APP/"
    install -m 755 "$BUNDLE/src/kdf/kdf_cli.js" "$APP/kdf/"
    install -m 644 "$BUNDLE/src/crypto_helper/e_func.js" "$APP/crypto_helper/"
    install -m 755 "$BUNDLE/deploy/extract_protect_js.js" "$APP/tools/"
    install -m 755 "$BUNDLE/deploy/install.sh" "$APP/tools/"
    install -m 644 "$BUNDLE/VERSION" "$APP/VERSION"
    for u in "${UNITS[@]}"; do
        install -m 644 "$BUNDLE/deploy/superbridge-$u.service" /etc/systemd/system/
    done
    for u in "${OLD_UNITS[@]}"; do
        if [[ -f "/etc/systemd/system/superbridge-$u.service" ]]; then
            log "removing retired unit superbridge-$u"
            systemctl disable -q --now "superbridge-$u" 2>/dev/null || true
            rm -f "/etc/systemd/system/superbridge-$u.service" "$APP/$u.py" "$APP/$u.log"
        fi
    done
    systemctl daemon-reload
}

# ---------------------------------------------------------------- identity

default_iface() { ip route show default | awk '{print $5; exit}'; }

write_env() {
    # args: KEY=VALUE ... ; written atomically, mode 644 (no secrets in here)
    mkdir -p "$ETC"
    local tmp="$ENV_FILE.tmp"
    {
        echo "# SuperBridge site identity. Written by install.sh $(cat "$BUNDLE/VERSION") on $(date -u +%FT%TZ)."
        echo "# Every superbridge-* unit reads this file. Identity values must never change"
        echo "# after adoption, or Protect will see a different device."
        local kv
        for kv in "$@"; do
            local k=${kv%%=*} v=${kv#*=}
            [[ -z "$v" ]] && continue
            if [[ $v == *" "* ]]; then echo "$k=\"$v\""; else echo "$k=$v"; fi
        done
    } > "$tmp"
    chmod 644 "$tmp"
    mv "$tmp" "$ENV_FILE"
    log "wrote $ENV_FILE"
}

new_identity() {
    [[ -n "${CONSOLE_IP:-}" ]] || die "CONSOLE_IP not given"
    valid_ip "$CONSOLE_IP" || die "CONSOLE_IP '$CONSOLE_IP' is not an IPv4 address"
    local gw_ip=${GATEWAY_IP:-$(ip -4 route get "$CONSOLE_IP" | sed -n 's/.* src \([0-9.]*\).*/\1/p')}
    local dev
    dev=$(ip -4 route get "$CONSOLE_IP" | sed -n 's/.* dev \([^ ]*\).*/\1/p')
    local gw_mac=${GATEWAY_MAC:-$(cat "/sys/class/net/${dev:-$(default_iface)}/address")}
    valid_ip "$gw_ip" || die "could not determine GATEWAY_IP"
    valid_mac "$gw_mac" || die "GATEWAY_MAC '$gw_mac' is not a MAC address"
    [[ -n "${CONTROLLER_ID:-}" ]] || die "console anonymous_device_id not read from the NVR"
    write_env \
        "CONSOLE_IP=$CONSOLE_IP" \
        "CONSOLE_PORT=7442" \
        "CONTROLLER_ID=$CONTROLLER_ID" \
        "GATEWAY_IP=$gw_ip" \
        "GATEWAY_MAC=${gw_mac,,}" \
        "HOSTNAME_TAG=USL Gateway" \
        "DEVICE_ID=$(python3 -c 'import uuid; print(uuid.uuid4())')" \
        "GUID=$(python3 -c 'import uuid; print(uuid.uuid4())')" \
        "CHIME_MAC=$(python3 -c 'import os; print("02:53:c1:" + ":".join("%02x" % b for b in os.urandom(3)))')"
}

# Legacy (hand-built) installs kept identity in the Python files, the ws unit
# and /etc/default/superbridge-announce. Each service had its own device id
# and GUID; all of them are preserved as per-service overrides so Protect sees
# exactly the same device after the upgrade.
legacy_env() {
    python3 - "$APP" <<'PY'
import re, sys, os
app = sys.argv[1]

def read(p):
    try:
        with open(p) as f:
            return f.read()
    except OSError:
        return ""

def const(text, name):
    m = re.search(rf'^{name}\s*=\s*"([^"]*)"', text, re.M)
    return m.group(1) if m else ""

def hexconst(text, name):
    m = re.search(rf'^{name}\s*=\s*bytes\.fromhex\("([0-9a-fA-F]+)"', text, re.M)
    return m.group(1)[:32].lower() if m else ""

ann = {}
for line in read("/etc/default/superbridge-announce").splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, _, v = line.partition("=")
        ann[k.strip()] = v.strip().strip('"\'')

disc = read(os.path.join(app, "discovery_responder.py"))
ws = read(os.path.join(app, "ws_client.py"))
https = read(os.path.join(app, "https_responder.py"))
unit = read("/etc/systemd/system/superbridge-ws.service")

m = re.search(r"ws_client\.py\s+([0-9.]+)\s+([0-9]+)", unit)
console_ip = ann.get("CONSOLE_IP") or (m.group(1) if m else "")
console_port = m.group(2) if m else "7442"
m = re.search(r'"deviceId":\s*"([^"]+)"', https)
https_id = m.group(1) if m else ""

out = [
    ("CONSOLE_IP", console_ip),
    ("CONSOLE_PORT", console_port),
    ("CONTROLLER_ID", hexconst(disc, "CONTROLLER_ID")),
    ("GATEWAY_IP", ann.get("GATEWAY_IP") or const(disc, "ADVERTISE_IP") or const(ws, "ADVERTISE_IP")),
    ("GATEWAY_MAC", ann.get("GATEWAY_MAC") or const(disc, "MAC") or const(ws, "MAC")),
    ("HOSTNAME_TAG", ann.get("HOSTNAME_TAG") or const(disc, "HOSTNAME") or "USL Gateway"),
    ("DEVICE_ID", const(ws, "DEVICE_ID")),
    ("GUID", const(ws, "GUID")),
    ("ANNOUNCE_DEVICE_ID", ann.get("DEVICE_ID", "")),
    ("ANNOUNCE_GUID", ann.get("GUID", "")),
    ("DISCOVERY_DEVICE_ID", const(disc, "DEVICE_ID")),
    ("DISCOVERY_GUID", hexconst(disc, "GUID")),
    ("HTTPS_DEVICE_ID", https_id),
    ("ANNOUNCE_INTERVAL", ann.get("ANNOUNCE_INTERVAL") or "10"),
]
for k, v in out:
    print(f"{k}={v}")
PY
}

check_legacy_env() {
    # stdin: KEY=VALUE lines; fail if a required key is empty
    local missing=() line
    while IFS= read -r line; do
        case "${line%%=*}" in
            CONSOLE_IP|CONTROLLER_ID|GATEWAY_IP|GATEWAY_MAC|DEVICE_ID|GUID)
                [[ -z "${line#*=}" ]] && missing+=("${line%%=*}") ;;
        esac
    done
    ((${#missing[@]} == 0)) || die "legacy install is missing: ${missing[*]}; cannot migrate safely"
}

migrate_legacy() {
    local lines
    lines=$(legacy_env)
    check_legacy_env <<<"$lines"
    [[ "${MIGRATION_CONFIRMED:-0}" == 1 ]] || die "legacy migration not confirmed (MIGRATION_CONFIRMED=1)"
    local args=()
    mapfile -t args <<<"$lines"
    write_env "${args[@]}"
    log "migrated legacy identity into $ENV_FILE"
}

# ---------------------------------------------------------------- TLS

ensure_cert() {
    if [[ -f "$APP/cert.pem" && -f "$APP/key.pem" ]]; then
        log "keeping existing TLS cert ($(openssl x509 -in "$APP/cert.pem" -noout -enddate))"
        return
    fi
    log "generating 10-year self-signed TLS cert (CN=USL Gateway)"
    openssl req -x509 -newkey rsa:2048 -nodes -subj "/CN=USL Gateway" -days 3650 \
        -keyout "$APP/key.pem" -out "$APP/cert.pem" 2>/dev/null
    chmod 600 "$APP/key.pem"
}

# ---------------------------------------------------------------- Protect JS

# All NVR SSH/scp calls share one connection (ControlMaster), so an install
# opens one TCP session instead of one per command: a burst of new SSH
# connections looks like a scan to an IPS, which may then block us.
NVR_SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10
    -o PubkeyAuthentication=no -o LogLevel=ERROR
    -o ControlMaster=auto -o "ControlPath=${SUPERBRIDGE_RUN_DIR:-/run}/sb-nvr-%C"
    -o ControlPersist=60)

nvr_ssh() {
    # The password travels in SSHPASS (environment), never argv.
    SSHPASS="$NVR_SSH_PASSWORD" sshpass -e ssh "${NVR_SSH_OPTS[@]}" \
        "$NVR_SSH_USER@$CONSOLE_IP" "$@"
}

nvr_ssh_close() {
    ssh "${NVR_SSH_OPTS[@]}" -O exit "$NVR_SSH_USER@$CONSOLE_IP" 2>/dev/null || true
}

extract_protect_js() {
    [[ -n "${NVR_SSH_PASSWORD:-}" ]] || die "NVR SSH password needed to extract the Protect JS"
    local fp
    fp=$(ssh-keyscan -T 5 "$CONSOLE_IP" 2>/dev/null | ssh-keygen -lf - 2>/dev/null | head -1 || true)
    log "NVR host key: ${fp:-unavailable}"

    log "testing SSH login to $NVR_SSH_USER@$CONSOLE_IP"
    nvr_ssh true || die "SSH login to the NVR failed (check user/password, and that SSH is enabled in UniFi OS)"

    local version
    version=$(nvr_ssh "dpkg-query -W -f='\${Version}' unifi-protect" 2>/dev/null || true)
    log "Protect version: ${version:-unknown}"

    CONTROLLER_ID=$(nvr_ssh "sed -n 's/^[[:space:]]*anonymous_device_id:[[:space:]]*//p' /data/unifi-core/config/settings.yaml" \
        | head -1 | tr -d "\"' \r")
    [[ $CONTROLLER_ID =~ ^[0-9a-fA-F-]{32,36}$ ]] || die "could not read anonymous_device_id from the NVR"
    log "console anonymous_device_id read"

    SERVICE_JS=$(mktemp /tmp/service.XXXXXX.js)
    log "copying service.js from the NVR"
    SSHPASS="$NVR_SSH_PASSWORD" sshpass -e scp -q "${NVR_SSH_OPTS[@]}" \
        "$NVR_SSH_USER@$CONSOLE_IP:/usr/share/unifi-protect/app/service.js" "$SERVICE_JS" \
        || die "could not copy /usr/share/unifi-protect/app/service.js from the NVR"
    log "service.js: $(stat -c %s "$SERVICE_JS") bytes"

    local extractor="$BUNDLE/deploy/extract_protect_js.js"
    [[ -f "$extractor" ]] || extractor="$APP/tools/extract_protect_js.js"
    node "$extractor" "$SERVICE_JS" "$APP" "$version" \
        || die "Protect JS extraction failed for Protect ${version:-unknown}; send the deploy log"
    rm -f "$SERVICE_JS"; SERVICE_JS=""
    js_selftest || die "Protect JS self-test failed after extraction"
}

js_selftest() {
    [[ -f "$APP/protect_js.json" ]] || return 1
    local salt out
    salt=$(python3 -c "import json; print(json.load(open('$APP/protect_js.json'))['bridge_handshake_salt_hex'])") || return 1
    out=$(cd "$APP/kdf" && node kdf_cli.js "{\"data_hex\":\"$(printf '01%.0s' {1..32})\",\"salt_hex\":\"$salt\",\"iterations\":1}" 2>/dev/null) || return 1
    [[ $(python3 -c "import json,sys; print(len(json.loads(sys.argv[1])['key_hex']))" "$out") == 64 ]] || return 1
    out=$(node "$APP/crypto_helper/e_func.js" "$(printf '0%.0s' {1..64})" 2>/dev/null) || return 1
    [[ $out =~ ^[0-9a-f]+$ ]] || return 1
}

# ---------------------------------------------------------------- HA

write_ha_config() {
    [[ -n "${HA_URL:-}" && -n "${HA_TOKEN:-}" ]] || { log "no HA details given; set them later in the admin UI"; return; }
    log "writing ha_config.json"
    HA_URL="$HA_URL" HA_TOKEN="$HA_TOKEN" python3 - "$APP/ha_config.json" <<'PY'
import json, os, sys
p = sys.argv[1]
with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
    json.dump({"base_url": os.environ["HA_URL"].rstrip("/"), "token": os.environ["HA_TOKEN"]}, f)
PY
}

# ---------------------------------------------------------------- health

health() {
    # $1 = new|upgrade ; sets HEALTH_RC: 0 ok, 10 failed, 11 warned
    local mode=$1 fail=0 warnws=0 u
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
    # With the gateway disabled in the admin UI, its units are skipped by
    # ExecCondition and its ports and console link are not expected.
    local gw=1 units=() ports=(8099)
    python3 "$APP/sb_config.py" gateway-enabled 2>/dev/null || gw=0
    for u in "${UNITS[@]}"; do
        if ((gw)) || [[ ! " https lora ws-listener ws " =~ " $u " ]]; then units+=("$u"); fi
    done
    ((gw)) && ports=(443 8381 8571 8099)
    ((gw)) || log "gateway disabled: skipping https, lora, ws-listener, ws, their ports and the console link"
    log "health check (waiting up to 60s for services)"
    local deadline=$((SECONDS + 60))
    while :; do
        local ok=1
        for u in "${units[@]}"; do systemctl is-active -q "superbridge-$u" || ok=0; done
        for p in "${ports[@]}"; do has_output ss -Hltn "sport = :$p" || ok=0; done
        if ((gw)); then
            has_output ss -Hltn "src 127.0.0.1:8572" || ok=0
            has_output ss -Htn state established "dst $CONSOLE_IP:${CONSOLE_PORT:-7442}" || ok=0
        fi
        has_output ss -Hlun "sport = :10001" || ok=0
        ((ok)) && break
        ((SECONDS >= deadline)) && break
        sleep 3
    done
    for u in "${units[@]}"; do
        if systemctl is-active -q "superbridge-$u"; then log "✓ superbridge-$u active"
        else log "✗ superbridge-$u $(systemctl is-active "superbridge-$u" || true)"; fail=1
             journalctl -u "superbridge-$u" -n 15 --no-pager 2>/dev/null | sed 's/^/[install]     /' || true
        fi
    done
    for p in "${ports[@]}"; do
        if has_output ss -Hltn "sport = :$p"; then log "✓ TCP $p listening"; else log "✗ TCP $p not listening"; fail=1; fi
    done
    if ((gw)); then
        if has_output ss -Hltn "src 127.0.0.1:8572"; then log "✓ TCP 127.0.0.1:8572 listening"; else log "✗ TCP 127.0.0.1:8572 not listening"; fail=1; fi
    fi
    if has_output ss -Hlun "sport = :10001"; then log "✓ UDP 10001 listening"; else log "✗ UDP 10001 not listening"; fail=1; fi
    if ((!gw)); then
        :
    elif has_output ss -Htn state established "dst $CONSOLE_IP:${CONSOLE_PORT:-7442}"; then
        log "✓ connected to console $CONSOLE_IP:${CONSOLE_PORT:-7442}"
    elif [[ $mode == new ]]; then
        log "! not connected to console $CONSOLE_IP:${CONSOLE_PORT:-7442} yet (warning on a new deploy)"; warnws=1
    else
        log "✗ not connected to console $CONSOLE_IP:${CONSOLE_PORT:-7442}"; fail=1
    fi
    if js_selftest; then log "✓ Protect JS self-test"; else log "✗ Protect JS self-test"; fail=1; fi
    if [[ -f "$APP/ha_config.json" ]]; then
        local code
        code=$(python3 - "$APP/ha_config.json" <<'PY' || true
import json, sys, urllib.request, ssl
c = json.load(open(sys.argv[1]))
if not c.get("base_url") or not c.get("token"):
    print("unset"); sys.exit()
req = urllib.request.Request(c["base_url"].rstrip("/") + "/api/", headers={"Authorization": "Bearer " + c["token"]})
try:
    print(urllib.request.urlopen(req, timeout=10, context=ssl.create_default_context()).status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception as e:
    print(type(e).__name__)
PY
)
        case $code in
            200) log "✓ Home Assistant API reachable" ;;
            unset) log "- Home Assistant not configured" ;;
            *) log "✗ Home Assistant API check: $code"; fail=1 ;;
        esac
    fi
    # Reported through HEALTH_RC, not the return code: a non-zero return would
    # trip errexit and the ERR trap for what is a normal outcome.
    HEALTH_RC=0
    if ((fail)); then HEALTH_RC=10; elif ((warnws)); then HEALTH_RC=11; fi
}

restart_all() {
    log "restarting services"
    for u in "${UNITS[@]}"; do systemctl enable -q "superbridge-$u"; done
    for u in "${UNITS[@]}"; do systemctl restart "superbridge-$u"; done
}

# ---------------------------------------------------------------- modes

do_new() {
    [[ -f "$ENV_FILE" ]] && die "$ENV_FILE exists: this host is already installed; use --upgrade"
    [[ -n "${CONSOLE_IP:-}" ]] || die "CONSOLE_IP not given"
    install_packages
    install_code
    refresh_catalog optional
    extract_protect_js
    new_identity
    ensure_cert
    write_ha_config
    restart_all
    health new
}

do_upgrade() {
    [[ -d "$APP" ]] || die "$APP not found: nothing to upgrade"
    log "installed version: $(cat "$APP/VERSION" 2>/dev/null || echo legacy) -> $(cat "$BUNDLE/VERSION")"
    local legacy=0
    if [[ ! -f "$ENV_FILE" ]]; then
        legacy=1
        CONSOLE_IP=$(legacy_env | sed -n 's/^CONSOLE_IP=//p')
    else
        CONSOLE_IP=$(sed -n 's/^CONSOLE_IP=//p' "$ENV_FILE")
    fi
    install_packages
    if ((legacy)); then migrate_legacy; fi   # before install_code overwrites the files it reads
    install_code
    refresh_catalog optional

    local need=0
    js_selftest || need=1
    if ((need)) || [[ $REEXTRACT == yes ]]; then
        ((need)) && log "Protect JS missing or failing its self-test: re-extracting"
        extract_protect_js
    else
        log "keeping existing Protect JS"
    fi

    # Older installs without a protect_js.json still work if the JS self-test
    # passes, but the new code also needs the handshake constants.
    [[ -f "$APP/protect_js.json" ]] || die "protect_js.json missing after upgrade"

    ensure_cert
    if [[ -n "${HA_URL:-}" ]]; then write_ha_config; fi
    restart_all
    health upgrade
}

# ---------------------------------------------------------------- container

protect_version_now() { nvr_ssh "dpkg-query -W -f='\${Version}' unifi-protect" 2>/dev/null || true; }

protect_version_extracted() {
    python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('protect_version',''))" \
        "$APP/protect_js.json" 2>/dev/null || true
}

refresh_gateway_ip() {
    # A container's IP is the network's to give: follow it unless pinned in
    # the environment. Protect connects back to GATEWAY_IP, so a stale value
    # would leave the device offline after a move. The MAC stays as stored.
    local cur want
    cur=$(sed -n 's/^GATEWAY_IP=//p' "$ENV_FILE")
    want=${GATEWAY_IP:-$(ip -4 route get "$CONSOLE_IP" | sed -n 's/.* src \([0-9.]*\).*/\1/p')}
    valid_ip "$want" || { log "could not determine this container's IP; keeping GATEWAY_IP=$cur"; return; }
    if [[ $want != "$cur" ]]; then
        sed -i "s/^GATEWAY_IP=.*/GATEWAY_IP=$want/" "$ENV_FILE"
        log "GATEWAY_IP changed: $cur -> $want"
    fi
    local stored dev now
    stored=$(sed -n 's/^GATEWAY_MAC=//p' "$ENV_FILE")
    dev=$(ip -4 route get "$CONSOLE_IP" | sed -n 's/.* dev \([^ ]*\).*/\1/p')
    now=$(cat "/sys/class/net/$dev/address" 2>/dev/null || true)
    if [[ -z ${SUPERBRIDGE_ADDON:-} && -n $now && ${now,,} != "${stored,,}" ]]; then
        log "note: interface MAC $now differs from the stored GATEWAY_MAC $stored (pin mac_address in compose to keep them equal)"
    fi
}

do_container_init() {
    log "SuperBridge $(cat "$BUNDLE/VERSION"), data in $APP"
    mkdir -p "$APP/kdf" "$APP/crypto_helper"
    install -m 755 "$BUNDLE/src/kdf/kdf_cli.js" "$APP/kdf/"
    install -m 644 "$BUNDLE/src/crypto_helper/e_func.js" "$APP/crypto_helper/"
    local have_pw=0
    [[ -n "${NVR_SSH_PASSWORD:-}" ]] && have_pw=1

    if [[ ! -f "$ENV_FILE" ]]; then
        log "first start: creating the site identity"
        [[ -n "${CONSOLE_IP:-}" ]] || die "set CONSOLE_IP (the Protect console's IP) for the first start"
        ((have_pw)) || die "set NVR_SSH_PASSWORD or NVR_SSH_PASSWORD_FILE for the first start (the Protect JS is extracted from the console)"
        extract_protect_js
        new_identity
    else
        CONSOLE_IP=$(sed -n 's/^CONSOLE_IP=//p' "$ENV_FILE")
        refresh_gateway_ip
        local need=0 now was
        js_selftest || { need=1; log "Protect JS missing or failing its self-test"; }
        if ((have_pw && ! need)); then
            now=$(protect_version_now); was=$(protect_version_extracted)
            if [[ -n $now && $now != "$was" ]]; then
                need=1; log "Protect changed: ${was:-unknown} -> $now"
            fi
        fi
        if ((need)); then
            ((have_pw)) || die "the Protect JS needs (re-)extracting: set NVR_SSH_PASSWORD or NVR_SSH_PASSWORD_FILE"
            extract_protect_js
        else
            log "keeping existing Protect JS"
        fi
    fi
    nvr_ssh_close
    ensure_cert
    # The add-on's token comes from the Supervisor and is rewritten every start.
    if [[ -n ${SUPERBRIDGE_ADDON:-} || ! -f "$APP/ha_config.json" ]]; then write_ha_config; fi
    [[ -f "$APP/fw_catalog.json" ]] || refresh_catalog optional
}

main() {
    [[ $EUID -eq 0 ]] || die "run as root"
    load_answers
    case "${1:-}" in
        --new) do_new ;;
        --upgrade) do_upgrade ;;
        --packages) install_packages ;;
        --missing-packages) missing_packages ;;
        --refresh-catalog) refresh_catalog ;;
        --container-init) do_container_init ;;
        --migrate-preview)
            if [[ -f "$ENV_FILE" ]]; then cat "$ENV_FILE"; else legacy_env; fi ;;
        --health) health upgrade ;;
        *) sed -n '2,29p' "${BASH_SOURCE[0]}"; exit 1 ;;
    esac
    exit "$HEALTH_RC"
}

main "$@"
