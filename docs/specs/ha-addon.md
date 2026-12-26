# Spec: Home Assistant add-on

Status: draft · Target branch: `feature/ha-addon` → `dev`

## Goal

Let a Home Assistant OS or Supervised user install SuperBridge from an add-on
repository with no Docker host or LXC of their own. It should work on a typical
HA box that already runs other add-ons, without taking over ports those add-ons
use.

- **Same image and code as the Docker install.** The add-on is a thin layer:
  options, Supervisor token, ingress and port redirection.
- **No Ubiquiti code in the image**, the same rule as everywhere else. The
  Protect JS is still pulled from the user's console into `/data` at first start.

## The networking problem

The Supervisor offers an add-on two kinds of networking: the host's network, or
its internal bridge (`172.30.32.0/23`) with Docker port mapping. There is no
macvlan, so the add-on shares the HA host's IP. Protect and the HA speakers
connect to fixed ports on that IP:

| Port | Proto | Who connects | Can it move? |
|---|---|---|---|
| 443 | TCP | console | no, Protect's choice |
| 8381 | TCP | console | no |
| 8571 | TCP | console | no |
| 8080 | TCP | console | no |
| 10001 | UDP | console | no |
| 8097 | TCP | HA speakers | yes: we hand them the URL |
| 8098 | TCP | HA speakers | yes: we hand them the URL |
| 8099 | TCP | user | yes: replaced by ingress |
| 127.0.0.1:8572 | TCP | internal | yes |

Add-ons that people really run bind some of these ports: the NGINX SSL proxy
takes 443, the UniFi Network application takes 8080 and 10001, and Music
Assistant's stream server takes 8097.

### Source-based redirect

Only the console ever connects to the five fixed ports. So the add-on doesn't
need those ports to itself; it only needs the **console's** connections to them.

- SuperBridge listens on offset ports (default +20000: 20443, 28381, 28571,
  28080 and UDP 30001).
- Rules in the host's `nat` table send traffic from the console to those
  offset ports, for example:
  `-s <console> -p tcp --dport 443 -j REDIRECT --to-ports 20443`.
- Everyone else's traffic to 443, 8080 or 10001 still reaches whatever owns
  that port on the host.
- Replies leave through conntrack with the original port as the source, so
  Protect sees 443, 8080 and so on.
- Our own outbound traffic (the WS to the console's 7442, the unicast discovery
  announcements) needs no rule.

The two speaker ports don't fit this approach, because their sources are the
speakers, which could be any address. They're configurable instead: in the
add-on they default to 18097 and 18098, clear of Music Assistant. Ingress
replaces the admin port.

### Why host networking and not the bridge

Bridge networking plus NAT is the same idea, but the rules have to live in the
**host's** network namespace. A bridge-mode add-on can't touch that: its
`NET_ADMIN` capability only reaches its own namespace. The Supervisor's
`ports:` mapping is plain DNAT from every source, and a collision stops the
add-on from starting. HA OS doesn't support rules a user adds by hand either:
they need the debug SSH on 22222, and they are lost at reboot.

So the add-on that installs the rules has to be on the host network with
`NET_ADMIN`. Once it is, the bridge adds nothing: the services can bind the
offset ports on the host directly. The host network also hands us the
console's discovery broadcasts and the real host IP to advertise, without
asking the Supervisor API for it.

**Decision:** `host_network: true`, `privileged: [NET_ADMIN]`, offset listen
ports plus REDIRECT rules from the console's address.

### Rule lifecycle

- The rules go in our own chain, `SUPERBRIDGE`, reached by one jump from
  `nat PREROUTING`. That makes them easy to find, replace and remove, and
  keeps them away from Docker's and the Supervisor's rules.
- **At start:** create or flush the chain, add the rules, make sure the jump
  exists.
- **While running:** the launcher checks the jump and the rules every 60 s and
  puts back anything a Docker or Supervisor network reset removed.
- **At stop** (SIGTERM through tini): flush and delete the chain and the jump.
  If the add-on is killed instead, the leftover rules redirect into closed
  ports. Only console traffic is affected, and the next start replaces them.
- **Gateway switch off:** the rules for 443, 8381 and 8571 are dropped. The
  chime's 8080 rule and the 10001 rule stay.
- **iptables backend:** the image ships both `iptables-nft` and
  `iptables-legacy`. At start it uses the one in which Docker's `DOCKER` nat
  chain is visible, and logs which.
- **Console IP:** a single address, the existing `CONSOLE_IP`. If it changes
  in the options, a restart rewrites the rules.
