#!/usr/bin/env python3
"""SuperBridge LoRa gateway: TLS + WebSocket server on :8571 - the port.js-confirmed "lorabrd" bridge-server
port (LinkStationReportedPortsSchema.lorabrd, service.js module 983266).

Per superlink2mqtt/docs/protocol/controller_websocket_api.md, in the real
device the *bridge* is the WS server here and the Protect controller dials
IN with mutual TLS (client cert checked against /etc/persistent/controller.crt,
but the bridge's own self-signed cert also works as client creds), subprotocol
"ucp4", header "X-Mode: 0" required.

Live probe evidence (2026-12-24): once ws_client.py advertised a nonzero
lorabrd port in hello/paramAgreement, the real NVR immediately
started dialing in here every ~20s with a plain WS upgrade request offering
subprotocol "ucp4" - but with NO client cert and NO X-Mode header. So this
revision completes the WS handshake (echoing the ucp4 subprotocol, declining
permessage-deflate so we don't have to implement decompression) purely to see
what JSON-RPC request comes over the socket next, before building any real
protocol/crypto logic.

2026-12-24, second pass: recovered the controller's real handshake() method
from service.js module 719902 (class A, "devices.bridges") via ground-truth
grep/dd extraction, plus the real KDF (module 999558) and salt constant
(module 552818) by extracting and running those obfuscated modules directly
in Node. bridge_handshake.py implements our (server/bridge) side of that
handshake, verified self-consistent in a local two-sided simulation
(test_handshake.py). This revision wires it in: on any decoded WS text frame
that parses as JSON with a recognized RPC method name (bridgeInfoGet,
authKeys, authSecret), compute and send the real response.

2026-12-24, third pass: live capture against the real NVR showed the first
version's envelope guess was wrong in two ways. (1) The RPC payload arrives
as a WS *binary* frame (opcode 0x2), not text (0x1) - the original
decode_ws_frames only invoked the RPC callback for text frames, so it never
even looked at these. (2) Inside that binary payload there IS the
tagged-submessage header format noted from an earlier capture, now
ground-truthed against service.js module 58738 (Streamer/create): each
submessage is actually
  <type:1 byte><format:1 byte><isCompressed:1 byte><reserved:1 byte><len:4 bytes BE><payload>
(type=1 header/2 body, format 1=JSON object/2=string/3=Buffer). This is
byte-identical to the earlier <tag><flag><reserved:4><len:2BE> guess for any
uncompressed, <64KiB, all-JSON-object payload (our case), since the high two
bytes of a UInt32BE length are zero and format==1 for both our header and
body - so no behavior change here, just corrected documentation.
Captured example (bridgeInfoGet request): a tag=0x01 submessage carrying
{"action":"bridgeInfoGet","id":"<uuid>","type":"request","timestamp":<ms>}
immediately followed by a tag=0x02 submessage carrying the params object
({} in this case). Our reply's body submessage mirrors this. The reply's
*header* submessage, however, is NOT symmetric with the request - ground-truthed
from module 909602's UCP4.sendResponse(): a response header is
{"id":..,"error":null,"errorCode":0,"type":"response","timestamp":..} with
NO "action" field (that was the bug: we previously echoed "action" and
omitted "error"/"errorCode").

2026-12-25, fourth pass: live capture against the real NVR proved the
action-name sequence actually used for THIS bridge/port is
bridgeInfoGet -> keyExchange -> authorize (not authKeys/authSecret - that
was the wrong codepath, reconstructed from the wrong module). The real
controller-side handshake lives in service.js module 758383's
openTbrBridgeSession/C function ("thread" logger), and its crypto
constants (BRIDGE_HANDSHAKE_SALT, BRIDGE_HANDSHAKE_NONCE,
BRIDGE_AUTHORIZE_RESPONSE_NONCE, verifyBridgeAuthorizeSecret) live in
module 322508. Both were ground-truthed via grep/dd extraction and are
now implemented in bridge_handshake.py. Crucially, authorize's secret is
an encrypted hash of the PEER'S OWN mTLS client certificate: the
controller encrypts sha256(itsOwnClientCertDER), and we must decrypt and
compare that against sha256 of whatever client cert the NVR presents to
US during our TLS handshake - which means our TLS layer must actually
request a client cert during the handshake. Stdlib ssl's CERT_NONE never
sends a CertificateRequest, and CERT_OPTIONAL/CERT_REQUIRED would perform
full chain validation (failing for a self-signed/untrusted peer cert) --
so this revision switches the TLS layer from stdlib ssl to pyOpenSSL,
using Context.set_verify(VERIFY_PEER, <always-accept callback>) to
request-but-not-validate the client cert, making its DER available via
get_peer_certificate().

Still deliberately minimal beyond the handshake:
  - no X-Mode enforcement: accept the upgrade regardless
  - decodes basic unmasked/masked WS data frames (text/binary/close/ping/pong)
    well enough to log payloads
  - only bridgeInfoGet/keyExchange/authorize get real responses; everything
    else is logged only, no reply sent
"""
import socket
import struct
import base64
import hashlib
import json
import datetime
import threading
import uuid
import queue
import select
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from OpenSSL import SSL, crypto
from nacl.public import PrivateKey

import bridge_handshake
import fw_catalog
import ha_link
import ha_registry
import siren
import sb_config

# === LoRa application-layer message codec, ground-truthed from service.js
# module 70666 (encodeMessage/decodeMessage). Header is always
# {messageId: UInt8, messageTag: UInt8}; payload shape depends on messageId.
# Confirmed byte-for-byte against a real captured sendMessage.data hex string
# (140 hex chars = 70 bytes = 2-byte header + 68-byte ADOPT_REQUEST payload).
MSG_ADOPT_REQUEST = 2
MSG_ADOPT_RESPONSE = 3
MSG_DEVICE_INFO_REQUEST = 9
MSG_DEVICE_INFO_REPORT = 10
MSG_FACTORY_RESET = 7  # module 70666 MessageId; sent by Protect's sensor unadopt (expectDeviceResponse:false)

# Per-sensor adoption state, persisted so discoveryResult.adopted tells Protect
# the truth. Reporting adopted:false for a sensor Protect has adopted makes its
# discovery handler treat it as factory-reset: credentials wiped, device
# disconnected, canAdopt=true (no Remove button). Survives gateway resets.
LORA_SENSORS_FILE = sb_config.data_path("lora_sensors.json")
_sensors_lock = threading.Lock()


def _norm_mac(mac):
    return (mac or "").replace(":", "").upper()


def _load_sensors():
    try:
        with open(LORA_SENSORS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def sensor_adopted(mac):
    return bool(_load_sensors().get(_norm_mac(mac), {}).get("adopted"))


def set_sensor_state(mac, **fields):
    import os
    with _sensors_lock:
        data = _load_sensors()
        entry = data.setdefault(_norm_mac(mac), {})
        entry.update(fields)
        tmp = LORA_SENSORS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, LORA_SENSORS_FILE)
    log(f"  SENSOR STATE: {_norm_mac(mac)} -> {entry}")


def decode_message_header(data: bytes):
    message_id = data[0]
    message_tag = data[1] if len(data) > 1 else 0
    return message_id, message_tag


def decode_adopt_request(payload: bytes) -> dict:
    """ADOPT_REQUEST payload (68 bytes): gatewayPublicKey[32] +
    gatewayFallbackPublicKey[32] + networkId:UInt32BE[4]."""
    if len(payload) < 68:
        raise ValueError(f"ADOPT_REQUEST payload too short: {len(payload)} bytes")
    return {
        "gatewayPublicKey": payload[0:32],
        "gatewayFallbackPublicKey": payload[32:64],
        "networkId": struct.unpack(">I", payload[64:68])[0],
    }


def encode_adopt_response(message_tag: int, device_pub: bytes, device_fallback_pub: bytes) -> bytes:
    """ADOPT_RESPONSE payload (64 bytes): devicePublicKey[32] +
    deviceFallbackPublicKey[32]. Decode-only in module 70666 (the NVR never
    sends this itself), reconstructed here from the matching encode shape
    used by every other fixed-field message in that module."""
    assert len(device_pub) == 32 and len(device_fallback_pub) == 32
    return bytes([MSG_ADOPT_RESPONSE, message_tag]) + device_pub + device_fallback_pub


def encode_device_info_report(message_tag: int, *, device_type: int, fw_major: int,
                               fw_minor: int, fw_patch: int, fw_build_id: int,
                               hw_revision: int, anonymous_device_id: bytes,
                               supported_message_ids, supported_properties) -> bytes:
    """DEVICE_INFO_REPORT payload, ground-truthed from module 70666:
    deviceType:UInt16BE, fwVersionMajor/Minor/Patch:UInt16BE each,
    fwBuildId:UInt32BE, hardwareRevision:UInt8, anonymousDeviceId:16 bytes,
    supportedMessageIds: [UInt8 count][UInt8...], supportedProperties:
    [UInt8 count][{propertyId:UInt8, channelCount:UInt8, valueSize:UInt8}...].
    We omit the trailing optional spreading-factor bitmask/current-SF bytes -
    module 70666 only reads them `if e+2<=d.length`, so leaving them off is
    valid per that same decoder."""
    assert len(anonymous_device_id) == 16
    body = struct.pack(">HHHHI", device_type, fw_major, fw_minor, fw_patch, fw_build_id)
    body += bytes([hw_revision])
    body += anonymous_device_id
    body += bytes([len(supported_message_ids)]) + bytes(supported_message_ids)
    body += bytes([len(supported_properties)])
    for prop_id, channel_count, value_size in supported_properties:
        body += bytes([prop_id, channel_count, value_size])
    return bytes([MSG_DEVICE_INFO_REPORT, message_tag]) + body


MSG_PING_REQUEST = 4
MSG_PING_RESPONSE = 5
MSG_PROPERTY_REQUEST = 11
MSG_PROPERTY_REPORT = 12
MSG_PROPERTY_SET = 14

