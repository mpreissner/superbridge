#!/usr/bin/env bash
# SuperBridge deploy for Proxmox VE. Run as root on a PVE node, from a checkout:
#
#   deploy/proxmox/superbridge-deploy.sh
#
# Scans the cluster for SuperBridge containers, then either upgrades one or
# creates a new LXC and installs into it. Everything is logged, sanitized, to
# /var/log/superbridge-deploy/ so the log can be attached to a bug report.
#
# Secrets (NVR password, HA token, CT root password) are read hidden, never put
# on a command line, and redacted from the log.
set -Eeuo pipefail
# Not 077: pct create inherits the umask, and an unprivileged CT's rootfs dir
# must be enterable by the mapped root (uid 100000). Private files (log,
# secrets, answers) get explicit modes or live in the 700 mktemp dir.
umask 022

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/../.." && pwd)"
SB_VERSION="$(cat "$REPO/VERSION" 2>/dev/null || echo unknown)"
LOG_DIR=/var/log/superbridge-deploy
TS="$(date +%Y%m%d-%H%M%S)"
LOG="$LOG_DIR/$TS.log"
LOCAL_NODE="$(hostname -s)"
RELEASES_API=https://api.github.com/repos/mpreissner/superbridge/releases/latest
RELEASES_URL=https://github.com/mpreissner/superbridge/releases
TARBALL_URL=https://github.com/mpreissner/superbridge/archive/refs/tags
LATEST_VERSION=""  # newest published release, if GitHub answered

# State used by the failure handler.
MODE=""            # new | upgrade
CTID=""
TARGET_NODE="$LOCAL_NODE"
CT_CREATED=0
SNAPSHOT=""
BACKUP_TGZ=""
WORK="$(mktemp -d /tmp/superbridge-deploy.XXXXXX)"
SECRETS_FILE="$WORK/secrets"
LOG_STARTED=0
: > "$SECRETS_FILE"; chmod 600 "$SECRETS_FILE"
RUN_FAILED=""      # last command run() saw fail, for a readable error message

# ------------------------------------------------------------------ logging

# Reads stdin, writes it with every registered secret and secret-shaped string
# redacted. Re-reads the secrets file whenever it changes, so a secret entered
# mid-run is redacted from then on. Keeps the last good list if the file goes.
# shellcheck disable=SC2016
SANITIZER='
use strict; use warnings;
my $f = shift; my $sig = ""; my @s; my $pem = 0;
$| = 1;
while (my $l = <STDIN>) {
    my @st = stat $f;
    if (@st && "$st[7]:$st[9]" ne $sig) {
        $sig = "$st[7]:$st[9]"; @s = ();
        if (open my $fh, "<", $f) {
            while (my $e = <$fh>) {
                chomp $e; my ($n, $v) = split /\t/, $e, 2;
                push @s, [$n, $v] if defined $v && length $v;
            }
            close $fh;
        }
        @s = sort { length($b->[1]) <=> length($a->[1]) } @s;
    }
    if ($pem) {
        $pem = 0 if $l =~ /-----END [A-Z0-9 ]*KEY-----/;
        next;
    }
    if ($l =~ /-----BEGIN [A-Z0-9 ]*KEY-----/) {
        print "<redacted:pem-key>\n";
        $pem = 1 unless $l =~ /-----END [A-Z0-9 ]*KEY-----/;
        next;
    }
    for my $p (@s) { my $v = quotemeta $p->[1]; $l =~ s/$v/<redacted:$p->[0]>/g; }
    $l =~ s/(Bearer\s+)\S+/$1<redacted>/gi;
    $l =~ s/eyJ[\w-]+\.[\w-]+\.[\w-]+/<redacted:jwt>/g;
    print $l;
}'

start_log() {
    mkdir -p "$LOG_DIR"; chmod 700 "$LOG_DIR"
    : > "$LOG"; chmod 600 "$LOG"
    exec 3>&1 4>&2                                   # 3/4: the raw terminal
    exec 5> >(perl -e "$SANITIZER" "$SECRETS_FILE" >>"$LOG")   # 5: log only
    exec > >(tee /dev/fd/5) 2>&1                     # stdout/stderr: terminal + log
    LOG_STARTED=1
}

say()     { printf '%s\n' "$*"; }
logonly() { printf '%s %s\n' "$(date +%T)" "$*" >&5; }
phase()   { say ""; say "== $* =="; logonly "phase: $*"; }
warn()    { say "WARNING: $*"; }

add_secret() {  # name value
    [[ -n "$2" ]] || return 0
    printf '%s\t%s\n' "$1" "$2" >> "$SECRETS_FILE"
}

# Run an external command, logging it and its exit code.
run() {
    logonly "+ $(printf '%q ' "$@")"
    local rc=0
    "$@" || rc=$?
    logonly "  exit $rc"
    ((rc == 0)) || RUN_FAILED="$1${2:+ $2}"
    return "$rc"
}

# ------------------------------------------------------------------ prompts

ask() {  # var prompt default validator
    local __v=$1 prompt=$2 def=${3:-} check=${4:-} ans
    while :; do
        read -r -p "$prompt${def:+ [$def]}: " ans </dev/tty 2>&4 || exit 1
        ans=${ans:-$def}
        if [[ -z $check ]] || $check "$ans"; then break; fi
        say "  not valid"   # the rejected text is not echoed: it may be a misplaced secret
    done
    printf -v "$__v" '%s' "$ans"
    logonly "answer: $prompt = $ans"
}

ask_secret() {  # var name prompt [optional]
    local __v=$1 name=$2 prompt=$3 optional=${4:-} ans
    while :; do
        read -r -s -p "$prompt: " ans </dev/tty 2>&4 || exit 1
        printf '\n' >&4
        [[ -n $ans || -n $optional ]] && break
        say "  a value is required"
    done
    add_secret "$name" "$ans"
    printf -v "$__v" '%s' "$ans"
    logonly "answer: $prompt = ${ans:+<redacted:$name>}"
}

confirm() {  # prompt default(y|n)
    local def=${2:-n} ans
    read -r -p "$1 [$([[ $def == y ]] && echo Y/n || echo y/N)]: " ans </dev/tty 2>&4 || exit 1
    ans=${ans:-$def}
    logonly "answer: $1 = $ans"
    [[ ${ans,,} == y* ]]
}