- **Jump position:** the jump is inserted first in `nat PREROUTING`, ahead of
  Docker's `addrtype LOCAL -j DOCKER` jump.

### Discovery replies under the redirect

A REDIRECTed broadcast leaves a conntrack entry `console:X -> <broadcast>:10001`.
A reply sent from the 30001 socket matches that entry in reverse and gets its
source rewritten to the broadcast address. The console then drops it as a
martian. The feasibility test showed this: the reply arrived from
`<subnet>.255:10001`, and a query to 255.255.255.255 got nothing back.

Protect accepts a discovery reply from any source (the cross-VLAN announcer
already depends on this). So with `PORT_REDIRECT=1`, the discovery responder
sends every reply and every announce from a second, unbound UDP socket, which
gets an ephemeral source port and no conntrack match. Tested: replies to
unicast, subnet broadcast and 255.255.255.255 queries all came back to the
sender from `<ha-ip>:<ephemeral>`. The announcer needs this too, because it
sends to Protect's discovery socket, the same socket that sends the
broadcasts.

### Identity

- `GATEWAY_IP` is the HA host's IP towards the console. That's the existing
  default.
- **`GATEWAY_MAC`:** in the add-on, a random locally administered MAC like
  `CHIME_MAC` (`02:53:c1:…`), not the host NIC's. Otherwise UniFi Network sees
  a Protect device with the same MAC as the HA host, a client it already
  knows. The chime already runs with a payload MAC that differs from the L2
  MAC on the same subnet, and Protect accepts it. The feasibility test checks
  the same for the gateway.

### Collisions this doesn't solve

- **Anything already bound to an offset port.** The startup port check names
  it, and every offset port is an option.
- **The console itself using one of the five ports on the HA host** for
  something else. Nothing in Protect does that today. If anything ever does,
  the rule would capture it.
- **A second SuperBridge on the same host.** Not supported.

## Code changes

### Shared (Docker, LXC and add-on)

- **Listen ports from env:** `HTTPS_PORT`, `WS_LISTENER_PORT`, `LORA_PORT`,
  `CHIME_API_PORT`, `DISCOVERY_PORT`, `SIREN_AUDIO_PORT`,
  `CHIME_RINGTONE_PORT`, `CONTROL_PORT` and `ADMIN_PORT`. The defaults are
  today's numbers, so the LXC and Docker installs don't change.
- **Advertised port vs listen port:** what we tell Protect, such as
  `LORA_BRIDGE_PORT` in `ws_client.py`, stays the fixed public port. Only the
  bind changes. Speaker URLs use the configured speaker ports.
- **`launcher.py`, `healthcheck.py` and the port check** read the same
  variables.
- **New `src/port_redirect.py`:**
  - `apply()`, `remove()` and `check()` for the `SUPERBRIDGE` chain.
  - Driven by `PORT_REDIRECT=1`, which is set only by the add-on.
  - The launcher calls `apply()` at start, `check()` every 60 s and `remove()`
    at shutdown.
  - It is gateway-aware (see Rule lifecycle).
- **Admin ingress:**
  - Honor `X-Ingress-Path`: prefix the 13 absolute links, form actions and
    redirects with it.
  - Without the header, nothing changes.

### Add-on

New directory `ha-addon/`, which doubles as an add-on repository:

- **`repository.yaml`:** at the repo root, so the add-on can be added by repo
  URL later.
- **`ha-addon/superbridge/config.yaml`:**
  - `host_network: true`, `privileged: [NET_ADMIN]`, `init: false` (tini is
    already PID 1).
  - `homeassistant_api: true`, `ingress: true` with `ingress_port` set to the
    admin port, `panel_icon`.
  - `arch: [amd64, aarch64]`.
  - **Options:** `console_ip`, `nvr_ssh_user`, `nvr_ssh_password` (type
    `password`), the offset listen ports and the speaker ports, with the
    defaults above.
- **`build.yaml` / `Dockerfile`:** built on the user's machine from the shared
  Dockerfile until images are published (no GHCR until the repo is public).
  Adds `iptables` and `jq`.
- **`entrypoint.sh` add-on branch:**
  - When `/data/options.json` exists, export the options as the env variables
    above.
  - Set `PORT_REDIRECT=1`.
  - Generate a random `GATEWAY_MAC` on first start.
  - Write `ha_config.json` with `base_url=http://supervisor/core` and the
    `SUPERVISOR_TOKEN`, so the HA connection needs no setup. The Settings page
    shows it as managed by the Supervisor.