# PropertyId enum, service.js module 192795.
PROP_UPTIME = 1
PROP_BATTERY = 3
PROP_LEAK_DETECTED = 4
PROP_LEAK_CONFIG = 6
PROP_TEMPERATURE = 7
PROP_TEMPERATURE_CONFIG = 8
PROP_HUMIDITY = 9
PROP_HUMIDITY_CONFIG = 10
PROP_AMBIENT_LIGHT = 11
PROP_AMBIENT_LIGHT_CONFIG = 12
PROP_REPORT_INTERVAL = 13
PROP_ENTRY_DETECTED = 15
PROP_ENTRY_CONFIG = 16
PROP_FIRMWARE_VERSION = 17
PROP_BUTTON_PRESSED = 19
PROP_TAMPER_DETECTED = 20
PROP_TAMPER_CONFIG = 21
PROP_MOTION_DETECTED = 23
PROP_MOTION_CONFIG = 24
PROP_SMOKE_STATUS = 27
PROP_SMOKE_ALARM_SILENCE = 28
PROP_SMOKE_TROUBLE_SILENCE = 29
PROP_SMOKE_TEST = 30
PROP_LED_FEEDBACK_CONFIG = 32
PROP_GLASS_BREAK_DETECTED = 33
PROP_GLASS_BREAK_CLEAR = 34
PROP_GLASS_BREAK_CONFIG = 35
PROP_ALARM_SOUND_CONTROL = 36
PROP_ALARM_SOUND_CONFIG = 37
PROP_ALARM_LIGHT_CONTROL = 38
PROP_ALARM_LIGHT_CONFIG = 39

# Value sizes, from module 192795's decoders (assert e.length) and, for the
# set-only properties with no decoder, its encoders (Buffer.alloc):
#   UPTIME u32BE; BATTERY charge u8 + voltage u16BE + flags u8;
#   LEAK_DETECTED bool (channel 0 internal -> wdet, 1 external -> wdetExt);
#   LEAK_CONFIG flags (encode only); TEMPERATURE int16BE/100 + flags;
#   TEMPERATURE_CONFIG lo int16BE/100, hi int16BE/100, flags (bit0 sensor,
#   bit1 lo, bit2 hi enabled); HUMIDITY u8 + flags; HUMIDITY_CONFIG lo u8,
#   hi u8, flags; REPORT_INTERVAL u16BE; ENTRY_DETECTED bool (isOpen);
#   *_CONFIG flags bit0 enabled; FIRMWARE_VERSION 3x u16BE + u32BE;
#   MOTION_DETECTED u32BE timestamp (pir = timestamp != 0; Protect clears pir
#   itself after 30 s); MOTION_CONFIG flags + sensitivity (encode only);
#   SMOKE_STATUS flags, alarmFlags, troubleFlags, smoke u16BE, co u16BE,
#   batteryVoltage u16BE; SMOKE_*_SILENCE / SMOKE_TEST flags (encode only);
#   AMBIENT_LIGHT value u16BE + flags (-> als); AMBIENT_LIGHT_CONFIG lo u16BE,
#   hi u16BE, flags; BUTTON_PRESSED u32BE press instant (seconds; Protect
#   drops a press whose instant is <= the last one it handled per channel);
#   LED_FEEDBACK_CONFIG bit0 enabled. GLASS_BREAK_DETECTED bit0 detected;
#   GLASS_BREAK_CLEAR bit0 clear, bit1 requestSupport (encode only);
#   GLASS_BREAK_CONFIG enabled flags + sensitivity u8 (encode only).
#   Siren: ALARM_SOUND_CONTROL flags + volume u8 + duration u32BE ms;
#   ALARM_LIGHT_CONTROL flags + duration u32BE ms; ALARM_SOUND_CONFIG and
#   ALARM_LIGHT_CONFIG are dynamic (size 0): [len u8][patternId u8][data]
#   on the wire, RTTTL text / 12-byte light states.
PROPERTY_SIZES = {
    PROP_UPTIME: 4, PROP_BATTERY: 4, PROP_LEAK_DETECTED: 1, PROP_LEAK_CONFIG: 1,
    PROP_TEMPERATURE: 3, PROP_TEMPERATURE_CONFIG: 5, PROP_HUMIDITY: 2,
    PROP_HUMIDITY_CONFIG: 3, PROP_REPORT_INTERVAL: 2, PROP_ENTRY_DETECTED: 1,
    PROP_ENTRY_CONFIG: 1, PROP_FIRMWARE_VERSION: 10, PROP_TAMPER_DETECTED: 1,
    PROP_TAMPER_CONFIG: 1, PROP_MOTION_DETECTED: 4, PROP_MOTION_CONFIG: 2,
    PROP_SMOKE_STATUS: 9, PROP_SMOKE_ALARM_SILENCE: 1,
    PROP_SMOKE_TROUBLE_SILENCE: 1, PROP_SMOKE_TEST: 1,
    PROP_AMBIENT_LIGHT: 3, PROP_AMBIENT_LIGHT_CONFIG: 5, PROP_BUTTON_PRESSED: 4,
    PROP_LED_FEEDBACK_CONFIG: 1, PROP_GLASS_BREAK_DETECTED: 1,
    PROP_GLASS_BREAK_CLEAR: 1, PROP_GLASS_BREAK_CONFIG: 2,
    PROP_ALARM_SOUND_CONTROL: 6, PROP_ALARM_SOUND_CONFIG: 0,
    PROP_ALARM_LIGHT_CONTROL: 5, PROP_ALARM_LIGHT_CONFIG: 0,
}
SIREN_PROPS = (PROP_ALARM_SOUND_CONTROL, PROP_ALARM_SOUND_CONFIG,
               PROP_ALARM_LIGHT_CONTROL, PROP_ALARM_LIGHT_CONFIG)

# Messages every simulated sensor accepts as downlinks, per the MessageId
# enum in module 70666: PING_REQUEST, REBOOT, FACTORY_RESET, LOCATE,
# DEVICE_INFO_REQUEST, PROPERTY_REQUEST, PROPERTY_SET,
# FIRMWARE_UPDATE_START, FIRMWARE_CHUNK_RESPONSE.
SUPPORTED_MESSAGE_IDS = [4, 6, 7, 8, 9, 11, 14, 15, 17]

_COMMON = [PROP_UPTIME, PROP_BATTERY, PROP_REPORT_INTERVAL, PROP_FIRMWARE_VERSION]

# Per sysId (SENSOR_TYPES, module 38067): the FUS product family, the
# properties advertised in DEVICE_INFO_REPORT as {propertyId: channelCount}
# (Protect derives the device's feature flags from this table), and the
# properties pushed when sensor state changes. All are platform st50h.
# Each property list is what the real model has, so Protect shows exactly
# the features real hardware would:
#   Entry: a real USL Entry DEVICE_INFO_REPORT (superlink2mqtt,
#     tests/test_appmsg_real_capture.py) lists ENTRY, TAMPER, BUTTON_PRESSED,
#     LED_FEEDBACK_CONFIG, ... (SIGNAL, LED_ENABLED and id 18 are left out:
#     Protect ignores them).
#   Motion: spec sheet PIR + tamper switch. Environmental: temperature,
#     humidity, ambient light, water sensor + AUX probe (no tamper).
#   Smoke: smoke, CO, tamper switch (spec sheet); its troubles come in
#     SMOKE_STATUS (SENSOR_TYPES nonHushableTroubles).
SENSOR_PROFILES = {
    44692: {"name": "USL-Entry-US", "product": "usl-entry",
            "props": {**dict.fromkeys(_COMMON, 1), PROP_ENTRY_DETECTED: 1,
                      PROP_ENTRY_CONFIG: 1, PROP_TAMPER_DETECTED: 1, PROP_TAMPER_CONFIG: 1,
                      PROP_BUTTON_PRESSED: 1, PROP_LED_FEEDBACK_CONFIG: 1},
            "report": [PROP_ENTRY_DETECTED, PROP_TAMPER_DETECTED]},
    44707: {"name": "USL-Motion-US", "product": "usl-motion",
            "props": {**dict.fromkeys(_COMMON, 1), PROP_MOTION_DETECTED: 1,
                      PROP_MOTION_CONFIG: 1, PROP_TAMPER_DETECTED: 1, PROP_TAMPER_CONFIG: 1},
            "report": [PROP_MOTION_DETECTED, PROP_TAMPER_DETECTED]},
    # channelNames {LEAK_DETECTED: ["internal", "external"]}: two channels.
    44690: {"name": "USL-Environmental-US", "product": "usl-environmental",
            "props": {**dict.fromkeys(_COMMON, 1), PROP_LEAK_DETECTED: 2,
                      PROP_LEAK_CONFIG: 2, PROP_TEMPERATURE: 1,
                      PROP_TEMPERATURE_CONFIG: 1, PROP_HUMIDITY: 1, PROP_HUMIDITY_CONFIG: 1,
                      PROP_AMBIENT_LIGHT: 1, PROP_AMBIENT_LIGHT_CONFIG: 1},
            "report": [PROP_LEAK_DETECTED, PROP_TEMPERATURE, PROP_HUMIDITY, PROP_AMBIENT_LIGHT]},
    44694: {"name": "USL-Smoke-US", "product": "usl-smoke",
            "props": {**dict.fromkeys(_COMMON, 1), PROP_SMOKE_STATUS: 1,
                      PROP_SMOKE_ALARM_SILENCE: 1, PROP_SMOKE_TROUBLE_SILENCE: 1,
                      PROP_SMOKE_TEST: 1, PROP_TAMPER_DETECTED: 1, PROP_TAMPER_CONFIG: 1},
            "report": [PROP_SMOKE_STATUS, PROP_TAMPER_DETECTED]},
    # Siren: sound + light, driven by Protect's PROPERTY_SETs (siren.py).
    # Mains powered; ALARM_INPUT (43/44) left out, there is nothing to map.
    44698: {"name": "USL-Siren-US", "product": "usl-siren",
            "props": {**dict.fromkeys(_COMMON, 1), **dict.fromkeys(SIREN_PROPS, 1)},
            "report": []},
    # Glass break: latched alarm (glassBreakTriggeredAt) cleared from
    # Protect with GLASS_BREAK_CLEAR, plus a PIR like the real unit (Protect
    # lists both GlassBreak models in motionSensors). LED, mic level, device
    # test and the audio-capture support transfer are left out: nothing to
    # map them to.
    44712: {"name": "USL-GlassBreak-US", "product": "usl-glassbreak",
            "props": {**dict.fromkeys(_COMMON, 1), PROP_GLASS_BREAK_DETECTED: 1,
                      PROP_GLASS_BREAK_CLEAR: 1, PROP_GLASS_BREAK_CONFIG: 1,
                      PROP_MOTION_DETECTED: 1, PROP_MOTION_CONFIG: 1,
                      PROP_TAMPER_DETECTED: 1, PROP_TAMPER_CONFIG: 1},
            "report": [PROP_GLASS_BREAK_DETECTED, PROP_MOTION_DETECTED, PROP_TAMPER_DETECTED]},
}
SIREN_SYSID = 44698
GLASS_BREAK_SYSID = 44712
DEFAULT_SYSID = 44692
SMOKE_COMMAND_PROPS = (PROP_SMOKE_ALARM_SILENCE, PROP_SMOKE_TROUBLE_SILENCE, PROP_SMOKE_TEST)


def sensor_profile(sysid):
    return SENSOR_PROFILES.get(sysid, SENSOR_PROFILES[DEFAULT_SYSID])


