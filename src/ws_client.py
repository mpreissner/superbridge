#!/usr/bin/env python3
"""Outbound avclient/"secure_transfer" WS client for the NVR's control port (7442).

Rewritten to match keystone-src/src/keystone/aiport.py (the LinkStation/AI-Port
family client), NOT control.py (the Bridge-family/"ucp4" client we were
mistakenly speaking before). service.js's createDsProxyClientVerifier
dispatches on Sec-WebSocket-Protocol:

  - "ucp4"/"updates"      -> verifyUcpClientHttp   (Bridge-family; x-ident/x-type/...
                              headers; findByMac(BRIDGE, mac) never auto-creates ->
                              permanent "Device not found for mac ... and type bridge")
  - "secure_transfer"     -> verifyLinkStationClient (LinkStation family, which is
                              what UP-SuperLink-US actually is; camera-mac/camera-model/...
                              headers; findByMac(LINKSTATION, mac) || createRecord(...) ->
                              self-provisions on first connect)

So this client now:
  - Connects to wss://{host}:{port}/camera/1.0/ws with
    Sec-WebSocket-Protocol: secure_transfer.
  - Sends camera-mac, camera-model (sysid), camera-ip, camera-firmware,
    adopted, device-id, x-guid headers (no x-ident/x-type/x-sysid/x-token).
  - Appends ?token=<token> to the URL (not a header) while unadopted.
  - Speaks plain JSON text frames (opcode 0x1), not UCP4 binary record pairs:
    {from, to, responseExpected, functionName, payload, messageId,
     inResponseTo, timeStamp}.
  - Sends ubnt_avclient_hello as the very first message, then
    ubnt_avclient_timeSync every 30s, and replies to incoming RPCs
    (ubnt_avclient_paramAgreement, factoryReset, GetStreamList, etc.)
    per aiport.py's _dispatch_rpc.
"""
import socket, ssl, sys, datetime, struct, json, time, os, secrets, base64, zlib, subprocess

import sb_config

MAC = sb_config.env("GATEWAY_MAC")
MODEL = "UP-SuperLink-US"
SYSID = "0xae90"
ADVERTISE_IP = sb_config.env("GATEWAY_IP")

# Probe step: advertise a nonzero lorabrd port so resolveLinkStationFeatureFlags
# (service.js module 983266: hasLoraBridge = loraServicePort>0) has a reason to
# treat us as LoRa-bridge-capable and, per getLoraBridgePks/activeIotControllerLinkStationId
# logic, maybe dial in to us on that port. Using the real bridge's documented
# listen port (8571) as the value, since that's the port number Protect would
# need to connect to if it treats this field as "where the bridge server is".
LORA_BRIDGE_PORT = 8571

# Reported from first launch, like Keystone pins aiport.firmware_version high enough
# that Protect never issues an UpdateFirmwareRequest on adoption. We do NOT self-patch
# to whatever version Protect pushes later (see UpdateFirmwareRequest handling below) -
# only bump this once we've actually audited that version's RPC/field surface in
# service.js and updated dispatch_rpc/the payload builders to match it.
FIRMWARE_VERSION = "1.23.0.0"
# Stable per-device id and GUID, like Keystone's store.state["device_id"] / AIPORT_GUID.
DEVICE_ID, GUID = sb_config.identity("WS")

# Persisted adopted/token state, mirroring Keystone's store.state["adopted"] /
# store.state["management"]["token"] (aiport.py _run_loop / dispatch_rpc paramAgreement
# handler): adopted survives process restarts, and the one-time adoption token is
# consumed (popped) the moment Protect confirms adoption via paramAgreement.
STATE_FILE = "/opt/superbridge/state.json"


def _load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"adopted": False, "token": None}


def _save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


_AIPORT_INITIAL_BACKOFF_S = 1.0
_AIPORT_MAX_BACKOFF_S = 30.0
_AIPORT_STABLE_SECONDS = 10.0


def log(msg):
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    print(f"{ts} {msg}", flush=True)


