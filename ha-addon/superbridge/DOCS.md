# SuperBridge add-on

SuperBridge is a virtual UniFi SuperLink Gateway. UniFi Protect adopts it and
sees your Home Assistant entities as SuperLink sensors, sirens and a chime.

## Install

1. Settings → Add-ons → Add-on Store → ⋮ → **Repositories**, and add
   `https://github.com/mpreissner/superbridge#main`. `#main` follows
   releases; without it you get the development branch.
2. Install **SuperBridge** from the store. It pulls a prebuilt image for
   amd64 or aarch64.
3. Fill in the options:
   - `console_ip`: the IP address of your Protect console.
   - `nvr_ssh_user` and `nvr_ssh_password`: SSH login for the console. On
     first start, SuperBridge copies the parts of Protect's code it needs for
     the handshake from your console. It never ships them. It logs in again
     only when Protect updates.
4. Start the add-on and open **SuperBridge** from the sidebar.
5. Map entities to devices, then adopt the **USL Gateway** and the chime in
   Protect.

The HA connection is set up for you through the Supervisor, so there is no
URL or token to enter.

## Update

New releases show up in the add-on store; press **Update**. The gateway
identity, mappings and state are kept.

## Unreleased code

To test code that isn't released yet, assemble a local add-on that builds on
the HA machine (a few minutes). From the **Terminal & SSH** add-on:

```sh
git clone https://github.com/mpreissner/superbridge.git
superbridge/ha-addon/build.sh /addons/superbridge
```

Then ⋮ → **Check for updates** and install it from *Local add-ons*. It is a
separate add-on with its own data and identity, and it uses the same ports, so
remove the store add-on's devices from Protect and stop it first.

## Uninstall

Remove the gateway and the chime in Protect first, while the add-on still
runs, then uninstall it. Uninstalling deletes the add-on's data, so a later
install is a new gateway that has to be adopted again.

## Why it needs host networking and NET_ADMIN

Protect reaches a SuperLink gateway on fixed ports (443, 8381, 8571, 8080 for
the chime, UDP 10001 for discovery), at the gateway's own IP. The HA host may
already use some of these, for example 443 for a reverse proxy.

So SuperBridge listens on offset ports and adds a `SUPERBRIDGE` chain to the
host's `nat` table. It redirects traffic **from the console's IP only** to the
offset ports. Every other device still reaches whatever owns 443 and the
other ports on the host. `NET_ADMIN` is what lets the add-on add that chain.
The chain is removed when the add-on stops, and checked every minute while it
runs, in case something else on the host rewrites the firewall.

## Ports

| Protect uses | Add-on listens on (option) | Used by |
|---|---|---|
| TCP 443 | 20443 (`https_port`) | console, during adoption |
| TCP 8381 | 28381 (`ws_listener_port`) | console |
| TCP 8571 | 28571 (`lora_port`) | console |
| TCP 8080 | 28080 (`chime_api_port`) | console, chime adoption |
| UDP 10001 | 30001 (`discovery_port`) | console, discovery |
| — | 18097 (`siren_audio_port`) | your speakers, siren sounds |
| — | 18098 (`chime_ringtone_port`) | your speakers, ringtones |
| — | 127.0.0.1:28572 (`control_port`) | internal |
| — | 18099 | the sidebar (ingress) |

Change a listen port only if something else on the host already uses it. The
add-on logs which port is taken.

**Music Assistant** binds 8095 and 8097, so the speaker ports default to
18097 and 18098. Your speakers fetch siren sounds and ringtones from these
ports on the HA host's IP.

**Firewall between VLANs.** If the console and the HA host are on different
networks, allow the console to reach the HA host on TCP 443, 8381, 8571 and
8080 and UDP 10001. Use the ports Protect uses, not the add-on's listen ports:
your router sees the packets before the HA host redirects them. If a rule
allows only 8123, Protect never finds the gateway. Speakers on another network
also need to reach the HA host on the two speaker ports. The HA host also
connects out to the console, on TCP 7442 and others, so allow that direction
too if you restrict it.

## Known limits

- The gateway gets a random MAC address, so it does not share the HA host's
  MAC in UniFi Network. It keeps that MAC for as long as the add-on's data is
  kept. Uninstalling the add-on deletes its data: Protect then sees a new
  gateway, and the devices have to be adopted again.
- The console must reach the HA host directly. The redirect matches the
  console's IP, so NAT between them breaks it.
- The admin UI only answers through the sidebar. Port 18099 refuses other
  clients.
- Protect updates can break SuperBridge until it is updated.

## Trademarks

UniFi, UniFi Protect, SuperLink and Ubiquiti are trademarks of Ubiquiti Inc.
SuperBridge is an independent project, not affiliated with, endorsed by or
sponsored by Ubiquiti. It contains no Ubiquiti code or firmware.