def supported_properties(sysid):
    """DEVICE_INFO_REPORT table: [(propertyId, channelCount, valueSize)]."""
    return [(pid, ch, PROPERTY_SIZES[pid])
            for pid, ch in sorted(sensor_profile(sysid)["props"].items())]


def profile_signature(sysid):
    """What a DEVICE_INFO_REPORT advertises, to notice a profile change."""
    return [[pid, ch] for pid, ch, _ in supported_properties(sysid)]

FW_VERSION = (1, 0, 0, 1)  # major, minor, patch, buildId

# Firmware OTA, ground-truthed from service.js module 756697 (deviceUpdate)
# and module 70666's codecs. Protect sends FIRMWARE_UPDATE_START{size u32BE};
# the device answers every message with FIRMWARE_CHUNK_REQUEST{size u32BE,
# offset u32BE, status u8}; on CONTINUE Protect replies FIRMWARE_CHUNK_RESPONSE
# {offset u32BE, chunk}. COMPLETED ends the transfer: Protect waits 5 s,
# sends DEVICE_INFO_REQUEST and marks the device upToDate. Total bytes
# requested may not exceed 2*size.
MSG_FIRMWARE_UPDATE_START = 15
MSG_FIRMWARE_CHUNK_REQUEST = 16
MSG_FIRMWARE_CHUNK_RESPONSE = 17
FW_CHUNK_CONTINUE, FW_CHUNK_ERROR, FW_CHUNK_COMPLETED = 0, 1, 2
FW_MAX_CHUNK = 239 - 4  # max LoRa payload minus the offset field
FW_CAPTURE_DIR = sb_config.data_path("captures")  # Ubiquiti firmware: never commit
_fw_transfers = {}  # norm mac -> {"size": int, "buf": bytearray, "received": int}


def encode_fw_chunk_request(message_tag, size, offset, status):
    return bytes([MSG_FIRMWARE_CHUNK_REQUEST, message_tag]) + struct.pack(">IIB", size, offset, status)


def sensor_fw_version(mac):
    v = _load_sensors().get(_norm_mac(mac), {}).get("fw_version")
    return tuple(v) if v else FW_VERSION