def now_ms():
    return int(time.time() * 1000)


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{datetime.datetime.now(datetime.timezone.utc).microsecond // 1000:03d}Z"


def encode_ws_frame(opcode, payload, mask=True):
    b0 = 0x80 | opcode
    out = bytes([b0])
    plen = len(payload)
    mbit = 0x80 if mask else 0x00
    if plen < 126:
        out += bytes([mbit | plen])
    elif plen < 65536:
        out += bytes([mbit | 126]) + struct.pack(">H", plen)
    else:
        out += bytes([mbit | 127]) + struct.pack(">Q", plen)
    if mask:
        mask_key = os.urandom(4)
        out += mask_key
        payload = bytes(payload[i] ^ mask_key[i % 4] for i in range(len(payload)))
    return out + payload


def decode_frame(buf):
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    fin = (b0 & 0x80) != 0
    opcode = b0 & 0x0F
    masked = (b1 & 0x80) != 0
    plen = b1 & 0x7F
    idx = 2
    if plen == 126:
        if len(buf) < idx + 2:
            return None
        plen = struct.unpack(">H", buf[idx:idx + 2])[0]
        idx += 2
    elif plen == 127:
        if len(buf) < idx + 8:
            return None
        plen = struct.unpack(">Q", buf[idx:idx + 8])[0]
        idx += 8
    mask_key = None
    if masked:
        if len(buf) < idx + 4:
            return None
        mask_key = buf[idx:idx + 4]
        idx += 4
    if len(buf) < idx + plen:
        return None
    payload = buf[idx:idx + plen]
    if masked:
        payload = bytes(payload[i] ^ mask_key[i % 4] for i in range(len(payload)))
    return fin, opcode, payload, idx + plen


def recv_until_headers(conn):
    buf = b""
    conn.settimeout(10)
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf


_STARTED_AT = time.monotonic()
_UP_SINCE_MS = now_ms()


def hello_payload(controller_host):
    uptime = max(1, int(time.monotonic() - _STARTED_AT))
    return {
        "adoptionCode": None,
        "connectionHost": controller_host,
        "connectionSecurePort": 7442,
        "fwVersion": FIRMWARE_VERSION,
        "hwrev": 1,
        "idleTime": 0,
        "ip": ADVERTISE_IP,
        "mac": MAC,
        "model": MODEL,
        "name": "SuperBridge",
        "protocolVersion": 67,
        "rebootTimeoutSec": 30,
        "semver": FIRMWARE_VERSION,
        "totalLoad": 0.1,
        "upgradeTimeoutSec": 150,
        "uptime": uptime,
        "upSince": _UP_SINCE_MS - uptime * 1000,
        "features": features_payload(),
        # Probe step: LinkStationReportedPortsSchema (service.js module 983266) is
        # {blebrd, lorabrd, tbrbrd, iotctrld}, additionalProperties:true, parsed by
        # the "linkStationHelloPorts" ajv validator alongside "linkStationHelloFeatures".
        # Not yet confirmed whether Protect reads this from hello's top level or from
        # a nested features sub-object - sending at top level first since that's where
        # the rest of our device-identity fields (mac/model/fwVersion/...) already live.
        "ports": {
            "blebrd": 0,
            "lorabrd": LORA_BRIDGE_PORT,
            "tbrbrd": 0,
            "iotctrld": 0,
        },
    }


def features_payload():
    # Minimal, honest feature set for a non-camera LinkStation/SuperLink gateway.
    # bluetooth/lora/lte added per LinkStationReportedFeaturesSchema (service.js
    # module 983266, additionalProperties:true so this is safe to merge into the
    # existing camera-style feature object rather than needing a separate blob).
    return {
        "bluetooth": False,
        "lora": True,
        "lte": False,
        "smartDetect": [],
        "motionDetect": [],
        "smartDetectZones": False,
        "smartDetectLines": False,
        "smartDetectLoiterZones": False,
        "excludeZone": {"maxZones": 0, "rectangleOnly": False},
        "squareEventThumbnail": False,
        "fullHdSnapshot": False,
        "supportAccessLPOnly": False,
        "audio": [],
        "audioCodecs": [],
        "audioStyle": [],
        "videoCodecs": [],
        "videoMode": [],
        "videoModeMaxFps": [],
        "mic": False,
        "speaker": False,
        "ledIR": False,
        "truedaynight": False,
        "streamEncryptable": False,
        "edgeRecording": False,
        "packageCamera": False,
        "privacyMasks": {"maxMasks": 0},
    }


def connect_and_handshake(host, port, state, mac=MAC):
    """Runs one connection to completion (until the peer closes or recv() errors).
    Returns when the socket drops; the caller (run_forever) decides whether/when
    to redial, per Keystone's _run_loop backoff. `state` is the shared
    {"adopted": bool, "token": str|None} dict (mutated/persisted on adoption)."""
    adopted = bool(state.get("adopted"))
    token = state.get("token")
    log(f"=== dialing {host}:{port} as secure_transfer client (mac={mac}, adopted={adopted}, token={token}) ===")
    raw = socket.create_connection((host, port), timeout=10)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain("/opt/superbridge/cert.pem", "/opt/superbridge/key.pem")
    conn = ctx.wrap_socket(raw, server_hostname=host)
    log(f"  TLS OK: {conn.version()}")

    ws_key = base64.b64encode(os.urandom(16)).decode()

    path = "/camera/1.0/ws"
    if token and not adopted:
        path += f"?token={token}"

    headers = {
        "camera-mac": mac,
        "camera-model": SYSID,
        "camera-ip": ADVERTISE_IP,
        "camera-firmware": FIRMWARE_VERSION,
        "adopted": "true" if adopted else "false",
        "device-id": DEVICE_ID,
        "x-guid": GUID,
    }

    req_lines = [
        f"GET {path} HTTP/1.1",
        f"Host: {host}:{port}",
        f"Connection: Upgrade",
        f"Upgrade: websocket",
        f"Sec-WebSocket-Version: 13",
        f"Sec-WebSocket-Key: {ws_key}",
        f"Sec-WebSocket-Protocol: secure_transfer",
    ]
    for k, v in headers.items():
        req_lines.append(f"{k}: {v}")
    req = "\r\n".join(req_lines) + "\r\n\r\n"
    conn.sendall(req.encode())
    resp = recv_until_headers(conn)
    log(f"  upgrade response: {resp[:600]!r}")
    if b"101" not in resp.split(b"\r\n", 1)[0]:
        log("  upgrade failed, closing")
        conn.close()
        return

    buf = b""
    conn.settimeout(5)
    msg_id_counter = [0]
    pending_time_sync = {}
    clock_offset_ms = [0]

    def next_msg_id():
        msg_id_counter[0] += 1
        return msg_id_counter[0]

    def send_msg(function_name, payload, response_expected=False, in_response_to=0):
        mid = next_msg_id()
        frame = {
            "from": "ubnt_avclient",
            "to": "UniFiVideo",
            "responseExpected": response_expected,
            "functionName": function_name,
            "payload": payload if payload is not None else {},
            "messageId": mid,
            "inResponseTo": in_response_to,
            "timeStamp": now_iso(),
        }
        raw_bytes = json.dumps(frame, separators=(",", ":")).encode("utf-8")
        conn.sendall(encode_ws_frame(0x1, raw_bytes))
        log(f"  sent {function_name} msgId={mid} inResponseTo={in_response_to} payload={json.dumps(payload)[:300]}")
        return mid

    def dispatch_rpc(fn, payload):
        if fn == "ubnt_avclient_paramAgreement":
            if not state.get("adopted"):
                state["adopted"] = True
                state["token"] = None  # consume the one-time token, like Keystone pops management.token
                _save_state(state)
                log("  *** paramAgreement received -> adoption confirmed by Protect, persisted adopted=true ***")
            return {"authToken": secrets.token_hex(16), "features": features_payload()}
        if fn in ("ResetToDefaults", "factoryReset"):
            # Protect's "Remove" sends ResetToDefaults (captured live, payload {})
            # and logs "Factory resetting". Do a real reset: forget the adoption
            # so discovery advertises adoptable again (it reads state.json) and we
            # stop redialling this controller, then restart our services so no
            # in-memory session survives. A fresh /manage token re-adopts us.
            # Kept: ha_config.json / entity_map.json (SuperBridge's own HA
            # integration config, not Protect state).
            state["adopted"] = False
            state["token"] = None
            _save_state(state)
            log(f"  *** {fn} received -> factory reset: state cleared, restarting services in 1s ***")
            subprocess.Popen(
                ["sh", "-c", "sleep 1 && systemctl restart superbridge-lora.service superbridge-ws.service"],
                start_new_session=True,
            )
            return {"status": "ok"}
        if fn == "Reboot":
            # Protect's UI "Restart" command (captured live: functionName='Reboot',
            # empty payload, responseExpected). Ack first, then actually restart:
            # spawn a detached process that restarts our systemd unit a moment after
            # this reply goes out on the wire, so the ack isn't lost when we die.
            # Restart=always + the persisted state.json prove the daemon comes back
            # up and reconnects still adopted, same as a real device rebooting.
            log("  *** Reboot received -> restarting superbridge-ws.service in 1s ***")
            subprocess.Popen(
                ["sh", "-c", "sleep 1 && systemctl restart superbridge-ws.service"],
                start_new_session=True,
            )
            return {"status": "ok"}
        if fn == "GetStreamList":
            return {"list": []}
        if fn == "GetRequest":
            return payload
        if fn == "UpdateFirmwareRequest":
            # Decline rather than self-patch: we only claim a firmware version once
            # we've audited that version's RPC/field surface in service.js, so we
            # never risk Protect assuming a capability we don't actually implement.
            # Mirrors Keystone's own error convention ({"status":"error","description":...}).
            log("  *** declining UpdateFirmwareRequest -> container update required, not applying real firmware ***")
            return {"status": "error", "description": "update not supported by this container build"}
        return {"status": "ok"}

    # Hello first, per aiport.py's _connect_once.
    send_msg("ubnt_avclient_hello", hello_payload(host), response_expected=True)
    last_time_sync = time.monotonic()
    send_msg("ubnt_avclient_timeSync", {}, response_expected=True)
    pending_time_sync[msg_id_counter[0]] = now_ms()

    try:
        while True:
            if time.monotonic() - last_time_sync >= 30:
                last_time_sync = time.monotonic()
                t0 = now_ms()
                mid = send_msg("ubnt_avclient_timeSync", {}, response_expected=True)
                pending_time_sync[mid] = t0

            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                continue
            except Exception as e:
                log(f"  recv() raised: {e!r}")
                break
            if not chunk:
                log("  connection closed by peer")
                break
            buf += chunk
            while True:
                result = decode_frame(buf)
                if result is None:
                    break
                fin, opcode, payload, consumed = result
                buf = buf[consumed:]
                if opcode == 0x8:
                    log(f"  close frame received payload={payload!r}")
                    conn.close()
                    return
                if opcode == 0x9:
                    conn.sendall(encode_ws_frame(0xA, payload))
                    log("  replied pong")
                    continue
                if opcode == 0xA:
                    continue
                if opcode not in (0x1, 0x2):
                    continue

                text = payload
                if opcode == 0x2 and text[:1] == b"\x78":
                    try:
                        text = zlib.decompress(text)
                    except Exception as e:
                        log(f"  zlib decompress failed: {e}")
                        continue
                try:
                    msg = json.loads(text.decode("utf-8"))
                except Exception as e:
                    log(f"  failed to parse JSON frame: {e} raw={text[:300]!r}")
                    continue
                if not isinstance(msg, dict):
                    continue

                fn = msg.get("functionName")
                msg_id = msg.get("messageId")
                in_response_to = msg.get("inResponseTo") or 0
                resp_expected = bool(msg.get("responseExpected"))
                msg_payload = msg.get("payload") or {}
                log(f"  recv functionName={fn!r} msgId={msg_id} inResponseTo={in_response_to} payload={json.dumps(msg_payload)[:400]}")

                if in_response_to:
                    if fn == "ubnt_avclient_timeSync":
                        t0 = pending_time_sync.pop(in_response_to, None)
                        t3 = now_ms()
                        t1 = msg_payload.get("t1")
                        t2 = msg_payload.get("t2")
                        if t0 is not None and isinstance(t1, (int, float)) and isinstance(t2, (int, float)):
                            clock_offset_ms[0] = int(((t1 - t0) + (t2 - t3)) // 2)
                            log(f"  clock offset updated: {clock_offset_ms[0]}ms")
                    elif fn == "ubnt_avclient_hello":
                        log(f"  hello acked: controllerName={msg_payload.get('controllerName')} controllerVersion={msg_payload.get('controllerVersion')}")
                    continue

                try:
                    reply = dispatch_rpc(fn, msg_payload)
                except Exception as e:
                    reply = {"status": "error", "description": str(e)}
                if resp_expected:
                    send_msg(fn, reply, response_expected=False, in_response_to=msg_id)
    except Exception as e:
        log(f"  loop error: {e}")
    try:
        conn.close()
    except Exception:
        pass


def run_forever(host, port):
    """Persistent daemon loop, mirroring Keystone's AiPortClient._run_loop
    (aiport.py): idle with no connection attempts while unadopted and no
    token is known; otherwise redial with exponential backoff (1s -> 30s cap),
    resetting backoff after a connection has been stable for >=10s."""
    backoff = _AIPORT_INITIAL_BACKOFF_S
    while True:
        state = _load_state()
        if not state.get("adopted") and not state.get("token"):
            log("  idle: not adopted and no management token on file; waiting for one to appear")
            time.sleep(5)
            continue
        connected_at = time.monotonic()
        try:
            connect_and_handshake(host, port, state)
        except Exception as e:
            log(f"  connect_and_handshake raised: {e!r}")
        stable = (time.monotonic() - connected_at) >= _AIPORT_STABLE_SECONDS
        if stable:
            backoff = _AIPORT_INITIAL_BACKOFF_S
        wait_s = backoff
        backoff = min(_AIPORT_MAX_BACKOFF_S, backoff * 2)
        log(f"  disconnected; retrying in {wait_s:.0f}s")
        time.sleep(wait_s)


if __name__ == "__main__":
    host = sys.argv[1] if len(sys.argv) > 1 else sb_config.env("CONSOLE_IP")
    port = int(sys.argv[2]) if len(sys.argv) > 2 else int(sb_config.env("CONSOLE_PORT", "7442"))
    if len(sys.argv) > 3:
        # A fresh adoption token was supplied on the command line (e.g. just
        # copied from 443.log): store it so run_forever picks it up, overwriting
        # any stale one on file - same as Keystone overwriting management.token
        # whenever POST /api/1.2/manage delivers a new one.
        st = _load_state()
        st["token"] = sys.argv[3]
        _save_state(st)
        log(f"  stored new adoption token on {STATE_FILE}")
    run_forever(host, port)
