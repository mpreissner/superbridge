#!/usr/bin/env python3
"""SuperBridge bridge-v2 listener: TLS + WebSocket server on :8381 that answers
Protect's bridgeInfoGet / authKeys / authSecret / discStart / resvsGet RPCs.

Runtime dependency (NOT in this repo): <data dir>/crypto_helper/e_func.js
and the Protect-derived modules it loads. They are extracted from the user's own
Protect install and must never be committed.
"""
import socket, ssl, sys, datetime, threading, base64, hashlib, struct, json, time, os, subprocess
from nacl.bindings import crypto_scalarmult, crypto_scalarmult_base
from nacl.bindings import crypto_secretbox, crypto_secretbox_open
from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.serialization import Encoding

import sb_config

DEBUG = sb_config.debug()
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else sb_config.port("WS_LISTENER_PORT")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PROCESS_START_TIME = time.time()
FIRMWARE_VERSION = "2.2.0"

ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(sb_config.data_path("cert.pem"), sb_config.data_path("key.pem"))

# The device's own TLS server certificate's sha256 fingerprint (what the NVR's
# TLS socket sees as our peer cert). Required for the authSecret challenge-response.
with open(sb_config.data_path("cert.pem"), "rb") as f:
    _cert_pem = f.read()
_cert = x509.load_pem_x509_certificate(_cert_pem, default_backend())
OUR_CERT_FINGERPRINT = hashlib.sha256(_cert.public_bytes(Encoding.DER)).digest()

# Fixed constant used by Protect in bridgeInfoGet nonce seeding; extracted
# from the local Protect install at deploy time (protect_js.json).
MAGIC_I = sb_config.protect_constants()["magic"]
E_FUNC_DIR = sb_config.data_path("crypto_helper")

def S(n):
    """24-byte secretbox nonce: zero-padded, value written big-endian into the last 8 bytes."""
    buf = bytearray(24)
    buf[16:24] = struct.pack(">Q", n)
    return bytes(buf)

def T(plaintext, nonce_seed, key):
    return crypto_secretbox(plaintext, S(nonce_seed), key)

def E(bridge_info_id, nvr_anonymous_device_id):
    """E(e,t) from service.js module 719902: runs the real (obfuscated) Ubiquiti
    code verbatim via Node, rather than a guessed reimplementation, for byte-exact
    correctness."""
    hex_input = (bridge_info_id + nvr_anonymous_device_id).replace("-", "")
    out = subprocess.run(
        ["node", os.path.join(E_FUNC_DIR, "e_func.js"), hex_input],
        capture_output=True, text=True, check=True,
    )
    return bytes.fromhex(out.stdout.strip())

def log(msg):
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    print(f"{ts} {msg}", flush=True)

def parse_headers(data):
    lines = data.split(b"\r\n")
    headers = {}
    for line in lines[1:]:
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.strip().lower()] = v.strip()
    return headers

def recv_until_headers(conn):
    buf = b""
    conn.settimeout(10)
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf

def encode_ws_frame(opcode, payload):
    b0 = 0x80 | opcode
    out = bytes([b0])
    plen = len(payload)
    if plen < 126:
        out += bytes([plen])
    elif plen < 65536:
        out += bytes([126]) + struct.pack(">H", plen)
    else:
        out += bytes([127]) + struct.pack(">Q", plen)
    return out + payload

def encode_submsg(msg_type, body):
    out = bytes([msg_type, 1, 0, 0, 0]) + struct.pack(">I", len(body))[1:]
    return out + body

def decode_submessages(buf):
    msgs = []
    idx = 0
    while idx + 8 <= len(buf):
        mtype = buf[idx]
        flag = buf[idx + 1]
        length = int.from_bytes(buf[idx + 5:idx + 8], "big")
        body_start = idx + 8
        if body_start + length > len(buf):
            break
        body = buf[body_start:body_start + length]
        msgs.append((mtype, flag, body))
        idx = body_start + length
    return msgs

def decode_frame(buf):
    # returns (fin, opcode, payload, consumed) or (None,...) if incomplete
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
        plen = struct.unpack(">H", buf[idx:idx+2])[0]
        idx += 2
    elif plen == 127:
        if len(buf) < idx + 8:
            return None
        plen = struct.unpack(">Q", buf[idx:idx+8])[0]
        idx += 8
    mask_key = None
    if masked:
        if len(buf) < idx + 4:
            return None
        mask_key = buf[idx:idx+4]
        idx += 4
    if len(buf) < idx + plen:
        return None
    payload = buf[idx:idx+plen]
    if masked:
        payload = bytes(payload[i] ^ mask_key[i % 4] for i in range(len(payload)))
    return fin, opcode, payload, idx + plen