def handle_firmware_message(mac, msg_id, msg_tag, payload):
    """Return the FIRMWARE_CHUNK_REQUEST reply for a START or CHUNK_RESPONSE."""
    import os, time, hashlib as _h
    key = _norm_mac(mac)
    if msg_id == MSG_FIRMWARE_UPDATE_START:
        size = struct.unpack(">I", payload[:4])[0]
        if size == 0:
            log(f"  LORA FW: {key} UPDATE_START size=0 -> ERROR")
            return encode_fw_chunk_request(msg_tag, 0, 0, FW_CHUNK_ERROR)
        _fw_transfers[key] = {"size": size, "buf": bytearray(size), "received": 0,
                              "started": time.time()}
        log(f"  LORA FW: {key} UPDATE_START size={size}")
        return encode_fw_chunk_request(msg_tag, min(FW_MAX_CHUNK, size), 0, FW_CHUNK_CONTINUE)

    t = _fw_transfers.get(key)
    offset = struct.unpack(">I", payload[:4])[0]
    chunk = payload[4:]
    if t is None or offset + len(chunk) > t["size"] or not chunk:
        log(f"  LORA FW: {key} bad CHUNK_RESPONSE offset={offset} len={len(chunk)} "
            f"transfer={'none' if t is None else t['size']} -> ERROR")
        _fw_transfers.pop(key, None)
        return encode_fw_chunk_request(msg_tag, 0, offset, FW_CHUNK_ERROR)
    t["buf"][offset:offset + len(chunk)] = chunk
    t["received"] += len(chunk)
    nxt = offset + len(chunk)
    if nxt < t["size"]:
        if (nxt // FW_MAX_CHUNK) % 50 == 0:
            log(f"  LORA FW: {key} progress {nxt}/{t['size']}")
        return encode_fw_chunk_request(msg_tag, min(FW_MAX_CHUNK, t["size"] - nxt), nxt,
                                       FW_CHUNK_CONTINUE)
    _fw_transfers.pop(key, None)
    data = bytes(t["buf"])
    os.makedirs(FW_CAPTURE_DIR, exist_ok=True)
    path = os.path.join(FW_CAPTURE_DIR, f"{key}-{int(time.time())}.ota")
    with open(path, "wb") as f:
        f.write(data)
    log(f"  LORA FW: {key} transfer COMPLETED size={len(data)} "
        f"sha256={_h.sha256(data).hexdigest()} in {time.time() - t['started']:.1f}s -> {path}")
    # Protect waits 5 s after COMPLETED before DEVICE_INFO_REQUEST, so resolve
    # the installed version in the background without blocking this socket.
    threading.Thread(target=_apply_installed_version, args=(key, data), daemon=True).start()
    return encode_fw_chunk_request(msg_tag, 0, t["size"], FW_CHUNK_COMPLETED)


# The OTA never carries its version (module 756697 sends only size + chunks)
# and the image has no plaintext version. Protect's own catalogue is the
# firmware update service (config/default.json firmwareUpdatesUrl.prod,
# queried by module 248501 with eq~~ filters); every record carries the image
# md5, so the md5 of what we received names the version we installed.
# fw_catalog keeps a local copy for Protect VLANs without internet.
FW_HELP = ("Refresh the firmware catalogue: re-run the SuperBridge deploy script's"
           " upgrade on the Proxmox node, or allow HTTPS to fw-update.ui.com."
           " Until then Protect keeps re-pushing this update.")


def _apply_installed_version(key, image):
    try:
        ver, source = fw_catalog.version_for(image, sensor_profile(_sensor_sysid(key))["product"])
    except Exception as e:
        log(f"  LORA FW: {key} image md5 {hashlib.md5(image).hexdigest()} not in the local"
            f" firmware catalogue and fw-update.ui.com unreachable ({e!r});"
            f" keeping {sensor_fw_version(key)}. {FW_HELP}")
        return
    if ver is None:
        log(f"  LORA FW: {key} no catalogue match for md5 "
            f"{hashlib.md5(image).hexdigest()}; keeping {sensor_fw_version(key)}. {FW_HELP}")
        return
    set_sensor_state(key, fw_version=[*ver, 0])
    log(f"  LORA FW: {key} installed firmware is {'.'.join(map(str, ver))} (from {source})")


def _resolve_captured_firmware():
    """At start: name each sensor's newest captured image from the local catalogue.

    A capture exists only after a COMPLETED transfer, so it is what the sensor
    runs. Fixes sensors whose push completed while the catalogue was stale."""
    import glob, os
    for key in _load_sensors():
        paths = sorted(glob.glob(os.path.join(FW_CAPTURE_DIR, f"{key}-*.ota")),
                       key=lambda p: int(p.rsplit("-", 1)[1].split(".")[0] or 0))
        if not paths:
            continue
        try:
            with open(paths[-1], "rb") as f:
                ver = fw_catalog.lookup(hashlib.md5(f.read()).hexdigest())
        except OSError:
            continue
        was = sensor_fw_version(key)
        if ver and tuple(ver) > tuple(was[:3]):
            set_sensor_state(key, fw_version=[*ver, 0])
            log(f"  LORA FW: {key} captured image is {'.'.join(map(str, ver))} per the"
                f" firmware catalogue; was {'.'.join(map(str, was[:3]))}")


_START = None  # set in main() (wall clock); UPTIME fallback when a sensor has no booted_at


def _smoke_status(entry):
    """SMOKE_STATUS (9B), module 192795 decodeSmokeStatusProperty."""
    flags = 0x01 | 0x02 | (0x04 if entry.get("smoke_testing") else 0)  # enabled, ready, testing
    alarm = ((0x01 if entry.get("alarm_silenced") else 0) |
             (0x02 if entry.get("smoke") else 0) | (0x04 if entry.get("co") else 0))
    # trouble: bit0 hushed, bit1 batteryLow, bit2 cleanSmokeSensor,
    # bit3 smokeSensorFault, bit4 coSensorFault, bit5 endOfLife
    trouble = ((0x01 if entry.get("trouble_hushed") else 0) |
               (0x02 if _battery_low(entry) else 0) |
               (0x04 if entry.get("smoke_clean") else 0) |
               (0x08 if entry.get("smoke_fault") else 0) |
               (0x10 if entry.get("co_fault") else 0) |
               (0x20 if entry.get("smoke_eol") else 0))
    return struct.pack(">BBBHHH", flags, alarm, trouble,
                       int(entry.get("smoke_value", 0)), int(entry.get("co_value", 0)), 3000)


def _battery_low(entry):
    low = entry.get("battery_low")
    if low is None:
        low = int(entry.get("battery", 100)) < BATTERY_LOW_PCT
    return bool(low)


# Sensor configuration Protect writes with PROPERTY_SET (service.js
# buildSensorConfigProperties / applyDeviceDefaults) and that a real sensor
# acts on. Each detection or reading property has a config property whose
# flags bit0 switches it on or off: byte 0, or the last byte for the
# threshold configs. Protect sets them from the sensor's settings: ENTRY_CONFIG on only
# for a door or window mount, MOTION_CONFIG from motionSettings and the arm
# schedule (enable + sensitivity), LEAK_CONFIG per channel, TAMPER_CONFIG
# always on (LORA_DESIRED_TAMPER_ENABLED). A disabled detector senses nothing,
# so it reports "not detected"; a disabled reading is left out of reports.
CONFIG_OF = {
    PROP_ENTRY_DETECTED: PROP_ENTRY_CONFIG, PROP_TAMPER_DETECTED: PROP_TAMPER_CONFIG,
    PROP_MOTION_DETECTED: PROP_MOTION_CONFIG, PROP_LEAK_DETECTED: PROP_LEAK_CONFIG,
    PROP_TEMPERATURE: PROP_TEMPERATURE_CONFIG, PROP_HUMIDITY: PROP_HUMIDITY_CONFIG,
    PROP_AMBIENT_LIGHT: PROP_AMBIENT_LIGHT_CONFIG,
    PROP_GLASS_BREAK_DETECTED: PROP_GLASS_BREAK_CONFIG,
}
READING_PROPS = (PROP_TEMPERATURE, PROP_HUMIDITY, PROP_AMBIENT_LIGHT)
# Threshold configs: lo, hi, flags (bit0 sensor, bit1 lo, bit2 hi enabled);
# the struct format and the divisor to natural units.
THRESHOLD_FORMATS = {PROP_TEMPERATURE_CONFIG: (">hhB", 100),
                     PROP_HUMIDITY_CONFIG: (">BBB", 1),
                     PROP_AMBIENT_LIGHT_CONFIG: (">HHB", 1)}
DEFAULT_REPORT_INTERVAL = 300  # applyDeviceDefaults updateInterval
MIN_REPORT_INTERVAL = 10


def _stored_prop(entry, prop_id, channel=0):
    v = entry.get("props", {}).get(str(prop_id) if channel == 0 else f"{prop_id}.{channel}")
    return bytes.fromhex(v) if v else None


def _detection_enabled(entry, prop_id, channel=0):
    cfg = CONFIG_OF.get(prop_id)
    raw = _stored_prop(entry, cfg, channel) if cfg else None
    if raw is None:
        return True  # never configured: the sensor's own default is on
    return bool(raw[-1 if cfg in THRESHOLD_FORMATS else 0] & 0x01)


def _threshold_flags(entry, reading_pid, value):
    """A reading's flags byte as the sensor evaluates it against the
    thresholds Protect set: bit0 below low, bit1 above high (module 192795
    decodeTemperatureProperty etc.)."""
    cfg = CONFIG_OF[reading_pid]
    raw = _stored_prop(entry, cfg)
    if raw is None:
        return 0
    fmt, scale = THRESHOLD_FORMATS[cfg]
    lo, hi, flags = struct.unpack(fmt, raw)
    if not flags & 0x01:
        return 0
    return ((0x01 if flags & 0x02 and value < lo / scale else 0) |
            (0x02 if flags & 0x04 and value > hi / scale else 0))


def report_interval(mac):
    """Seconds between full reports: the REPORT_INTERVAL Protect last wrote.
    Protect marks the sensor offline after 3 intervals without a message
    (getTimeoutForDevice, LORA_DEVICE_MAX_SKIPPED_WAKEUPS)."""
    raw = _stored_prop(_load_sensors().get(_norm_mac(mac), {}), PROP_REPORT_INTERVAL)
    interval = struct.unpack(">H", raw)[0] if raw else DEFAULT_REPORT_INTERVAL
    return max(MIN_REPORT_INTERVAL, interval)


def _default_property_value(mac, prop_id, channel=0):
    """Current value bytes for a property, ground-truthed layouts from
    service.js module 192795's decoders."""
    import time
    entry = _load_sensors().get(_norm_mac(mac), {})
    stored = _stored_prop(entry, prop_id, channel)
    if stored is not None:
        return stored
    on = _detection_enabled(entry, prop_id, channel)
    if prop_id == PROP_LEAK_DETECTED:
        return bytes([1 if on and entry.get("leak_ext" if channel else "leak") else 0])
    if prop_id == PROP_TEMPERATURE:
        t = float(entry.get("temp", 21.0))
        return struct.pack(">hB", round(t * 100), _threshold_flags(entry, prop_id, t))
    if prop_id == PROP_HUMIDITY:
        h = max(0, min(100, int(entry.get("humidity", 45))))
        return struct.pack(">BB", h, _threshold_flags(entry, prop_id, h))
    if prop_id == PROP_TEMPERATURE_CONFIG:
        return struct.pack(">hhB", -2000, 4000, 0x01)  # SENSOR_TYPES range -20..40, sensor on
    if prop_id == PROP_HUMIDITY_CONFIG:
        return struct.pack(">BBB", 0, 100, 0x01)
    if prop_id == PROP_LEAK_CONFIG:
        return bytes([0x01])
    if prop_id == PROP_MOTION_DETECTED:
        # Protect: pir = timestamp != 0. 0 while clear, the onset time while active.
        return struct.pack(">I", int(entry.get("motion_at", 0)) if on and entry.get("motion") else 0)
    if prop_id == PROP_MOTION_CONFIG:
        return bytes([0x01, int(entry.get("motion_sensitivity", 50))])
    if prop_id == PROP_GLASS_BREAK_DETECTED:
        # Latched until Protect sends GLASS_BREAK_CLEAR (see apply_sensor_fields).
        return bytes([1 if on and entry.get("glass_break_latched") else 0])
    if prop_id == PROP_GLASS_BREAK_CLEAR:
        return bytes([0])
    if prop_id == PROP_GLASS_BREAK_CONFIG:
        return bytes([0x01, 50])  # enabled, sensitivity 50
    if prop_id == PROP_SMOKE_STATUS:
        return _smoke_status(entry)
    if prop_id in SMOKE_COMMAND_PROPS:
        key = {PROP_SMOKE_ALARM_SILENCE: "alarm_silenced",
               PROP_SMOKE_TROUBLE_SILENCE: "trouble_hushed", PROP_SMOKE_TEST: "smoke_testing"}[prop_id]
        return bytes([1 if entry.get(key) else 0])
    if prop_id == PROP_UPTIME:
        # Counts from the sensor's adoption (booted_at, wall clock) so a probe
        # restart doesn't look like a sensor reboot to Protect.
        up = int(time.time() - entry.get("booted_at", _START or time.time()))
        return struct.pack(">I", up)
    if prop_id == PROP_BATTERY:
        # charge %, voltage mV u16BE, flags (bit0 low, bit1 plugged, bit2 charging)
        if _sensor_sysid(mac) == SIREN_SYSID:
            return struct.pack(">BHB", 100, 3000, 0x02)  # mains: plugged in
        pct = max(0, min(100, int(entry.get("battery", 100))))
        return struct.pack(">BHB", pct, 3000, 1 if _battery_low(entry) else 0)
    if prop_id == PROP_REPORT_INTERVAL:
        return struct.pack(">H", DEFAULT_REPORT_INTERVAL)
    if prop_id == PROP_ENTRY_DETECTED:
        return bytes([1 if on and entry.get("entry_open") else 0])
    if prop_id in (PROP_ENTRY_CONFIG, PROP_TAMPER_CONFIG):
        return bytes([0x01])  # bit0 enabled
    if prop_id == PROP_FIRMWARE_VERSION:
        return struct.pack(">HHHI", *sensor_fw_version(mac))
    if prop_id == PROP_TAMPER_DETECTED:
        return bytes([1 if on and entry.get("tamper") else 0])
    if prop_id == PROP_AMBIENT_LIGHT:
        lux = max(0, min(65535, int(entry.get("light", 100))))
        return struct.pack(">HB", lux, _threshold_flags(entry, prop_id, lux))
    if prop_id == PROP_AMBIENT_LIGHT_CONFIG:
        return struct.pack(">HHB", 0, 65535, 0x01)
    if prop_id == PROP_BUTTON_PRESSED:
        return struct.pack(">I", int(entry.get("button_at", 0)))
    if prop_id == PROP_LED_FEEDBACK_CONFIG:
        return bytes([0x01])
    if prop_id in (PROP_ALARM_SOUND_CONTROL, PROP_ALARM_LIGHT_CONTROL):
        return bytes(PROPERTY_SIZES[prop_id])  # off
    if prop_id in (PROP_ALARM_SOUND_CONFIG, PROP_ALARM_LIGHT_CONFIG):
        return bytes([0])  # pattern EMPTY
    return None


BATTERY_LOW_PCT = 15  # below this we set the BATTERY low flag unless battery_low is given


def decode_properties(payload: bytes):
    """Parse [propertyId][channel][value] triples. Stops at an unknown
    property, as Protect's own decoder does."""
    out, i = [], 0
    while i + 2 <= len(payload):
        pid, ch = payload[i], payload[i + 1]
        size = PROPERTY_SIZES.get(pid)
        if size is None:
            break
        i += 2
        if size == 0:
            size = payload[i]
            i += 1
        out.append((pid, ch, payload[i:i + size]))
        i += size
    return out


def encode_property_report(message_tag: int, props) -> bytes:
    body = b""
    for pid, ch, value in props:
        size = PROPERTY_SIZES[pid]
        if size == 0:  # dynamic: length-prefixed
            assert len(value) <= 237, (pid, value)
            body += bytes([pid, ch, len(value)]) + value
            continue
        assert len(value) == size, (pid, value)
        body += bytes([pid, ch]) + value
    return bytes([MSG_PROPERTY_REPORT, message_tag]) + body

BIND_HOST = "0.0.0.0"
BIND_PORT = sb_config.port("LORA_PORT")  # Protect dials 8571; the add-on redirects it here
CERT = sb_config.data_path("cert.pem")
KEY = sb_config.data_path("key.pem")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Our own self-assigned bridge id, returned verbatim in bridgeInfoGet's
# response. The real handshake() treats this as opaque (it only ever KDFs
# it together with the controller's anonymousDeviceId) - we fully control
# this value, it is not something we need to extract from anywhere.
BRIDGE_ID = str(uuid.uuid4())

with open(CERT, "rb") as f:
    _cert_pem = f.read()
_our_cert_x509 = crypto.load_certificate(crypto.FILETYPE_PEM, _cert_pem)
OUR_CERT_DER = crypto.dump_certificate(crypto.FILETYPE_ASN1, _our_cert_x509)


def _always_accept_verify_callback(conn, x509, errnum, errdepth, ok):
    """pyOpenSSL verify callback: unconditionally accept any client cert
    (self-signed, untrusted, whatever) so it's merely collected, never
    validated. Setting VERIFY_PEER (without VERIFY_FAIL_IF_NO_PEER_CERT)
    with this callback is what actually causes a CertificateRequest to be
    sent during the handshake, without rejecting what comes back."""
    return True


def make_ssl_context():
    ctx = SSL.Context(SSL.TLS_SERVER_METHOD)
    ctx.use_certificate_file(CERT)
    ctx.use_privatekey_file(KEY)
    ctx.set_verify(SSL.VERIFY_PEER, _always_accept_verify_callback)
    return ctx


DEBUG = sb_config.debug()


def log(msg):
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    print(f"{ts} {msg}", flush=True)


def parse_http_request(buf):
    """Return (headers_dict, method_line, remainder) once a full header block is seen, else None."""
    if b"\r\n\r\n" not in buf:
        return None
    head, remainder = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("utf-8", "replace").split("\r\n")
    method_line = lines[0]
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return headers, method_line, remainder


def ws_accept_key(client_key):
    sha1 = hashlib.sha1((client_key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(sha1).decode("ascii")


def build_handshake_response(headers):
    key = headers.get("sec-websocket-key", "")
    accept = ws_accept_key(key)
    protocol = headers.get("sec-websocket-protocol", "")
    chosen = "ucp4" if "ucp4" in protocol else (protocol.split(",")[0].strip() if protocol else "")
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
    )
    if chosen:
        resp += f"Sec-WebSocket-Protocol: {chosen}\r\n"
    # Deliberately NOT echoing Sec-WebSocket-Extensions (permessage-deflate) -
    # declining it means the client must send uncompressed frames, which we
    # can decode without implementing deflate.
    resp += "\r\n"
    return resp.encode("ascii"), chosen


def build_ws_frame(payload: bytes, opcode: int = 0x2) -> bytes:
    """Server->client frame, unmasked (RFC6455 doesn't require masking
    from server to client). opcode 0x2 = binary (what the real RPC traffic
    uses), 0x1 = text."""
    b0 = 0x80 | (opcode & 0x0F)
    length = len(payload)
    if length <= 125:
        header = bytes([b0, length])
    elif length <= 0xFFFF:
        header = bytes([b0, 126]) + struct.pack(">H", length)
    else:
        header = bytes([b0, 127]) + struct.pack(">Q", length)
    return header + payload


def parse_tagged_submessages(payload: bytes):
    """Split an RPC frame payload into (tag, flag, data) submessages, per the
    confirmed wire format: <tag:1><flag:1><reserved:4, zero><len:2 BE><data>."""
    msgs = []
    i = 0
    while i + 8 <= len(payload):
        tag = payload[i]
        flag = payload[i + 1]
        length = struct.unpack(">H", payload[i + 6:i + 8])[0]
        start = i + 8
        end = start + length
        if end > len(payload):
            break
        msgs.append((tag, flag, payload[start:end]))
        i = end
    return msgs


def build_tagged_submessage(tag: int, flag: int, data: bytes) -> bytes:
    return bytes([tag, flag, 0, 0, 0, 0]) + struct.pack(">H", len(data)) + data


def decode_ws_frames(buf, peer, on_text=None, on_binary=None, on_ping=None):
    """Decode as many complete WS frames as are present in buf. Returns leftover bytes."""
    while True:
        if len(buf) < 2:
            return buf
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        plen = b1 & 0x7F
        offset = 2
        if plen == 126:
            if len(buf) < offset + 2:
                return buf
            plen = struct.unpack(">H", buf[offset:offset + 2])[0]
            offset += 2
        elif plen == 127:
            if len(buf) < offset + 8:
                return buf
            plen = struct.unpack(">Q", buf[offset:offset + 8])[0]
            offset += 8
        mask_key = b""
        if masked:
            if len(buf) < offset + 4:
                return buf
            mask_key = buf[offset:offset + 4]
            offset += 4
        if len(buf) < offset + plen:
            return buf
        payload = buf[offset:offset + plen]
        if masked:
            payload = bytes(payload[i] ^ mask_key[i % 4] for i in range(len(payload)))
        buf = buf[offset + plen:]

        opname = {0x0: "continuation", 0x1: "text", 0x2: "binary", 0x8: "close",
                  0x9: "ping", 0xA: "pong"}.get(opcode, f"opcode={opcode:#x}")
        if opcode in (0x1,):
            try:
                text = payload.decode("utf-8", "replace")
            except Exception:
                text = repr(payload)
            if DEBUG:
                log(f"  [{peer}] WS frame fin={fin} op={opname} len={len(payload)} payload={text}")
            if on_text is not None:
                on_text(text)
        elif opcode == 0x2:
            if DEBUG:
                log(f"  [{peer}] WS frame fin={fin} op={opname} len={len(payload)} payload={payload!r}")
            if on_binary is not None:
                on_binary(payload)
        elif opcode == 0x8:
            code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else None
            reason = payload[2:].decode("utf-8", "replace") if len(payload) > 2 else ""
            log(f"  [{peer}] WS frame op=close code={code} reason={reason!r}")
        elif opcode == 0x9:
            # Protect pings every LORA_BRIDGE_PING_INTERVAL_MS and drops the link
            # with "Pong timeout for LoRa bridge" if no pong (RFC 6455: echo payload).
            if on_ping is not None:
                on_ping(payload)
        else:
            log(f"  [{peer}] WS frame fin={fin} op={opname} len={len(payload)}")


def dispatch_rpc(payload, peer, tls, handshake, nvr_client_cert_der):
    """Parse an incoming WS binary frame as a pair of tagged submessages
    (tag=1 header: action/id/type/timestamp, tag=2 body: params) and, for the
    three handshake methods we have ground-truthed, compute and send the real
    response in the same tagged-submessage shape."""
    submsgs = parse_tagged_submessages(payload)
    if len(submsgs) < 2:
        log(f"  [{peer}] RPC: expected >=2 tagged submessages, got {len(submsgs)}, ignoring")
        return
    header_tag, header_flag, header_data = submsgs[0]
    body_tag, body_flag, body_data = submsgs[1]
    if header_tag != 0x01 or body_tag != 0x02:
        log(f"  [{peer}] RPC: unexpected submessage tags {header_tag:#x}/{body_tag:#x}, ignoring")
        return
    try:
        header = json.loads(header_data)
        params = json.loads(body_data) if body_data else {}
    except Exception as e:
        log(f"  [{peer}] RPC: submessage JSON parse failed: {e!r}")
        return

    method = header.get("action")
    req_id = header.get("id")
    # Ground-truthed from service.js module 742072 ("devices.loraBridges"):
    # the full RPC schema table is bridgeInfoGet/keyExchange/authorize (handshake,
    # already handled above) plus discoveryStart (request {} -> response {},
    # sent by onBridgeConnect right after a successful handshake), addDevice
    # ({mac,key,fallbackKey?} -> {}), removeDevice ({mac} -> {}), and sendMessage
    # ({mac,data,duty,ack,timeout} -> {}). Only discoveryStart is implemented so
    # far - it's a pure ack, no crypto/state needed to unblock the flow and see
    # what the NVR does next (module 517281's onBridgeConnect awaits it, then
    # calls connectDevices/updateAndNotify on its existing device list, so
    # nothing else should be required from us until we announce a device via a
    # discoveryResult *event*, which is a separate send-direction mechanism).
    if method not in (
        "bridgeInfoGet", "keyExchange", "authorize", "discoveryStart",
        "addDevice", "sendMessage", "removeDevice",
    ):
        log(f"  [{peer}] RPC: action={method!r} not handled, no reply sent")
        return

    sendmessage_reply_event = None
    try:
        if method == "bridgeInfoGet":
            result = handshake.handle_bridge_info_get(params)
        elif method == "keyExchange":
            result = handshake.handle_key_exchange(params)
        elif method == "discoveryStart":
            result = {}
        elif method == "addDevice":
            # Ground-truthed live from the real NVR (2026-12-25) after adopting
            # the synthetic USL-Entry device: request body was exactly
            # {"mac": "DEADBEEF0001", "key": "<64 hex chars>"} - no fallbackKey
            # this time. Schema per module 742072 is response: z.object({}), a
            # pure ack - no crypto/state needed to unblock the flow.
            log(f"  [{peer}] RPC: addDevice params mac={params.get('mac')!r} "
                f"key={params.get('key')!r} fallbackKey={params.get('fallbackKey')!r}")
            _set_held(peer, params.get("mac"), True)
            # connectDevice() sends fallbackKey=credentials[64:] only once the
            # device holds ECDH-derived credentials, i.e. after ADOPT_RESPONSE.
            if params.get("fallbackKey") and _load_sensors().get(
                    _norm_mac(params.get("mac")), {}).get("pending"):
                set_sensor_state(params.get("mac"), adopted=True, pending=False)
                # Protect's post-adoption sync never asks for battery or
                # entry state, so send the current values once it settles.
                threading.Timer(5, push_property_report, args=(params.get("mac"),)).start()
            result = {}
        elif method == "removeDevice":
            # Ground-truthed from service.js module 742072's connectDevice():
            # when deviceAdopt() reconnects the device with new credentials
            # (the ECDH-derived shared secret), it first calls
            # disconnectDeviceUncontrolled(), which sends removeDevice as a
            # real bridgeRequest() the NVR awaits a reply for - THEN, after
            # that reply arrives, it proceeds to a second addDevice RPC with
            # key=credentials[0:64], fallbackKey=credentials[64:128] (the
            # derived secret, hex, split into two 32-byte halves). This is
            # NOT the NVR giving up on the device - it's a normal mid-flow
            # teardown/reconnect step. Previously unhandled (fell into the
            # "not handled, no reply sent" branch), which left the NVR's
            # await on this RPC hanging forever and stalled the whole
            # adoption flow right after ADOPT_RESPONSE - this was bug #3.
            # Schema per module 742072 is response: z.object({}), a pure ack.
            # Also sent when the sensor is moved to another gateway: stop
            # forwarding its reports until Protect adds it back.
            log(f"  [{peer}] RPC: removeDevice params mac={params.get('mac')!r}")
            _set_held(peer, params.get("mac"), False)
            result = {}
        elif method == "sendMessage":
            # Ground-truthed live from the real NVR (2026-12-25), sent right
            # after addDevice - a downlink command to the newly-adopted device:
            # {"mac", "data" (hex-encoded LoRa application message, NOT
            # encrypted at this layer - see module 70666), "duty": bool,
            # "ack": bool, "timeout": ms}. Schema per module 742072 is
            # response: z.object({}), a pure RPC-level ack.
            #
            # IMPORTANT: acking the RPC is not enough. module 3391's
            # deviceAdopt() is actually awaiting a *messageReceived event*
            # with a matching messageTag carrying the application-layer
            # reply (ADOPT_RESPONSE, then later DEVICE_INFO_REPORT) - its
            # responsePromises map (module ~9665869's onDeviceMessage) is
            # keyed on messageTag, resolved generically regardless of
            # messageId. Without that event, deviceAdopt's await times out
            # and the NVR reverts the device to pending adoption - this was
            # bug #2 ("it went back to pending adoption").
            data_hex = params.get("data") or ""
            log(f"  [{peer}] RPC: sendMessage params mac={params.get('mac')!r} "
                f"duty={params.get('duty')!r} ack={params.get('ack')!r} "
                f"timeout={params.get('timeout')!r} data_len={len(data_hex)}")
            result = {}
            try:
                raw = bytes.fromhex(data_hex)
                msg_id, msg_tag = decode_message_header(raw)
                if msg_id == MSG_ADOPT_REQUEST:
                    req = decode_adopt_request(raw[2:])
                    log(f"  [{peer}] LORA: decoded ADOPT_REQUEST tag={msg_tag} "
                        f"networkId={req['networkId']} "
                        f"gatewayPublicKey={req['gatewayPublicKey'].hex()}")
                    device_priv = PrivateKey.generate()
                    device_fallback_priv = PrivateKey.generate()
                    device_pub = bytes(device_priv.public_key)
                    device_fallback_pub = bytes(device_fallback_priv.public_key)
                    resp = encode_adopt_response(msg_tag, device_pub, device_fallback_pub)
                    # A fresh adoption is a fresh boot: UPTIME counts from here.
                    set_sensor_state(params.get("mac"), pending=True, booted_at=time.time())
                    sendmessage_reply_event = {
                        "mac": _colon_mac(params.get("mac")),
                        "data": resp.hex(),
                        "signal": {"rssi": -60, "snr": 10},
                    }
                    log(f"  [{peer}] LORA: built ADOPT_RESPONSE tag={msg_tag} "
                        f"devicePublicKey={device_pub.hex()} "
                        f"deviceFallbackPublicKey={device_fallback_pub.hex()}")
                elif msg_id == MSG_DEVICE_INFO_REQUEST:
                    mac_hex = _norm_mac(params.get("mac"))
                    sysid = _sensor_sysid(mac_hex)
                    anon_id = hashlib.sha256(mac_hex.encode("ascii")).digest()[:16]
                    fw_maj, fw_min, fw_pat, fw_bld = sensor_fw_version(mac_hex)
                    report = encode_device_info_report(
                        msg_tag,
                        device_type=sysid,
                        fw_major=fw_maj, fw_minor=fw_min, fw_patch=fw_pat,
                        fw_build_id=fw_bld,
                        hw_revision=1,
                        anonymous_device_id=anon_id,
                        supported_message_ids=SUPPORTED_MESSAGE_IDS,
                        supported_properties=supported_properties(sysid),
                    )
                    set_sensor_state(mac_hex, profile_sig=profile_signature(sysid))
                    sendmessage_reply_event = {
                        "mac": _colon_mac(params.get("mac")),
                        "data": report.hex(),
                        "signal": {"rssi": -60, "snr": 10},
                    }
                    log(f"  [{peer}] LORA: built DEVICE_INFO_REPORT tag={msg_tag} "
                        f"sysId={sysid} anonymousDeviceId={anon_id.hex()}")
                elif msg_id == MSG_FACTORY_RESET:
                    # Protect's unadopt path publishes FACTORY_RESET with
                    # expectDeviceResponse:false, then disconnects the device.
                    log(f"  [{peer}] LORA: FACTORY_RESET tag={msg_tag} -> sensor unadopted")
                    set_sensor_state(params.get("mac"), adopted=False, pending=False)
                    siren.stop(_norm_mac(params.get("mac")))
                elif msg_id in (MSG_FIRMWARE_UPDATE_START, MSG_FIRMWARE_CHUNK_RESPONSE):
                    resp = handle_firmware_message(params.get("mac"), msg_id, msg_tag, raw[2:])
                    sendmessage_reply_event = {
                        "mac": _colon_mac(params.get("mac")),
                        "data": resp.hex(),
                        "signal": {"rssi": -60, "snr": 10},
                    }
                elif msg_id in (MSG_PROPERTY_REQUEST, MSG_PROPERTY_SET, MSG_PING_REQUEST):
                    mac = params.get("mac")
                    if msg_id == MSG_PING_REQUEST:
                        resp = bytes([MSG_PING_RESPONSE, msg_tag]) + raw[2:]
                        log(f"  [{peer}] LORA: PING_REQUEST tag={msg_tag} -> PING_RESPONSE")
                    elif msg_id == MSG_PROPERTY_REQUEST:
                        wanted = list(raw[2:])
                        channels = sensor_profile(_sensor_sysid(mac))["props"]
                        props = []
                        for pid in wanted:
                            if pid not in channels:
                                log(f"  [{peer}] LORA: PROPERTY_REQUEST asks unsupported property {pid}, skipped")
                                continue
                            if pid == PROP_BUTTON_PRESSED and not _load_sensors().get(
                                    _norm_mac(mac), {}).get("button_at"):
                                continue  # Protect raises any reported instant as a press
                            props += [(pid, ch, _default_property_value(mac, pid, ch))
                                      for ch in range(channels[pid])]
                        resp = encode_property_report(msg_tag, props)
                        log(f"  [{peer}] LORA: PROPERTY_REQUEST tag={msg_tag} ids={wanted} "
                            f"-> PROPERTY_REPORT {resp[2:].hex()}")
                    else:
                        # Every PROPERTY_SET caller only awaits resolution
                        # (deviceRequest resolves on any reply with the tag),
                        # so echo the applied values as a PROPERTY_REPORT:
                        # that both resolves and updates Protect's state.
                        # The smoke commands have no decoder in module
                        # 192795, so they are applied to SMOKE_STATUS and
                        # that is reported instead of an echo.
                        props = decode_properties(raw[2:])
                        entry = _load_sensors().get(_norm_mac(mac), {})
                        stored = dict(entry.get("props", {}))
                        smoke = {}
                        glass_cleared = False
                        for pid, ch, value in props:
                            if pid == PROP_GLASS_BREAK_CLEAR:
                                # clearGlassBreak: a momentary command. Protect
                                # then PROPERTY_REQUESTs GLASS_BREAK_DETECTED and
                                # throws "not cleared" unless it reads 0, so the
                                # clear wins even if HA is still on.
                                if value[0] & 0x01:
                                    glass_cleared = True
                                if value[0] & 0x02:
                                    log(f"  [{peer}] LORA: GLASS_BREAK_CLEAR requestSupport ignored "
                                        f"(no audio capture)")
                            elif pid in SMOKE_COMMAND_PROPS:
                                on = bool(value[0] & 1)
                                smoke[{PROP_SMOKE_ALARM_SILENCE: "alarm_silenced",
                                       PROP_SMOKE_TROUBLE_SILENCE: "trouble_hushed",
                                       PROP_SMOKE_TEST: "smoke_testing"}[pid]] = on
                            elif pid not in (PROP_ALARM_SOUND_CONTROL, PROP_ALARM_LIGHT_CONTROL):
                                # Siren controls are momentary commands, not settings.
                                stored[str(pid) if ch == 0 else f"{pid}.{ch}"] = value.hex()
                                if pid == PROP_GLASS_BREAK_CONFIG and not value[0] & 0x01:
                                    # Disarmed (WHEN_ARMED): a deaf sensor drops
                                    # its latch, so arming never fires a stale alarm.
                                    glass_cleared = True
                        latch = {"glass_break_latched": False} if glass_cleared else {}
                        set_sensor_state(mac, props=stored, **smoke, **latch)
                        if (_sensor_sysid(mac) == SIREN_SYSID and sensor_online(mac)
                                and any(p[0] in SIREN_PROPS for p in props)):
                            dev = ha_link.linked_device(mac)
                            siren.handle_set(_norm_mac(mac), dev["roles"] if dev else {},
                                             props, stored,
                                             volumes=dev.get("volumes") if dev else None,
                                             colors=dev.get("colors") if dev else None,
                                             intervals=dev.get("intervals") if dev else None)
                        echo = [p for p in props if p[0] not in SMOKE_COMMAND_PROPS
                                and p[0] != PROP_GLASS_BREAK_CLEAR]
                        if any(p[0] == PROP_GLASS_BREAK_CLEAR for p in props):
                            echo.append((PROP_GLASS_BREAK_DETECTED, 0,
                                         _default_property_value(mac, PROP_GLASS_BREAK_DETECTED)))
                        if smoke:
                            echo.append((PROP_SMOKE_STATUS, 0, _default_property_value(mac, PROP_SMOKE_STATUS)))
                        if smoke.get("smoke_testing"):
                            threading.Timer(SMOKE_TEST_SECONDS, _end_smoke_test, args=(mac,)).start()
                        # A real sensor applies new config at once: a detector
                        # or reading switched on reports its current state, a
                        # new threshold re-evaluates the reading's flags.
                        set_cfgs = {pid for pid, _, _ in props}
                        affected = [d for d, c in CONFIG_OF.items()
                                    if c in set_cfgs and d in sensor_profile(_sensor_sysid(mac))["props"]]
                        if affected and sensor_online(mac):
                            threading.Timer(1, push_property_report,
                                            args=(mac, [PROP_UPTIME] + affected)).start()
                        resp = encode_property_report(msg_tag, echo)
                        log(f"  [{peer}] LORA: PROPERTY_SET tag={msg_tag} "
                            f"{[(p, c, v.hex()) for p, c, v in props]} -> echo PROPERTY_REPORT")
                    if not sensor_online(mac):
                        # A dead sensor is silent. A PROPERTY_SET is still
                        # kept above, so the setting applies when it returns.
                        log(f"  [{peer}] LORA: {_norm_mac(mac)} is offline (HA entities "
                            f"unavailable), reply withheld")
                    else:
                        sendmessage_reply_event = {
                            "mac": _colon_mac(params.get("mac")),
                            "data": resp.hex(),
                            "signal": {"rssi": -60, "snr": 10},
                        }
                else:
                    log(f"  [{peer}] LORA: unhandled messageId={msg_id} tag={msg_tag}, "
                        f"ack-only (no messageReceived event sent)")
            except Exception as e:
                log(f"  [{peer}] LORA: failed to decode/handle sendMessage data: {e!r}")
        else:  # authorize
            result, controller_secret_plaintext, verify_error = handshake.handle_authorize(
                params, nvr_client_cert_der
            )
            secret = "<redacted>" if controller_secret_plaintext else None
            if DEBUG and controller_secret_plaintext:
                secret = controller_secret_plaintext.hex()
            log(f"  [{peer}] RPC: authorize - controller secret={secret} "
                f"verify_error={verify_error!r}")
    except Exception as e:
        log(f"  [{peer}] RPC: {method} handler raised {e!r}")
        return

    # Ground-truthed from service.js module 909602's UCP4.sendResponse(id, body,
    # error=null, errorCode=0) -> sendSafe("response", {id, error, errorCode}, body)
    # -> send() header = {...that, id, type: "response", timestamp}. Note there is
    # NO "action" field on a response header - that was always wrong, response
    # correlation is purely by "id".
    reply_header = {
        "id": req_id,
        "error": None,
        "errorCode": 0,
        "type": "response",
        "timestamp": int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000),
    }
    reply_payload = (
        build_tagged_submessage(0x01, 0x01, json.dumps(reply_header).encode("utf-8"))
        + build_tagged_submessage(0x02, 0x01, json.dumps(result).encode("utf-8"))
    )
    frame = build_ws_frame(reply_payload, opcode=0x2)
    try:
        _retry_ssl_io(lambda: tls.sendall(frame))
        if DEBUG:
            log(f"  [{peer}] RPC: {method} -> sent reply header={reply_header} body={result}")
        else:
            log(f"  [{peer}] RPC: {method} -> sent reply")
    except Exception as e:
        log(f"  [{peer}] RPC: failed to send {method} reply: {e!r}")
        return

    if method == "discoveryStart":
        for body in discovery_results():
            try:
                event_frame = build_event_frame("discoveryResult", body)
                _retry_ssl_io(lambda: tls.sendall(event_frame))
                log(f"  [{peer}] EVENT: sent discoveryResult body={body}")
            except Exception as e:
                log(f"  [{peer}] EVENT: failed to send discoveryResult: {e!r}")

    if method == "sendMessage" and sendmessage_reply_event is not None:
        # The application-layer reply to whatever LoRa message was decoded
        # above (ADOPT_RESPONSE or DEVICE_INFO_REPORT) - sent as a
        # messageReceived event per module 456199's event schema
        # ({data, mac, signal}), AFTER the sendMessage RPC's own {} ack, so
        # it resolves deviceAdopt's responsePromises-keyed await.
        try:
            event_frame = build_event_frame("messageReceived", sendmessage_reply_event)
            _retry_ssl_io(lambda: tls.sendall(event_frame))
            if DEBUG:
                log(f"  [{peer}] EVENT: sent messageReceived body={sendmessage_reply_event}")
            else:
                log(f"  [{peer}] EVENT: sent messageReceived")
        except Exception as e:
            log(f"  [{peer}] EVENT: failed to send messageReceived: {e!r}")


def build_event_frame(name: str, body: dict) -> bytes:
    """Ground-truthed from service.js module 909602's UCP4.sendEvent(name, body)
    -> sendSafe("event", {name}, body) -> send() header =
    {name, id: randomUUID(), type: "event", timestamp}. This is the bridge's
    push direction (not a request/response pair) - used for discoveryResult
    and messageReceived per module 456199's onBridgeEvent dispatch table."""
    header = {
        "name": name,
        "id": str(uuid.uuid4()),
        "type": "event",
        "timestamp": int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000),
    }
    payload = (
        build_tagged_submessage(0x01, 0x01, json.dumps(header).encode("utf-8"))
        + build_tagged_submessage(0x02, 0x01, json.dumps(body).encode("utf-8"))
    )
    return build_ws_frame(payload, opcode=0x2)


