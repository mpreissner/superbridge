# SuperBridge

A virtual UniFi SuperLink Gateway that UniFi Protect can adopt, presenting
Home Assistant entities as SuperLink sensors and sirens.

Status: research. Nothing here has been verified against gateway hardware.

- [Protocol notes](docs/protocol.md)
- [Gateway capture runbook](docs/runbooks/gateway-capture.md): run it **before** plugging in a new gateway
- `tools/discovery_probe.py`: UniFi discovery probe (Python standard library only)

## Services

`src/*.py` is copied to `/opt/superbridge/`, and `deploy/*.service` to
`/etc/systemd/system/`:

| Unit | Runs | Role |
|---|---|---|
| `superbridge-discovery` | `discovery_responder.py` | UniFi discovery replies (UDP 10001) |
| `superbridge-https` | `https_responder.py 443` | device HTTPS API used during adoption |
| `superbridge-ws` | `ws_client.py` | persistent link to Protect (7442) |
| `superbridge-lora` | `lora_gateway.py` | ucp4 LoRa bridge server (8571), HA-linked sensors, control API on 127.0.0.1:8572 |
| `superbridge-admin` | `admin_server.py` | admin web UI: HA entities to SuperBridge devices |

## Plan

1. Spike: fake gateway discovered and adopted, one fake entry sensor opens and closes in Protect.
2. Core bridge plus Home Assistant: entry and leak sensors.
3. Web UI, packaging (Docker, LXC, HA add-on), more sensor types.
4. Sirens, then chimes.

## Loop prevention

Never offer `unifiprotect` platform entities as sources, and disable Home
Assistant's Protect-integration copy of each SuperBridge sensor.
