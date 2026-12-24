# SuperBridge

A virtual UniFi SuperLink Gateway that UniFi Protect can adopt, presenting
Home Assistant entities as SuperLink sensors and sirens.

Status: research. Nothing here has been verified against gateway hardware.

- [Protocol notes](docs/protocol.md)
- [Gateway capture runbook](docs/runbooks/gateway-capture.md): run it **before** plugging in a new gateway
- `tools/discovery_probe.py`: UniFi discovery probe (Python standard library only)

## Plan

1. Spike: fake gateway discovered and adopted, one fake entry sensor opens and closes in Protect.
2. Core bridge plus Home Assistant: entry and leak sensors.
3. Web UI, packaging (Docker, LXC, HA add-on), more sensor types.
4. Sirens, then chimes.

## Loop prevention

Never offer `unifiprotect` platform entities as sources, and disable Home
Assistant's Protect-integration copy of each SuperBridge sensor.