# discoveryResult body, from service.js module 456199's event schema table:
# {adopted: bool, networkId?: number, mac: string, signal: {rssi, snr},
# ssid: number}. "ssid" is NOT a Wi-Fi SSID: it is the sensor's sysId, looked
# up in SENSOR_TYPES (module 38067) by onDeviceDiscovery; an unknown value is
# logged as "Unknown LoRa device discovered" and dropped.

# --- unsolicited reports -------------------------------------------------
# pyOpenSSL Connections are not safe for concurrent send/recv from different
# threads, so other threads never write to a link: they queue frames, and the
# link's own handler thread sends them between reads.
_links = []  # [{"peer", "queue", "handshake", "held", "announced"}], most recent last
_links_lock = threading.Lock()


def _set_held(peer, mac, held):
    """Track which sensors Protect has given this link. Protect sends
    addDevice for every sensor it routes through a bridge (including on each
    reconnect) and removeDevice when it moves one away, e.g. when the user
    locks the sensor to another gateway (service.js assignDeviceBridge ->
    loraBridge.device.connect -> removeDevice old, addDevice new). A real
    gateway only forwards traffic for sensors it holds keys for."""
    mac = _norm_mac(mac)
    with _links_lock:
        for l in _links:
            if l["peer"] == peer:
                (l["held"].add if held else l["held"].discard)(mac)