def handle(raw_conn, addr):
    log(f"=== connection from {addr} ===")
    try:
        conn = ctx.wrap_socket(raw_conn, server_side=True)
    except Exception as e:
        log(f"  TLS handshake failed: {e}")
        return
    log(f"  TLS OK: {conn.version()} alpn={conn.selected_alpn_protocol()}")

    req = recv_until_headers(conn)
    if not req:
        log("  no data / closed before request")
        return
    log(f"  request: {req[:500]!r}")
    headers = parse_headers(req)
    ws_key = headers.get(b"sec-websocket-key", b"").decode()
    proto = headers.get(b"sec-websocket-protocol", b"").decode()
    if not ws_key:
        log("  not a websocket upgrade, closing")
        conn.close()
        return

    accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode()).digest()).decode()
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
    )
    if proto:
        resp += f"Sec-WebSocket-Protocol: {proto}\r\n"
    resp += "\r\n"
    conn.sendall(resp.encode())
    log(f"  sent 101 handshake, protocol={proto!r}")

    buf = b""
    conn.settimeout(120)
    # Handshake state for this connection.
    state = {
        "bridge_info_id": None,   # o: the id we chose in our bridgeInfoGet response
        "device_priv": None,      # our ephemeral X25519 private scalar
        "device_pub": None,       # our ephemeral X25519 public key
        "nvr_pub": None,          # r: NVR's ephemeral X25519 public key (from authKeys request)
        "session_key": None,      # s: blake2b32(shared || r || device_pub || E(o, clientID))
    }
    try:
        while True:
            chunk = conn.recv(65536)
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
                if DEBUG:
                    log(f"  frame fin={fin} opcode={opcode} len={len(payload)} payload={payload[:500]!r}")
                if opcode == 0x8:
                    log("  close frame received")
                    conn.close()
                    return
                if opcode == 0x9:
                    # ping -> pong
                    pong = bytes([0x8A, len(payload)]) + payload
                    conn.sendall(pong)
                    log("  replied pong")
                if opcode == 0x2:
                    subs = decode_submessages(payload)
                    if DEBUG:
                        for mtype, flag, body in subs:
                            log(f"    submsg type={mtype} flag={flag} body={body!r}")
                    # Each RPC message is exactly two submessages: a type=1 header
                    # {id,type,action,...} and a type=2 body (the action's params).
                    if len(subs) >= 2 and subs[0][0] == 1 and subs[1][0] == 2:
                        try:
                            req_header = json.loads(subs[0][2])
                            req_body = json.loads(subs[1][2])
                        except Exception as e:
                            log(f"    failed to parse submessages: {e}")
                            req_header, req_body = {}, {}
                        action = req_header.get("action")
                        req_id = req_header.get("id")

                        def send_response(resp_body):
                            header = {
                                "id": req_id,
                                "type": "response",
                                "error": None,
                                "errorCode": 0,
                                "timestamp": int(time.time() * 1000),
                            }
                            header_bytes = json.dumps(header).encode()
                            body_bytes = json.dumps(resp_body).encode()
                            frame_payload = (
                                encode_submsg(1, header_bytes)
                                + encode_submsg(2, body_bytes)
                            )
                            conn.sendall(encode_ws_frame(0x2, frame_payload))
                            if DEBUG:
                                log(f"    replied {action} header={header_bytes!r} body={body_bytes!r}")
                            else:
                                log(f"    replied {action}")

                        if req_header.get("type") == "request" and action == "bridgeInfoGet":
                            bridge_info_id = os.urandom(16).hex()
                            state["bridge_info_id"] = bridge_info_id
                            runtime_seconds = time.time() - PROCESS_START_TIME
                            send_response({
                                "id": bridge_info_id,
                                "runtime": runtime_seconds,
                                "version": FIRMWARE_VERSION,
                            })

                        elif req_header.get("type") == "request" and action == "authKeys":
                            # req_body = {key: hex(nvr_ephemeral_pubkey)}
                            nvr_pub_hex = req_body.get("key")
                            state["nvr_pub"] = bytes.fromhex(nvr_pub_hex)
                            device_priv = os.urandom(32)
                            device_pub = crypto_scalarmult_base(device_priv)
                            state["device_priv"] = device_priv
                            state["device_pub"] = device_pub
                            send_response({"key": device_pub.hex()})

                        elif req_header.get("type") == "request" and action == "authSecret":
                            # req_body = {clientID: nvr.anonymousDeviceId, secret: base64(...)}
                            nvr_anonymous_device_id = req_body.get("clientID")
                            try:
                                shared = crypto_scalarmult(state["device_priv"], state["nvr_pub"])
                                e_val = E(state["bridge_info_id"], nvr_anonymous_device_id)
                                kdf_input = shared + state["nvr_pub"] + state["device_pub"] + e_val
                                session_key = hashlib.blake2b(kdf_input, digest_size=32).digest()
                                state["session_key"] = session_key
                                secret_ct = T(OUR_CERT_FINGERPRINT, MAGIC_I + 1, session_key)
                                send_response({"secret": base64.b64encode(secret_ct).decode()})
                                log("    computed session key")
                            except Exception as e:
                                log(f"    authSecret handshake failed: {e!r}")

                        elif req_header.get("type") == "request" and action == "discStart":
                            # Fire-and-forget on the NVR side (generatePublishAndForget),
                            # but ack anyway to keep the protocol state machine moving.
                            send_response({})

                        elif req_header.get("type") == "request" and action == "resvsGet":
                            # getReservation requires {free, resvs: [...]}; resvs items
                            # (if any) need addr.mac. Empty/no reservations is valid.
                            send_response({"free": 0, "resvs": []})

                        elif req_header.get("type") == "request":
                            log(f"    unhandled request action={action!r} body={req_body!r}")
                            send_response({})
    except Exception as e:
        log(f"  recv error/timeout: {e}")
    try:
        conn.close()
    except Exception:
        pass

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("0.0.0.0", PORT))
srv.listen(5)
log(f"listening on :{PORT}")
while True:
    raw_conn, addr = srv.accept()
    threading.Thread(target=handle, args=(raw_conn, addr), daemon=True).start()