choose() {  # var prompt item...   (default: first item)
    local __v=$1 prompt=$2; shift 2
    local items=("$@") i ans
    for i in "${!items[@]}"; do say "  $((i + 1))) ${items[$i]}"; done
    while :; do
        read -r -p "$prompt [1]: " ans </dev/tty 2>&4 || exit 1
        ans=${ans:-1}
        if [[ $ans =~ ^[0-9]+$ ]] && ((ans >= 1 && ans <= ${#items[@]})); then
            ans=${items[$((ans - 1))]}; break
        fi
        for i in "${items[@]}"; do [[ $i == "$ans" ]] && break 2; done
        say "  pick a number from the list"
    done
    printf -v "$__v" '%s' "$ans"
    logonly "answer: $prompt = $ans"
}

valid_int()      { [[ $1 =~ ^[0-9]+$ ]] && (($1 > 0)); }
valid_ip()       { [[ $1 =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] &&
                   ((BASH_REMATCH[1] < 256 && BASH_REMATCH[2] < 256 && BASH_REMATCH[3] < 256 && BASH_REMATCH[4] < 256)); }
valid_cidr()     { [[ $1 == dhcp ]] || { [[ $1 =~ ^(.+)/([0-9]{1,2})$ ]] && valid_ip "${BASH_REMATCH[1]}" && ((BASH_REMATCH[2] <= 32)); }; }
valid_ip_opt()   { [[ -z $1 ]] || valid_ip "$1"; }
valid_vlan()     { [[ -z $1 ]] || { [[ $1 =~ ^[0-9]+$ ]] && (($1 >= 1 && $1 <= 4094)); }; }
valid_hostname() { [[ $1 =~ ^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$ ]]; }
valid_ctid()     { [[ $1 =~ ^[0-9]+$ ]] && (($1 >= 100)) && pvesh get /cluster/nextid --vmid "$1" >/dev/null 2>&1; }
valid_url_opt()  { [[ -z $1 || $1 =~ ^https?://[^[:space:]]+$ ]]; }

# ------------------------------------------------------------------ node / CT helpers

on_node() {  # run a command on TARGET_NODE (locally or over the cluster's root ssh)
    if [[ $TARGET_NODE == "$LOCAL_NODE" ]]; then
        "$@"
    else
        ssh -o BatchMode=yes -o ConnectTimeout=5 "root@$TARGET_NODE" "$(printf '%q ' "$@")"
    fi
}

ct_exec() { on_node pct exec "$CTID" -- "$@"; }

ct_push() {  # local_file ct_path perms
    if [[ $TARGET_NODE == "$LOCAL_NODE" ]]; then
        run pct push "$CTID" "$1" "$2" --perms "$3"
    else
        local tmp="/tmp/superbridge-push.$$"
        run scp -q -o BatchMode=yes "$1" "root@$TARGET_NODE:$tmp"
        run on_node pct push "$CTID" "$tmp" "$2" --perms "$3"
        on_node rm -f "$tmp"
    fi
}

ct_status() { on_node pct status "$CTID" 2>/dev/null | awk '{print $2}'; }

ct_ipv4() { ct_exec ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1; }

# ------------------------------------------------------------------ cleanup / failure

cleanup() {
    rm -rf "$WORK/answers" "$WORK/bundle.tgz"
    # Let the log pipeline drain before the secrets list it relies on goes away.
    if ((LOG_STARTED)); then
        exec 1>&3 2>&4 5>&-
        sleep 0.3
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT

FAILING=0
fail() {  # message
    ((FAILING)) && exit 1
    FAILING=1
    trap - ERR
    set +e
    say ""
    say "Deploy failed: $1"
    if [[ $MODE == new && $CT_CREATED == 1 ]]; then
        if confirm "Destroy the half-built container $CTID?" n; then
            run pct stop "$CTID" >/dev/null 2>&1
            run pct destroy "$CTID" --purge 1
            say "Container $CTID destroyed."
        else
            say "Container $CTID kept. Re-run this script and choose Upgrade to finish the install."
            if ((ON_INSTALL_NET)); then
                say "It is still on the install network; it is moved back to the Protect network by:"
                say "  pct stop $CTID && pct set $CTID --net0 '$FINAL_NET0' && pct start $CTID"
            fi
        fi
    elif [[ $MODE == upgrade ]]; then
        # Back on its real network first: Protect must find it there whatever else happens.
        if ((ON_INSTALL_NET)); then
            set_net0 "$FINAL_NET0" && ON_INSTALL_NET=0
            ((ON_INSTALL_NET)) && say "Could not restore net0; run: pct stop $CTID && pct set $CTID --net0 '$FINAL_NET0' && pct start $CTID"
        fi
        if [[ -n $SNAPSHOT || -n $BACKUP_TGZ ]] && confirm "Roll container $CTID back to its pre-upgrade state?" y; then
            rollback
        fi
    fi
    say ""
    say "Send $LOG with your bug report (secrets are redacted; read it first if you like)."
    exit 1
}

on_err() {
    local rc=$1 line=$2 cmd=$3
    # A failure inside run() surfaces as its 'return "$rc"'; name the real command.
    # shellcheck disable=SC2016  # literal match on the command text
    if [[ $cmd == 'return "$rc"' && -n $RUN_FAILED ]]; then cmd="$RUN_FAILED"; fi
    logonly "ERR: line $line: $cmd (exit $rc)"
    fail "line $line: $cmd (exit $rc)"
}
trap 'on_err $? $LINENO "$BASH_COMMAND"' ERR
trap 'fail "interrupted"' INT TERM

rollback() {
    if [[ -n $SNAPSHOT ]]; then
        say "Rolling back to snapshot $SNAPSHOT"
        [[ $(ct_status) == running ]] && run on_node pct stop "$CTID"
        run on_node pct rollback "$CTID" "$SNAPSHOT" || { say "Rollback failed; snapshot $SNAPSHOT is still there."; return 1; }
        [[ $(ct_status) == running ]] || run on_node pct start "$CTID"
        say "Rolled back. The snapshot is kept; delete it with: pct delsnapshot $CTID $SNAPSHOT"
    elif [[ -n $BACKUP_TGZ ]]; then
        say "Restoring $BACKUP_TGZ inside the container"
        run ct_exec bash -c "tar -xzf '$BACKUP_TGZ' -C / && systemctl daemon-reload && systemctl restart 'superbridge-*'" \
            || { say "Restore failed; the backup is still at $BACKUP_TGZ in the container."; return 1; }
        say "Restored."
    fi
}

# ------------------------------------------------------------------ preflight

preflight() {
    [[ $EUID -eq 0 ]] || { echo "Run as root." >&2; exit 1; }
    if ! { command -v pveversion && command -v pct && command -v pvesh; } >/dev/null; then echo "This must run on a Proxmox VE node (pveversion/pct/pvesh not found)." >&2; exit 1; fi
    ((BASH_VERSINFO[0] >= 5)) || { echo "bash 5 or newer required." >&2; exit 1; }
    [[ -f $REPO/deploy/install.sh && -f $REPO/src/lora_gateway.py ]] \
        || { echo "Run this from a SuperBridge checkout (deploy/proxmox/superbridge-deploy.sh)." >&2; exit 1; }

    start_log
    say "SuperBridge deploy $SB_VERSION"
    say "Log: $LOG"
    logonly "script version: $SB_VERSION"
    local commit
    if commit=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null); then
        git -C "$REPO" diff --quiet 2>/dev/null || commit+=" (modified)"
    elif [[ -f "$REPO/COMMIT" ]]; then
        commit="$(head -c 64 "$REPO/COMMIT") (from COMMIT file, not a git checkout)"
    else
        commit="unknown (not a git checkout)"
    fi
    logonly "git commit: $commit"
    logonly "pve: $(pveversion 2>/dev/null)"
    logonly "node: $LOCAL_NODE"
    logonly "cluster: $(pvecm status 2>/dev/null | awk -F': *' '/^Name:/{print $2; exit}' || true)"
    check_for_release
}

# ------------------------------------------------------------------ release check

version_newer() {  # a b: true if a is a newer version than b
    [[ $1 != "$2" && $(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -1) == "$1" ]]
}

latest_release() {  # prints the newest release version, or nothing
    curl -fsS --max-time 5 -H 'Accept: application/vnd.github+json' "$RELEASES_API" 2>/dev/null |
        perl -MJSON::PP -0777 -ne '
            my $t = eval { decode_json($_)->{tag_name} } // "";
            $t =~ s/^v//;
            print $t if $t =~ /^[0-9]+(\.[0-9]+)*$/;' 2>/dev/null || true
}

check_for_release() {
    if [[ -n ${SB_SKIP_UPDATE_CHECK:-} ]]; then
        logonly "release check: skipped"
        return 0
    fi
    LATEST_VERSION=$(latest_release)
    if [[ -z $LATEST_VERSION ]]; then
        logonly "release check: no answer from GitHub"
        return 0
    fi
    logonly "release check: latest $LATEST_VERSION, this copy $SB_VERSION"
    version_newer "$LATEST_VERSION" "$SB_VERSION" || return 0

    say ""
    # REPO must be the checkout's top, not a copy that happens to sit in some other repo.
    if [[ $(git -C "$REPO" rev-parse --show-toplevel 2>/dev/null) == "$REPO" ]]; then
        switch_checkout
    elif [[ -e $REPO/.git ]]; then
        # A checkout, but git isn't installed: don't replace it with a tarball.
        say "SuperBridge $LATEST_VERSION is available (this checkout is $SB_VERSION): $RELEASES_URL"
    else
        switch_tarball
    fi
}

restart_self() {  # message
    say "$1; restarting the deploy script."
    say ""
    cleanup
    trap - EXIT ERR INT TERM
    cd "$REPO"
    SB_SKIP_UPDATE_CHECK=1 exec bash "$REPO/deploy/proxmox/superbridge-deploy.sh"
}

switch_checkout() {
    if ! git -C "$REPO" diff --quiet 2>/dev/null || ! git -C "$REPO" diff --cached --quiet 2>/dev/null; then
        warn "SuperBridge $LATEST_VERSION is available (this copy is $SB_VERSION), but this checkout has local changes; not switching it. $RELEASES_URL"
        return 0
    fi
    say "SuperBridge $LATEST_VERSION is available (this checkout is $SB_VERSION)."
    confirm "Switch this checkout to v$LATEST_VERSION and restart?" y || return 0
    if ! run git -C "$REPO" fetch --quiet --tags origin || ! run git -C "$REPO" checkout --quiet "v$LATEST_VERSION"; then
        warn "Could not switch to v$LATEST_VERSION; carrying on with $SB_VERSION."
        return 0
    fi
    restart_self "Switched to v$LATEST_VERSION"
}

switch_tarball() {  # replace a release tarball (or other plain copy) with the newer release
    local parent backup staged
    parent=$(dirname "$REPO")
    backup="$REPO-$SB_VERSION-bak"
    [[ -e $backup ]] && backup+="-$(date +%Y%m%d%H%M%S)"
    say "SuperBridge $LATEST_VERSION is available (this copy is $SB_VERSION)."
    if [[ $REPO == / || ! -w $parent ]]; then
        say "Can't replace $REPO in place: $RELEASES_URL"
        return 0
    fi
    confirm "Download v$LATEST_VERSION into $REPO and restart? This copy is kept as $backup" y || return 0
    if ! staged=$(mktemp -d "$REPO.new.XXXXXX" 2>/dev/null); then
        warn "Can't write next to $REPO; carrying on with $SB_VERSION. $RELEASES_URL"
        return 0
    fi
    if ! curl -fsSL --max-time 120 "$TARBALL_URL/v$LATEST_VERSION.tar.gz" | tar xz --strip-components=1 -C "$staged" 2>/dev/null ||
        [[ $(cat "$staged/VERSION" 2>/dev/null) != "$LATEST_VERSION" || ! -f $staged/deploy/proxmox/superbridge-deploy.sh ]]; then
        rm -rf "$staged"
        warn "Could not download v$LATEST_VERSION; carrying on with $SB_VERSION. $RELEASES_URL"
        return 0
    fi
    chmod 755 "$staged"
    if ! mv "$REPO" "$backup" || ! mv "$staged" "$REPO"; then
        [[ -d $REPO ]] || mv "$backup" "$REPO"
        rm -rf "$staged"
        warn "Could not swap in v$LATEST_VERSION; carrying on with $SB_VERSION."
        return 0
    fi
    logonly "release check: $REPO replaced with v$LATEST_VERSION, old copy at $backup"
    restart_self "Downloaded v$LATEST_VERSION (old copy: $backup)"
}

# ------------------------------------------------------------------ scan

FOUND=()   # "ctid|node|name|status|ip|version"

scan() {
    phase "Scanning the cluster for SuperBridge containers"
    local list line vmid node name status tags kind ip ver
    list=$(pvesh get /cluster/resources --type vm --output-format json | perl -MJSON::PP -0777 -ne '
        for (@{decode_json($_)}) {
            next unless ($_->{type} // "") eq "lxc";
            print join("\t", $_->{vmid}, $_->{node}, $_->{name} // "", $_->{status} // "", $_->{tags} // ""), "\n";
        }')
    # fd 6, not stdin: pct exec and ssh inside the loop would swallow the list.
    while IFS=$'\t' read -r -u 6 vmid node name status tags; do
        [[ -n $vmid ]] || continue
        kind=""
        if [[ ";${tags//[, ]/;};" == *";superbridge;"* ]]; then
            kind=tagged
        elif [[ $node == "$LOCAL_NODE" && $status == running ]] &&
             timeout 10 pct exec "$vmid" -- test -f /opt/superbridge/lora_gateway.py </dev/null 2>/dev/null; then
            kind=legacy
        fi
        [[ -n $kind ]] || continue
        ip="-"; ver="-"
        if [[ $status == running ]]; then
            TARGET_NODE=$node CTID=$vmid
            ip=$(ct_ipv4 || true); ip=${ip:--}
            ver=$(ct_exec cat /opt/superbridge/VERSION 2>/dev/null || true)
            [[ -n $ver ]] || ver=$( [[ $kind == legacy ]] && echo legacy || echo "not installed")
        fi
        FOUND+=("$vmid|$node|$name|$status|$ip|$ver")
    done 6<<<"$list"
    TARGET_NODE=$LOCAL_NODE CTID=""

    if ((${#FOUND[@]} == 0)); then
        say "No SuperBridge containers found."
    else
        printf '  %-4s %-7s %-12s %-16s %-9s %-15s %s\n' "#" CTID NODE NAME STATUS IP VERSION
        local i f
        for i in "${!FOUND[@]}"; do
            IFS='|' read -r vmid node name status ip ver <<<"${FOUND[$i]}"
            if [[ -n $LATEST_VERSION && $ver =~ ^[0-9]+(\.[0-9]+)*$ ]] && version_newer "$LATEST_VERSION" "$ver"; then
                ver+=" ($LATEST_VERSION available)"
            fi
            printf '  %-4s %-7s %-12s %-16s %-9s %-15s %s\n' "$((i + 1))" "$vmid" "$node" "$name" "$status" "$ip" "$ver"
        done
    fi
}

menu() {
    local opts=() f vmid node
    for f in "${FOUND[@]}"; do
        IFS='|' read -r vmid node _ <<<"$f"
        opts+=("Upgrade CT $vmid on $node")
    done
    opts+=("New deploy" "Quit")
    say ""
    local pick
    choose pick "Choose" "${opts[@]}"
    case $pick in
        "New deploy") MODE=new ;;
        Quit) say "Nothing changed."; exit 0 ;;
        *) MODE=upgrade; CTID=$(awk '{print $3}' <<<"$pick"); TARGET_NODE=$(awk '{print $5}' <<<"$pick") ;;
    esac
    logonly "mode: $MODE${CTID:+ ct=$CTID node=$TARGET_NODE}"
}

# ------------------------------------------------------------------ bundle / install

make_bundle() {
    run tar -C "$REPO" -czf "$WORK/bundle.tgz" \
        --exclude='__pycache__' --exclude='*.pyc' --exclude='*.log' \
        --exclude='src/kdf/mod*.js' --exclude='src/crypto_helper/mod*.js' \
        --exclude='*.pem' --exclude='*.key' --exclude='protect_js.json' \
        VERSION src deploy
}

push_bundle() {
    make_bundle
    ct_push "$WORK/bundle.tgz" /root/superbridge-bundle.tgz 600
    run ct_exec bash -c 'rm -rf /root/superbridge-bundle && mkdir -p /root/superbridge-bundle &&
        tar -xzf /root/superbridge-bundle.tgz -C /root/superbridge-bundle && rm -f /root/superbridge-bundle.tgz'
}

write_answers() {  # KEY=VALUE ... ; pushed mode 600, deleted by install.sh on exit
    local kv
    : > "$WORK/answers"; chmod 600 "$WORK/answers"
    for kv in "$@"; do
        if [[ -n ${kv#*=} ]]; then printf '%s=%q\n' "${kv%%=*}" "${kv#*=}" >> "$WORK/answers"; fi
    done
    ct_push "$WORK/answers" /root/.superbridge-install.env 600
    rm -f "$WORK/answers"
    logonly "answers pushed: $(printf '%s ' "${@%%=*}")"
}

run_install() {  # mode [keep] ; returns install.sh's exit code. keep: leave the bundle for a later step
    local rc=0
    say "Running install.sh $1 inside CT $CTID (output follows)"
    logonly "+ pct exec $CTID -- bash /root/superbridge-bundle/deploy/install.sh $1"
    ct_exec bash /root/superbridge-bundle/deploy/install.sh "$1" || rc=$?
    logonly "  exit $rc"
    [[ ${2:-} == keep ]] || ct_exec rm -rf /root/superbridge-bundle /root/.superbridge-install.env || true
    return "$rc"
}

# ------------------------------------------------------------------ networks

NET_BRIDGE="" NET_VLAN=""
# Asks for a bridge (SDN vnets included) and VLAN tag; sets NET_BRIDGE, NET_VLAN.
ask_net() {
    local bridges vnets
    mapfile -t bridges < <(on_node ip -br link show type bridge | awk '$1 !~ /^(fwbr|fwln|fwpr|veth|tap)/ {print $1}')
    mapfile -t vnets < <(pvesh get /cluster/sdn/vnets --output-format json 2>/dev/null |
        perl -MJSON::PP -0777 -ne 'print "$_->{vnet}\n" for @{decode_json($_)}' 2>/dev/null || true)
    local all=("${bridges[@]}") v is_vnet=0
    for v in "${vnets[@]}"; do [[ " ${bridges[*]} " == *" $v "* ]] || all+=("$v"); done
    ((${#all[@]})) || fail "no Linux bridges found"
    say "Network bridge (SDN vnets included):"; choose NET_BRIDGE "Bridge" "${all[@]}"
    for v in "${vnets[@]}"; do [[ $v == "$NET_BRIDGE" ]] && is_vnet=1; done
    NET_VLAN=""
    if ((is_vnet)); then
        say "  $NET_BRIDGE is an SDN vnet; it carries its own VLAN tag."
    else
        ask NET_VLAN "VLAN tag (blank for none)" "" valid_vlan
    fi
}

# The temporary network used only while packages install or the firmware
# catalogue refreshes.
USE_INSTALL_NET=0 INST_BRIDGE="" INST_VLAN="" INST_IP="" INST_GW=""
ON_INSTALL_NET=0   # the CT is on the install network right now
FINAL_NET0=""      # the CT's real net0, restored after the install network

ask_install_net() {
    say ""
    say "Install network: any bridge/VLAN with outbound internet. The container sits"
    say "there only while packages install or the firmware catalogue refreshes, keeps"
    say "the same MAC, then moves back."
    ask_net
    INST_BRIDGE=$NET_BRIDGE INST_VLAN=$NET_VLAN
    ask INST_IP "Install network IPv4 address in CIDR form, or 'dhcp'" dhcp valid_cidr
    INST_GW=""
    [[ $INST_IP == dhcp ]] || ask INST_GW "Install network gateway" "" valid_ip
    USE_INSTALL_NET=1
}

net0_for() {  # bridge vlan ip gw mac
    local n="name=eth0,bridge=$1,hwaddr=$5,firewall=0"
    if [[ $3 == dhcp ]]; then n+=",ip=dhcp"; else n+=",ip=$3,gw=$4"; fi
    [[ -n $2 ]] && n+=",tag=$2"
    printf '%s\n' "$n"
}

wait_ip() {  # prints the CT's IPv4 once it has one; returns 1 after 60 s
    local deadline=$((SECONDS + 60)) ip=""
    while ((SECONDS < deadline)); do
        ip=$(ct_ipv4 || true)
        [[ -n $ip ]] && { printf '%s\n' "$ip"; return 0; }
        sleep 2
    done
    return 1
}

set_net0() {  # net0 ; restarts the CT on it. stop/set/start: the CT's ifupdown only reads it at boot
    say "Moving CT $CTID: net0 $1"
    [[ $(ct_status) == running ]] && run on_node pct stop "$CTID"
    run on_node pct set "$CTID" --net0 "$1"
    run on_node pct start "$CTID"
    local ip
    ip=$(wait_ip) || { say "  no IPv4 address within 60 s"; return 1; }
    say "  container IP $ip"
}

to_install_net() {
    local mac
    mac=$(sed -n 's/.*hwaddr=\([^,]*\).*/\1/p' <<<"$FINAL_NET0")
    set_net0 "$(net0_for "$INST_BRIDGE" "$INST_VLAN" "$INST_IP" "$INST_GW" "$mac")" \
        || fail "container got no address on the install network"
    ON_INSTALL_NET=1
}

to_final_net() {
    set_net0 "$FINAL_NET0" || fail "container got no address back on the Protect network"
    ON_INSTALL_NET=0
}

# Checks that the CT reaches the Debian mirror (DNS, then TCP 80).
internet_ok() {
    if ! ct_exec getent hosts deb.debian.org >/dev/null 2>&1; then
        say "  ✗ deb.debian.org does not resolve from the container (DNS)"; return 1
    fi
    if ct_exec timeout 6 bash -c '</dev/tcp/deb.debian.org/80' 2>/dev/null; then
        say "  ✓ Debian mirror reachable from the container"; return 0
    fi
    say "  ✗ deb.debian.org:80 not reachable from the container (outbound internet blocked?)"; return 1
}

# Loops until the CT can install packages: retry, switch to a temporary install
# network, or give up. $1 = now: move at once | plan: only decide (upgrade
# decides before its snapshot and moves after it).
need_internet() {
    local pick other
    while ! internet_ok; do
        other=""; ((ON_INSTALL_NET)) && other=" (a different one)"
        choose pick "Package mirror unreachable" \
            "retry (after fixing the firewall or DNS)" \
            "use a temporary install network$other" \
            "abort"
        case $pick in
            retry*) ;;
            use*)   ask_install_net
                    [[ $1 == plan ]] && return 0
                    to_install_net ;;
            *)      [[ $1 == plan ]] && { say "Nothing changed."; exit 0; }
                    fail "the container cannot reach the Debian mirror to install packages" ;;
        esac
    done
}

# Sensor firmware catalogue source (see fw_catalog.py): DNS + TCP 443 from the CT.
fus_ok() { ct_exec timeout 6 bash -c '</dev/tcp/fw-update.ui.com/443' 2>/dev/null; }

refresh_catalog_here() {  # on the network the CT is on now; never fatal
    run_install --refresh-catalog keep && return 0
    warn "firmware catalogue not refreshed; the previous one stays in use"
}

nvr_reachable() {  # ip -> checks TCP 22 and 7442 from inside the CT
    local ok=0 port
    for port in 22 7442; do
        if ct_exec timeout 4 bash -c "</dev/tcp/$1/$port" 2>/dev/null; then
            say "  ✓ NVR $1:$port reachable from the CT"
        else
            say "  ✗ NVR $1:$port not reachable from the CT"; ok=1
        fi
    done
    return "$ok"
}

# ------------------------------------------------------------------ new deploy

random_mac() { printf '02:%s\n' "$(od -An -N5 -tx1 /dev/urandom | tr -s ' \n' ':' | sed 's/^://; s/:$//')"; }

new_prompts() {
    phase "New deploy: settings"
    ask CTID "Container ID" "$(pvesh get /cluster/nextid)" valid_ctid
    ask CT_HOSTNAME "Hostname" "superbridge" valid_hostname

    local storages
    mapfile -t storages < <(pvesm status --content rootdir 2>/dev/null | awk 'NR>1 && $3=="active" {print $1}')
    ((${#storages[@]})) || fail "no active storage with 'rootdir' content"
    say "Root disk storage:"; choose ROOT_STORAGE "Storage" "${storages[@]}"
    ask DISK_GB "Disk size (GB)" 4 valid_int
    ask CORES "CPU cores" 1 valid_int
    ask MEMORY_MB "Memory (MB)" 512 valid_int

    mapfile -t storages < <(pvesm status --content vztmpl 2>/dev/null | awk 'NR>1 && $3=="active" {print $1}')
    ((${#storages[@]})) || fail "no active storage with 'vztmpl' content for the template"
    say "Template storage:"; choose TEMPLATE_STORAGE "Storage" "${storages[@]}"

    say ""
    say "Protect network: where SuperBridge lives, normally the NVR's VLAN."
    ask_net
    BRIDGE=$NET_BRIDGE VLAN=$NET_VLAN
    say "Protect is told this container's IP, so a static address (or a DHCP reservation) is needed."
    ask CT_IP "IPv4 address in CIDR form, or 'dhcp'" "" valid_cidr
    CT_GW=""
    [[ $CT_IP == dhcp ]] || ask CT_GW "Gateway" "" valid_ip
    [[ $CT_IP == dhcp ]] && warn "with DHCP, make a reservation for this container's MAC or the Protect link breaks when the lease changes"
    ask DNS "DNS server (blank = same as this host)" "" valid_ip_opt

    say ""
    say "Installing needs outbound internet (Debian package mirrors) once; SuperBridge"
    say "itself never does. If the Protect network blocks the internet, the container can"
    say "be built on another network and moved to the Protect network afterwards."
    local inet
    choose inet "Internet during install" \
        "the Protect network has internet, or not sure (it is checked first)" \
        "use a temporary install network, then move to the Protect network"
    USE_INSTALL_NET=0
    [[ $inet == use* ]] && ask_install_net

    say ""
    say "The installer logs in to the NVR over SSH once, to copy the Protect JavaScript"
    say "the handshake needs. It stays inside the container."
    ask NVR_IP "NVR / Protect console IP" "" valid_ip
    ask NVR_USER "NVR SSH user" root
    ask_secret NVR_PASS nvr_ssh_password "NVR SSH password"

    say ""
    ask HA_URL "Home Assistant URL, e.g. http://192.168.1.10:8123 (blank = set later in the admin UI)" "" valid_url_opt
    HA_TOKEN=""
    [[ -n $HA_URL ]] && ask_secret HA_TOKEN ha_token "Home Assistant long-lived access token"

    say ""
    local root
    say "Container root login:"
    choose root "Root access" "generate a random password" "type a password" "use an SSH public key file"
    CT_ROOT_PW=""; SSH_KEY_FILE=""; ROOT_PW_GENERATED=0
    case $root in
        use*)  ask SSH_KEY_FILE "Path to the public key file" "/root/.ssh/id_ed25519.pub" 'test -f' ;;
        type*) ask_secret CT_ROOT_PW ct_root_password "CT root password" ;;
        *)     CT_ROOT_PW=$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-20); add_secret ct_root_password "$CT_ROOT_PW"; ROOT_PW_GENERATED=1 ;;
    esac

    GATEWAY_MAC=$(random_mac)
    logonly "generated GATEWAY_MAC=$GATEWAY_MAC"
}

new_summary() {
    phase "Summary"
    say "  Container     $CTID ($CT_HOSTNAME) on $LOCAL_NODE"
    say "  Resources     ${DISK_GB} GB on $ROOT_STORAGE, $CORES core(s), $MEMORY_MB MB"
    say "  Network       $BRIDGE${VLAN:+ vlan $VLAN}, $CT_IP${CT_GW:+ gw $CT_GW}${DNS:+ dns $DNS}"
    ((USE_INSTALL_NET)) &&
    say "  Install net   $INST_BRIDGE${INST_VLAN:+ vlan $INST_VLAN}, $INST_IP${INST_GW:+ gw $INST_GW} (packages only, then moved)"
    say "  MAC           $GATEWAY_MAC (also the gateway MAC Protect sees)"
    say "  NVR           $NVR_USER@$NVR_IP, password ••••"
    say "  Home Asst.    ${HA_URL:-(set later)}${HA_TOKEN:+, token ••••}"
    say "  Root access   $([[ -n $SSH_KEY_FILE ]] && echo "key $SSH_KEY_FILE" || echo "password ••••")"
    confirm "Create the container and install SuperBridge?" y || { say "Nothing changed."; exit 0; }
}

ensure_template() {
    local tmpl
    tmpl=$(pveam list "$TEMPLATE_STORAGE" 2>/dev/null | awk '/debian-13-standard/ {print $1}' | sort -V | tail -1)
    if [[ -z $tmpl ]]; then
        say "No Debian 13 template on $TEMPLATE_STORAGE."
        run pveam update >/dev/null
        local name
        name=$(pveam available --section system | awk '/debian-13-standard/ {print $2}' | sort -V | tail -1)
        [[ -n $name ]] || fail "no debian-13-standard template offered by pveam"
        confirm "Download $name to $TEMPLATE_STORAGE?" y || fail "a Debian 13 template is required"
        run pveam download "$TEMPLATE_STORAGE" "$name"
        tmpl="$TEMPLATE_STORAGE:vztmpl/$name"
    fi
    TEMPLATE=$tmpl
    logonly "template: $TEMPLATE"
}

do_new() {
    new_prompts
    new_summary
    local newlog="$LOG_DIR/$TS-$CTID.log"
    mv "$LOG" "$newlog"; LOG=$newlog

    phase "Creating container $CTID"
    ensure_template
    FINAL_NET0=$(net0_for "$BRIDGE" "$VLAN" "$CT_IP" "$CT_GW" "$GATEWAY_MAC")
    local net=$FINAL_NET0
    if ((USE_INSTALL_NET)); then
        net=$(net0_for "$INST_BRIDGE" "$INST_VLAN" "$INST_IP" "$INST_GW" "$GATEWAY_MAC")
        say "  built on the install network; moved to the Protect network after packages install"
    fi
    local args=(create "$CTID" "$TEMPLATE" --hostname "$CT_HOSTNAME" --rootfs "$ROOT_STORAGE:$DISK_GB"
                --cores "$CORES" --memory "$MEMORY_MB" --swap 512 --unprivileged 1 --features nesting=1
                --onboot 1 --tags superbridge --net0 "$net"
                --description "SuperBridge $SB_VERSION, deployed $(date +%F) by superbridge-deploy.sh")
    [[ -n $DNS ]] && args+=(--nameserver "$DNS")
    [[ -n $SSH_KEY_FILE ]] && args+=(--ssh-public-keys "$SSH_KEY_FILE")
    run pct "${args[@]}"
    CT_CREATED=1
    ON_INSTALL_NET=$USE_INSTALL_NET
    run pct start "$CTID"

    say "Waiting for the network"
    local ip
    ip=$(wait_ip) || fail "container got no IPv4 address within 60 s"
    say "  container IP $ip"

    if [[ -n $CT_ROOT_PW ]]; then
        printf 'root:%s\n' "$CT_ROOT_PW" | pct exec "$CTID" -- chpasswd || fail "could not set the root password"
        logonly "root password set"
    fi

    phase "Installing packages"
    push_bundle
    need_internet now
    run_install --packages keep || fail "package install failed (see above)"

    if ((ON_INSTALL_NET)); then
        phase "Firmware catalogue"
        refresh_catalog_here
        phase "Moving to the Protect network"
        to_final_net
    fi
    GATEWAY_IP=$(wait_ip) || fail "container got no IPv4 address on the Protect network"
    if [[ $CT_IP != dhcp && $GATEWAY_IP != "${CT_IP%/*}" ]]; then
        fail "container came up as $GATEWAY_IP, expected ${CT_IP%/*}"
    fi

    phase "Checking the NVR"
    while ! nvr_reachable "$NVR_IP"; do
        if confirm "Re-enter the NVR IP?" y; then
            ask NVR_IP "NVR / Protect console IP" "$NVR_IP" valid_ip
        elif confirm "Continue anyway?" n; then
            break
        else
            fail "NVR not reachable from the container"
        fi
    done

    phase "Installing SuperBridge"
    logonly "pct config:"; pct config "$CTID" | sed 's/^/    /' >&5
    write_answers "CONSOLE_IP=$NVR_IP" "NVR_SSH_USER=$NVR_USER" "NVR_SSH_PASSWORD=$NVR_PASS" \
                  "GATEWAY_IP=$GATEWAY_IP" "GATEWAY_MAC=$GATEWAY_MAC" "HA_URL=$HA_URL" "HA_TOKEN=$HA_TOKEN"
    local rc=0
    run_install --new || rc=$?
    case $rc in
        0)  RESULT="installed; health check passed" ;;
        11) RESULT="installed; not yet connected to Protect (check that $NVR_IP:7442 is reachable)" ;;
        10) fail "installed, but the health check failed (see above)" ;;
        *)  fail "install.sh exited $rc" ;;
    esac

    phase "Done"
    say "  Result        $RESULT"
    say "  Container     $CTID ($CT_HOSTNAME), IP $GATEWAY_IP"
    say "  Admin UI      http://$GATEWAY_IP:8099"
    say "  Next          In Protect > Devices, adopt \"USL Gateway\"."
    if ((ROOT_PW_GENERATED)); then
        # Terminal only (fd 3): the generated password never reaches the log.
        printf '  Root password %s   (shown once; console login, or pct enter %s)\n' "$CT_ROOT_PW" "$CTID" >&3
        logonly "root password shown on the terminal only"
    fi
    say "  Log           $LOG"
    network_notes
}

network_notes() {
    say ""
    say "Network: if your firewall sits between these, allow (from this container"
    say "unless noted):"
    say "  - to the NVR $NVR_IP: TCP 7442 and UDP 10001 always, TCP 22 when the Protect JS is (re-)read"
    say "  - from the NVR to this container: TCP 443, 8080, 8381, 8571 and UDP 10001 (same VLAN: nothing to do)"
    [[ -n ${HA_URL:-} ]] && say "  - to Home Assistant: $HA_URL"
    say "  - from Home Assistant's speakers to this container: TCP 8098 (virtual chime ringtones)"
    say "  - from Home Assistant's speakers to this container: TCP 8097 (virtual siren audio)"
    say "  - from your admin machine to this container: TCP 8099 (admin UI)"
    say "  - to the internet (optional): HTTPS to fw-update.ui.com, the sensor firmware catalogue"
    say ""
    say "Sensor firmware: SuperBridge names each image Protect pushes from a local copy"
    say "of Ubiquiti's firmware catalogue. When Protect offers a sensor update newer"
    say "than that copy, the sensor keeps its old version and Protect pushes the update"
    say "again every ~25 s. Either allow HTTPS to fw-update.ui.com from this container,"
    say "or re-run this script and choose Upgrade (same version is fine) whenever"
    say "Protect shows a sensor update: it refreshes the catalogue, through a"
    say "temporary install network if needed. Sensors already updated are fixed by it too."
    say "Apt updates also need internet; upgrades with new packages offer the"
    say "temporary install network again."
}

# ------------------------------------------------------------------ upgrade

do_upgrade() {
    local newlog="$LOG_DIR/$TS-$CTID.log"
    mv "$LOG" "$newlog"; LOG=$newlog
    phase "Upgrade CT $CTID on $TARGET_NODE"

    if [[ $TARGET_NODE != "$LOCAL_NODE" ]]; then
        ssh -o BatchMode=yes -o ConnectTimeout=5 "root@$TARGET_NODE" true 2>/dev/null \
            || { say "Cannot reach $TARGET_NODE over the cluster's root SSH. Run this script on $TARGET_NODE instead."; exit 1; }
    fi
    if [[ $(ct_status) != running ]]; then
        confirm "CT $CTID is stopped. Start it?" y || { say "Nothing changed."; exit 0; }
        run on_node pct start "$CTID"; sleep 5
    fi

    local installed legacy=0
    installed=$(ct_exec cat /opt/superbridge/VERSION 2>/dev/null || true)
    ct_exec test -f /etc/superbridge/superbridge.env || legacy=1
    ((legacy)) && installed=${installed:-legacy}
    say "  installed ${installed:-unknown} -> new $SB_VERSION$( ((legacy)) && echo '  (legacy install: identity will be migrated)')"
    if [[ $installed =~ ^[0-9] && $installed != "$SB_VERSION" &&
          $(printf '%s\n%s\n' "$installed" "$SB_VERSION" | sort -V | tail -1) == "$installed" ]]; then
        warn "this is a downgrade"
        confirm "Downgrade anyway?" n || { say "Nothing changed."; exit 0; }
    fi
    logonly "pct config:"; on_node pct config "$CTID" | sed 's/^/    /' >&5

    # Everything that needs an answer is asked before anything changes.
    push_bundle
    local migration_ok=""
    if ((legacy)); then
        say ""
        say "This container was built by hand. Its identity (what Protect adopted) will be"
        say "moved into /etc/superbridge/superbridge.env unchanged:"
        ct_exec bash /root/superbridge-bundle/deploy/install.sh --migrate-preview | sed 's/^/    /'
        confirm "Are these values right? Protect keeps the adoption only if they are" n \
            || { ct_exec rm -rf /root/superbridge-bundle; say "Nothing changed."; exit 0; }
        migration_ok=1
    fi

    local reextract=no console
    console=$(ct_exec sed -n 's/^CONSOLE_IP=//p' /etc/superbridge/superbridge.env 2>/dev/null || true)
    [[ -n $console ]] || console=$(ct_exec bash /root/superbridge-bundle/deploy/install.sh --migrate-preview 2>/dev/null |
        sed -n 's/^CONSOLE_IP=//p' || true)
    if ! ct_exec test -f /opt/superbridge/protect_js.json; then
        say "The Protect JavaScript has to be (re-)extracted from the NVR ($console)."
        reextract=yes
    elif confirm "Re-extract the Protect JavaScript from the NVR (after a Protect update)?" n; then
        reextract=yes
    fi
    NVR_USER=root; NVR_PASS=""
    if [[ $reextract == yes ]]; then
        ask NVR_USER "NVR SSH user" root
        ask_secret NVR_PASS nvr_ssh_password "NVR SSH password for $console"
    fi

    HA_URL=""; HA_TOKEN=""
    if confirm "Change the Home Assistant URL/token?" n; then
        ask HA_URL "Home Assistant URL" "" valid_url_opt
        [[ -n $HA_URL ]] && ask_secret HA_TOKEN ha_token "Home Assistant long-lived access token"
    fi

    # New dependencies need the internet; decide how before anything changes.
    local missing
    missing=$(ct_exec bash /root/superbridge-bundle/deploy/install.sh --missing-packages | tr '\n' ' ')
    FINAL_NET0=$(on_node pct config "$CTID" | sed -n 's/^net0: //p')
    if [[ -n ${missing// } ]]; then
        say ""
        say "This version needs packages not yet installed: $missing"
        need_internet plan
    fi

    # The firmware catalogue names the images Protect pushes to sensors; this
    # upgrade is how a Protect VLAN without internet gets a fresh one.
    local catalog=direct pick
    if ((USE_INSTALL_NET)); then
        catalog=hop   # same trip as the packages
    else
        say ""
        say "Checking fw-update.ui.com (sensor firmware catalogue)"
        while ! fus_ok; do
            say "  ✗ fw-update.ui.com:443 not reachable from the container"
            choose pick "Refresh the sensor firmware catalogue" \
                "via a temporary install network (gateway off Protect a minute or two)" \
                "retry (after fixing the firewall or DNS)" \
                "skip (Protect keeps re-pushing sensor updates newer than the catalogue)"
            case $pick in
                via*)  ask_install_net; catalog=hop; break ;;
                retry*) ;;
                *)     catalog=skip; break ;;
            esac
        done
        [[ $catalog == direct ]] && say "  ✓ reachable; install.sh refreshes the catalogue"
    fi
    if ((USE_INSTALL_NET)); then
        [[ $FINAL_NET0 == *hwaddr=* ]] || fail "cannot read net0 of CT $CTID to restore it afterwards"
        warn "the gateway drops off Protect while the container is on the install network (a minute or two)"
    fi

    phase "Backup"
    local snap
    snap="pre-superbridge-${SB_VERSION//[^a-zA-Z0-9]/_}-$(date +%Y%m%d%H%M)"
    if run on_node pct snapshot "$CTID" "$snap" --description "before SuperBridge $SB_VERSION upgrade"; then
        SNAPSHOT=$snap
        say "  snapshot $SNAPSHOT"
    else
        warn "snapshot not possible on this container's storage"
        confirm "Back up /opt/superbridge inside the container instead and continue?" y || { say "Nothing changed."; exit 0; }
        BACKUP_TGZ="/opt/superbridge/backups/$TS.tar.gz"
        run ct_exec bash -c "mkdir -p /opt/superbridge/backups && tar -czf '$BACKUP_TGZ' -C / \
            --exclude=opt/superbridge/captures --exclude=opt/superbridge/backups \
            opt/superbridge \$(cd / && ls -d etc/superbridge etc/default/superbridge-announce etc/systemd/system/superbridge-*.service 2>/dev/null)"
        say "  backup $BACKUP_TGZ"
    fi

    if ((USE_INSTALL_NET)); then
        phase "Install network"
        to_install_net
    fi
    if [[ -n ${missing// } ]]; then
        phase "Installing packages"
        ((USE_INSTALL_NET)) && need_internet now
        run_install --packages keep || fail "package install failed (see above)"
    fi
    if [[ $catalog == hop ]]; then
        phase "Firmware catalogue"
        refresh_catalog_here
    fi
    if ((ON_INSTALL_NET)); then
        phase "Back to the Protect network"
        to_final_net
    fi

    phase "Installing SuperBridge $SB_VERSION"
    write_answers "NVR_SSH_USER=$NVR_USER" "NVR_SSH_PASSWORD=$NVR_PASS" "REEXTRACT=$reextract" \
                  "MIGRATION_CONFIRMED=$migration_ok" "HA_URL=$HA_URL" "HA_TOKEN=$HA_TOKEN"
    local rc=0
    run_install --upgrade || rc=$?
    if ((rc != 0)); then
        if ((rc == 10)); then fail "upgraded, but the health check failed (see above)"; fi
        fail "install.sh exited $rc"
    fi

    phase "Cleanup"
    local leftovers
    leftovers=$(ct_exec bash -c 'cd /opt/superbridge && ls -d bak *.bak-* 2>/dev/null | wc -l' || echo 0)
    if ((leftovers > 0)) && confirm "Remove $leftovers hand-deploy leftover(s) (bak/, *.bak-*) from /opt/superbridge?" n; then
        run ct_exec bash -c 'cd /opt/superbridge && rm -rf bak ./*.bak-*'
    fi
    if ((legacy)) && ct_exec test -f /etc/default/superbridge-announce; then
        say "  /etc/default/superbridge-announce is no longer used (kept for reference)."
    fi

    phase "Done"
    say "  Result        upgraded to $SB_VERSION; health check passed"
    [[ -n $SNAPSHOT ]] && say "  Snapshot      $SNAPSHOT (delete when happy: pct delsnapshot $CTID $SNAPSHOT)"
    [[ -n $BACKUP_TGZ ]] && say "  Backup        $BACKUP_TGZ inside the container"
    say "  Log           $LOG"
    NVR_IP=$console network_notes
}

# ------------------------------------------------------------------ main

preflight
scan
menu
if [[ $MODE == new ]]; then do_new; else do_upgrade; fi