# Properties pushed when sensor state changes: the type's "report" list
# plus UPTIME and BATTERY. Protect applies a PROPERTY_REPORT from any
# messageReceived; tag 0 skips its request lookup (service.js: ue = se &&
# responsePromises.get(se)), so it is handled as an unsolicited report.
# UPTIME is included so it only ever moves forward.
def state_report_props(mac):
    return [PROP_UPTIME, PROP_BATTERY] + sensor_profile(_sensor_sysid(mac))["report"]


def _colon_mac(mac):
    m = _norm_mac(mac)
    return ":".join(m[i:i + 2] for i in range(0, 12, 2))


def push_property_report(mac, prop_ids=None):
    """Queue an unsolicited PROPERTY_REPORT for mac on the newest
    authorised link that holds it. Returns the peer, or None."""
    mac = _norm_mac(mac)
    channels = sensor_profile(_sensor_sysid(mac))["props"]
    wanted = prop_ids or state_report_props(mac)
    full = set(state_report_props(mac)) <= set(wanted)
    entry = _load_sensors().get(mac, {})
    # A reading switched off in Protect is not measured, so not reported.
    props = [(pid, ch, _default_property_value(mac, pid, ch))
             for pid in wanted
             for ch in range(channels.get(pid, 1))
             if pid not in READING_PROPS or _detection_enabled(entry, pid, ch)]
    report = encode_property_report(0, props)
    frame = build_event_frame("messageReceived", {
        "mac": _colon_mac(mac),
        "data": report.hex(),
        "signal": {"rssi": -60, "snr": 10},
    })
    with _links_lock:
        live = [l for l in _links
                if l["handshake"].shared_secret is not None and mac in l["held"]]
        link = live[-1] if live else None
    if link is None:
        log(f"  push {mac}: not held by any authorised link "
            f"(not added, or moved to another gateway), report dropped")
        return None
    link["queue"].put(frame)
    if full:
        _last_full_report[mac] = time.monotonic()
    log(f"  push {mac} -> {link['peer']}: PROPERTY_REPORT tag=0 {report.hex()}")
    return link["peer"]