- **`DOCS.md`:**
  - Install steps.
  - What the redirect does and why it needs `NET_ADMIN`.
  - The port table.
  - The speaker port options, for Music Assistant users.
  - Known limits.

The HA websocket lookup in `admin_server.py` goes through
`ws://supervisor/core/websocket` with the same token. Check that the existing
code builds the websocket URL from `base_url` (it does for REST).

## Out of scope (v1)

- Published images and the public add-on repository URL. Both wait until the
  repo is public.
- armv7.
- Moving an existing LXC or Docker install into the add-on. Possible later,
  by copying the identity and devices.
- More than one console address.

## Feasibility test (before the code)

A throwaway HA OS VM on the dev Proxmox node, on the console's VLAN. The image
is hand-built as a local add-on, with only the redirect script and
stock ports, before any port-env refactor.

**Result (HA OS 18.4, Supervisor "apps" naming): passed, with one fix.**
- Local add-ons go in `/mnt/data/supervisor/apps/local/<slug>` on the host.
  The old `addons/local` is no longer scanned. The CLI is `ha apps …`.
  Options and boot are set through the Supervisor API
  (`POST /addons/<slug>/options`).
- iptables on HA OS is the nft backend (`iptables v1.8.11 (nf_tables)`). A
  host-network add-on with `NET_ADMIN` created the chain and the jump.
- The real console wasn't reachable over SSH, so a dev container on the
  console's VLAN stood in as `console_ip`. TCP 443 and 8080 and UDP 10001 from
  the stand-in reached the offset listeners, and the unicast UDP reply came
  back from source port 10001. The same requests from another host reached
  the stand-in host-owner listeners on 443, 8080 and 10001. Broadcasts from
  the real console and router still went to the host owner.
- Broadcast replies needed the second socket (see Discovery replies under
  the redirect).
- Music Assistant binds TCP 8095 and 8097 on the host, so the siren audio
  port must move in the add-on (18097).
- **Restarts:** the rules stayed through a Music Assistant restart, a
  Supervisor restart and a Core restart. After a VM reboot the add-on (boot:
  auto) put them back. Restarting Docker by hand stops every add-on (SIGTERM,
  which removes the rules), and they stay down until the next reboot. HA OS
  doesn't do that in normal operation.
- **Clean stop:** `ha apps stop` removed the chain and the jump.

1. **iptables backend:** which one Docker uses on HA OS. Can a host-network
   add-on with `NET_ADMIN` add a `nat PREROUTING` jump, and does it survive
   for at least one hour?
2. **Redirect works:** `nc -l` on 20443 inside the add-on.
   `curl -k https://<ha>:443` from the console (over SSH) lands in the add-on.
   The same request from a laptop gets the host's 443 owner. Install the NGINX
   SSL proxy add-on to have a real one.
3. **UDP 10001 redirect:** run the discovery responder on 30001. The console's
   broadcast discovery must get our reply with source port 10001, while a
   listener on 10001 (UniFi Network add-on, or a stand-in) still gets
   non-console traffic.
4. **Reset survival:** restart the Supervisor, restart Docker (reboot), and
   restart another add-on. Do the rules stay, or does the 60 s check have to
   put them back?
5. **Clean stop:** stop the add-on and check that the chain and jump are gone.

If all of 1–5 pass, implement. If the nat rules can't be made to stick on HA
OS, fall back to the earlier plan: plain host networking with stock ports,
labelled as not for hosts running a 443 proxy or UniFi Network.

## Test plan (after implementation)

Same HA OS VM, with the NGINX SSL proxy and Music Assistant installed so the
collisions are real.

1. **Install:** fill in the options and start. First start pulls the JS, the
   port check passes, the rules are logged and all services are up.
2. **Ingress:** the admin UI opens from the HA sidebar, every link and form
   works, and the HA connection is preset.
3. **Adopt the gateway** (with its random MAC):
   - A mapped HA sensor reports.
   - A firmware update completes.
   - The siren plays on a speaker through port 18097 and stops.
4. **Chime:** enable it and adopt it. The test tone and a doorbell ring play
   on a speaker through port 18098.
5. **Other add-ons still work:** NGINX still serves 443 to clients other than
   the console, and Music Assistant streams.
6. **Gateway switch:** disabling it drops the gateway rules and the gateway
   goes offline. The chime keeps working. Re-enabling restores both.
7. **Restarts:**
   - Restart the add-on and reboot the VM: same identity, still adopted, rules
     back.
   - Stop the add-on: the rules are gone.
8. **Regression:** Docker (macvlan) and LXC upgrades on the dev installs, with
   stock ports and no `PORT_REDIRECT`.