_last_full_report = {}
HEARTBEAT_CHECK_S = 5

# HA-linked sensors whose defining entities are all unavailable, or whose HA
# can't be reached (ha_link decides). They send nothing, so Protect marks them
# offline after 3 report intervals, as it would a dead sensor.
_offline = set()


def sensor_online(mac):
    return _norm_mac(mac) not in _offline


def _on_ha_availability(mac, online):
    mac = _norm_mac(mac)
    if online:
        _offline.discard(mac)
        # Back: report current state at once rather than at the next interval.
        _last_full_report.pop(mac, None)
    else:
        _offline.add(mac)
HEARTBEAT_RETRY_S = 30


def _report_props_snapshot(mac):
    """What an unsolicited report would carry for each state property, for
    telling which ones a state change actually moved. A reading counts only
    by its threshold flags: a real sensor sends analog values on its report
    interval and reports early only when a threshold is crossed."""
    channels = sensor_profile(_sensor_sysid(mac))["props"]
    snap = {}
    for pid in state_report_props(mac):
        if pid == PROP_UPTIME:
            continue
        for ch in range(channels.get(pid, 1)):
            v = _default_property_value(mac, pid, ch)
            snap[(pid, ch)] = v[-1:] if pid in READING_PROPS else v
    return snap


def _heartbeat_loop():
    """Every adopted sensor sends its full state once per REPORT_INTERVAL,
    the interval Protect configured (default 300 s). Protect's WebSocket pings
    only keep the gateway link alive; without these reports Protect marks a
    sensor offline after 3 intervals. Covers HA-linked and test sensors."""
    while True:
        time.sleep(HEARTBEAT_CHECK_S)
        try:
            now = time.monotonic()
            for dev in all_sensors():
                mac = dev["mac"]
                if not sensor_adopted(mac) or not sensor_online(mac):
                    continue
                interval = report_interval(mac)
                if now - _last_full_report.get(mac, float("-inf")) >= interval:
                    if push_property_report(mac) is None:
                        # Not held yet (link still coming up after a
                        # restart): try again shortly, not every check.
                        _last_full_report[mac] = now - interval + HEARTBEAT_RETRY_S
        except Exception as e:
            log(f"  heartbeat error: {e!r}")


ANNOUNCE_POLL_S = 3
ANNOUNCE_REPEAT_S = 30


def _announce_new_devices_loop():
    """Push discoveryResult for published-but-unadopted devices without
    waiting for Protect's discoveryStart. service.js 7.4.119 onBridgeEvent ->
    onDeviceDiscovery has no "scan active" gate: any valid discoveryResult on
    an authorised bridge link creates the pending device and bumps lastSeen.
    Observed: the Protect UI drops a pending sensor a few minutes after its
    last discoveryResult (DB row kept), so a newly published device is sent
    within ANNOUNCE_POLL_S and then repeated every ANNOUNCE_REPEAT_S until
    adopted. Unpublishing stops the repeats, so it falls out of the list."""
    import time
    while True:
        time.sleep(ANNOUNCE_POLL_S)
        try:
            pending = [b for b in discovery_results() if not b["adopted"]]
            now = time.time()
            with _links_lock:
                links = [l for l in _links if l["handshake"].shared_secret is not None]
            for link in links:
                last = link["announced"]
                for mac in list(last):
                    if mac not in {_norm_mac(b["mac"]) for b in pending}:
                        del last[mac]
                for body in pending:
                    mac = _norm_mac(body["mac"])
                    if now - last.get(mac, 0) < ANNOUNCE_REPEAT_S:
                        continue
                    first = mac not in last
                    last[mac] = now
                    link["queue"].put(build_event_frame("discoveryResult", body))
                    if first:
                        log(f"  announce {mac} -> {link['peer']}: discoveryResult body={body} "
                            f"(repeating every {ANNOUNCE_REPEAT_S}s until adopted)")
        except Exception as e:
            log(f"  announce loop error: {e!r}")


CONTROL_HOST, CONTROL_PORT = "127.0.0.1", sb_config.port("CONTROL_PORT")
CONTROL_FIELDS = {
    "entry_open": bool, "tamper": bool, "battery": int, "battery_low": bool,
    "motion": bool, "leak": bool, "leak_ext": bool, "temp": float, "humidity": int,
    "smoke": bool, "co": bool, "smoke_value": int, "co_value": int,
    "smoke_fault": bool, "co_fault": bool, "smoke_clean": bool, "smoke_eol": bool,
    "light": int, "button": bool, "glass_break": bool,
}
SMOKE_TEST_SECONDS = 15


def apply_sensor_fields(mac, fields):
    """Store state fields, adding what follows from them: the onset time of
    a motion event, the end of an alarm silence once the alarm clears, and
    the instant of a button press. Returns the properties to push."""
    fields = dict(fields)
    entry = _load_sensors().get(_norm_mac(mac), {})
    before = _report_props_snapshot(mac)
    push = []
    if fields.pop("button", False):
        # Seconds since the sensor booted, strictly increasing so Protect
        # never drops it as a resend.
        up = int(time.time() - entry.get("booted_at", _START or time.time()))
        fields["button_at"] = max(up, int(entry.get("button_at", 0)) + 1)
        push = [PROP_BUTTON_PRESSED]
    if fields.get("motion") and not entry.get("motion"):
        fields["motion_at"] = int(time.time())
    if (fields.get("glass_break") and entry.get("glass_break") is False
            and _detection_enabled(entry, PROP_GLASS_BREAK_DETECTED)):
        # An off -> on edge while enabled latches the alarm until Protect
        # clears it. A first reading (no previous value) never latches, nor
        # does one while Protect has detection off (disarmed, WHEN_ARMED).
        fields["glass_break_latched"] = True
    if ("smoke" in fields or "co" in fields) and not (
            fields.get("smoke", entry.get("smoke")) or fields.get("co", entry.get("co"))):
        fields["alarm_silenced"] = False
    set_sensor_state(mac, **fields)
    after = _report_props_snapshot(mac)
    moved = sorted({pid for key, pid in ((k, k[0]) for k in after) if before.get(key) != after[key]})
    if moved or push:
        push = [PROP_UPTIME] + moved + push
    return push


def _end_smoke_test(mac):
    set_sensor_state(mac, smoke_testing=False)
    push_property_report(mac, [PROP_SMOKE_STATUS])


class _ControlHandler(BaseHTTPRequestHandler):
    """Localhost-only: POST /sensors/<MAC> with any CONTROL_FIELDS, e.g.
    {"motion": true} or {"leak_ext": true, "temp": 18.5} or {"co": true},
    updates sensor state and pushes a report. GET /sensors returns
    lora_sensors.json."""

    def _reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.rstrip("/") == "/sensors":
            return self._reply(200, _load_sensors())
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        parts = self.path.strip("/").split("/")
        if len(parts) != 2 or parts[0] != "sensors":
            return self._reply(404, {"error": "not found"})
        mac = _norm_mac(parts[1])
        if mac not in _load_sensors():
            return self._reply(404, {"error": f"unknown sensor {mac}"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            fields = {k: CONTROL_FIELDS[k](v) for k, v in body.items() if k in CONTROL_FIELDS}
        except (ValueError, TypeError) as e:
            return self._reply(400, {"error": str(e)})
        # No fields: send a full report now. Otherwise only what a real
        # sensor would send at once (events, battery, threshold crossings);
        # analog changes wait for the next interval report.
        push = apply_sensor_fields(mac, fields) if fields else None
        if not sensor_online(mac):
            return self._reply(503, {"mac": mac, "set": fields, "pushed_to": None,
                                     "error": "offline: its HA entities are unavailable"})
        if push == []:
            return self._reply(200, {"mac": mac, "set": fields, "pushed_to": None,
                                     "deferred_to_interval_report": True})
        peer = push_property_report(mac, push)
        self._reply(200 if peer else 503, {"mac": mac, "set": fields, "pushed_to": peer})

    def log_message(self, fmt, *args):
        log(f"  control: {fmt % args}")


def start_control_server():
    srv = ThreadingHTTPServer((CONTROL_HOST, CONTROL_PORT), _ControlHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"control endpoint on http://{CONTROL_HOST}:{CONTROL_PORT}/sensors/<MAC>")


def all_sensors():
    """Every sensor we present: published SuperBridge devices, then test sensors."""
    return ha_link.linked_devices() + ha_link.test_sensors()


def _sensor_sysid(mac):
    mac = _norm_mac(mac)
    dev = next((d for d in all_sensors() if d["mac"] == mac), None)
    return dev["sysid"] if dev else DEFAULT_SYSID


def discovery_results():
    """Every published, linkable SuperBridge device (entity_map.json) and
    test sensor, each with its adoption state."""
    bodies = []
    for dev in all_sensors():
        bodies.append({"adopted": sensor_adopted(dev["mac"]), "mac": _colon_mac(dev["mac"]),
                       "signal": {"rssi": -60, "snr": 10}, "ssid": dev["sysid"]})
    return bodies


def _on_ha_change(mac, fields):
    push = apply_sensor_fields(mac, fields)
    if push and sensor_adopted(mac) and sensor_online(mac):
        push_property_report(mac, push)


def _resync_changed_profiles():
    """An adopted sensor whose advertised properties changed since Protect
    last read its DEVICE_INFO_REPORT is given a fresh boot: its UPTIME goes
    back, which Protect treats as a reboot and answers with a property sync
    that includes DEVICE_INFO (service.js onDeviceMessage, UPTIME case)."""
    data = _load_sensors()
    for dev in all_sensors():
        entry = data.get(dev["mac"], {})
        sig = profile_signature(dev["sysid"])
        if entry.get("adopted") and entry.get("profile_sig") != sig:
            log(f"  {dev['mac']}: advertised properties changed, rebooting it so Protect re-reads them")
            set_sensor_state(dev["mac"], booted_at=time.time(), button_at=0, profile_sig=sig)


def _retry_ssl_io(fn):
    """pyOpenSSL raises SSL.WantReadError/WantWriteError when the
    underlying blocking socket's single read/write didn't fully satisfy
    the TLS record in flight (e.g. mid-handshake renegotiation-ish
    retries); just retry until it either succeeds or raises something
    else / times out via the socket's own timeout."""
    while True:
        try:
            return fn()
        except (SSL.WantReadError, SSL.WantWriteError):
            continue


def handle(conn, addr):
    peer = f"{addr[0]}:{addr[1]}"
    log(f"=== TCP connect from {peer} ===")
    ctx = make_ssl_context()
    tls = SSL.Connection(ctx, conn)
    tls.set_accept_state()
    try:
        _retry_ssl_io(tls.do_handshake)
    except Exception as e:
        log(f"  [{peer}] TLS handshake failed: {e!r}")
        try:
            tls.close()
        except Exception:
            pass
        return

    handshake = bridge_handshake.BridgeHandshake(bridge_id=BRIDGE_ID, our_cert_der=OUR_CERT_DER)
    nvr_client_cert_der = None

    try:
        log(f"  [{peer}] TLS OK: version={tls.get_protocol_version_name()} cipher={tls.get_cipher_name()}")
        try:
            peer_x509 = tls.get_peer_certificate()
            if peer_x509 is not None:
                nvr_client_cert_der = crypto.dump_certificate(crypto.FILETYPE_ASN1, peer_x509)
                log(f"  [{peer}] client offered cert: yes, {len(nvr_client_cert_der)} bytes DER, "
                    f"subject={peer_x509.get_subject()}")
            else:
                log(f"  [{peer}] client offered cert: none")
        except Exception as e:
            log(f"  [{peer}] get_peer_certificate() raised: {e!r}")

        IDLE_TIMEOUT = 120  # Protect keeps the link alive with WS pings
        tls.settimeout(IDLE_TIMEOUT)
        total = b""
        upgraded = False
        ws_buf = b""
        last_rx = time.monotonic()
        while True:
            # Send queued unsolicited frames from this thread (see _links).
            while upgraded:
                try:
                    frame = link["queue"].get_nowait()
                except queue.Empty:
                    break
                try:
                    _retry_ssl_io(lambda: tls.sendall(frame))
                except Exception as e:
                    log(f"  [{peer}] failed to send queued frame: {e!r}")
            if tls.pending() == 0:
                ready, _, _ = select.select([conn], [], [], 1.0)
                if not ready:
                    if time.monotonic() - last_rx > IDLE_TIMEOUT:
                        log(f"  [{peer}] idle timeout, {len(total)} bytes received total")
                        break
                    continue
            try:
                chunk = _retry_ssl_io(lambda: tls.recv(4096))
            except socket.timeout:
                log(f"  [{peer}] idle timeout, {len(total)} bytes received total")
                break
            except SSL.ZeroReturnError:
                log(f"  [{peer}] peer closed (TLS close_notify), {len(total)} bytes received total")
                break
            except Exception as e:
                log(f"  [{peer}] recv() raised: {e!r}")
                break
            if not chunk:
                log(f"  [{peer}] peer closed, {len(total)} bytes received total")
                break
            total += chunk
            last_rx = time.monotonic()

            if not upgraded:
                log(f"  [{peer}] recv {len(chunk)} bytes (pre-upgrade): {chunk!r}")
                parsed = parse_http_request(total)
                if parsed is None:
                    continue
                headers, method_line, remainder = parsed
                log(f"  [{peer}] --- HTTP upgrade request: {method_line} ---")
                for k, v in headers.items():
                    log(f"  [{peer}]   {k}: {v}")
                log(f"  [{peer}] --- end headers (x-mode={'present:' + headers.get('x-mode') if 'x-mode' in headers else 'ABSENT'}) ---")
                resp, chosen = build_handshake_response(headers)
                try:
                    _retry_ssl_io(lambda: tls.sendall(resp))
                    log(f"  [{peer}] sent 101 Switching Protocols, subprotocol={chosen!r} (declined permessage-deflate)")
                except Exception as e:
                    log(f"  [{peer}] failed to send handshake response: {e!r}")
                    break
                upgraded = True
                link = {"peer": peer, "queue": queue.Queue(), "handshake": handshake,
                        "held": set(), "announced": {}}
                with _links_lock:
                    _links.append(link)
                ws_buf = remainder
                on_binary = lambda p: dispatch_rpc(p, peer, tls, handshake, nvr_client_cert_der)

                def on_ping(p):
                    pong = build_ws_frame(p, opcode=0xA)
                    try:
                        _retry_ssl_io(lambda: tls.sendall(pong))
                    except Exception as e:
                        log(f"  [{peer}] failed to send pong: {e!r}")
                if ws_buf:
                    ws_buf = decode_ws_frames(ws_buf, peer, on_binary=on_binary, on_ping=on_ping)
            else:
                ws_buf += chunk
                ws_buf = decode_ws_frames(ws_buf, peer, on_binary=on_binary, on_ping=on_ping)
    finally:
        with _links_lock:
            _links[:] = [l for l in _links if l["peer"] != peer]
        try:
            tls.close()
        except Exception:
            pass
        log(f"  [{peer}] connection closed")


def main():
    global _START
    import time
    _START = time.time()
    _resync_changed_profiles()
    _resolve_captured_firmware()
    start_control_server()
    ha_link.HALink(current=lambda mac: _load_sensors().get(_norm_mac(mac), {}),
                   on_change=_on_ha_change, on_availability=_on_ha_availability,
                   log=log).start()
    threading.Thread(target=_announce_new_devices_loop, daemon=True).start()
    threading.Thread(target=_heartbeat_loop, daemon=True).start()
    # Protect's HA integration re-imports adopted sensors; disable those copies.
    ha_registry.start(log)
    siren.start(log)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((BIND_HOST, BIND_PORT))
    srv.listen(5)
    log(f"lora_gateway listening on {BIND_HOST}:{BIND_PORT} "
        f"(TLS via pyOpenSSL, self-signed, VERIFY_PEER/always-accept, bridge_id={BRIDGE_ID}, "
        f"handles bridgeInfoGet/keyExchange/authorize with real crypto)")
    while True:
        conn, addr = srv.accept()
        t = threading.Thread(target=handle, args=(conn, addr), daemon=True)
        t.start()


if __name__ == "__main__":
    main()
