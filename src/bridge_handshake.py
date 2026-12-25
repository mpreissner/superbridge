"""Bridge-side (server-side) SuperLink/Thread-bridge adoption handshake.

Controller (NVR) is the WS client; we (the bridge) are the WS server on
:8571. The controller drives the sequence with three RPCs, in order:

  1. bridgeInfoGet {}              -> we reply {id: <our bridge id>, isReady: true}
  2. keyExchange {key: hex(C_pub)} -> we reply {key: hex(B_pub)}
  3. authorize {clientID: <NVR anonymous device id>, secret: base64(...)}
                                   -> we reply {secret: base64(...)}

How the shared secret is derived (our description, from observing the
protocol):

  - Each side has an ephemeral X25519 keypair; the public halves are swapped
    in keyExchange.
  - A KDF value is computed from hex((bridge id + NVR anonymous device id)
    with dashes removed), using a 64-byte handshake salt and 1 iteration.
  - The session key is blake2b-256 over, in this exact order: the ECDH shared
    point, the controller pubkey, the bridge pubkey, the KDF value.
  - authorize.secret is secretbox(sha256(DER of the controller's TLS client
    cert), HANDSHAKE_NONCE, key). We verify it against the client cert the
    NVR presented to us, which needs CERT_OPTIONAL on our TLS server.
  - Our reply is secretbox(sha256(DER of our TLS server cert),
    next_nonce(HANDSHAKE_NONCE), key). next_nonce increments bytes 16..23 as
    a big-endian uint64.

The salt and nonce are not stored in this repo. They are read from
protect_js.json (see sb_config.protect_constants), which the installer
extracts from the user's own Protect install. The KDF is a non-standard
construction, so we don't reimplement it: kdf_cli.js runs the module the
installer extracted, as a black-box Node subprocess.
"""
import base64
import hashlib
import json
import os
import subprocess

import nacl.bindings as sodium

import sb_config

KDF_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kdf")
KDF_CLI = os.path.join(KDF_DIR, "kdf_cli.js")

_PROTECT = sb_config.protect_constants()
BRIDGE_HANDSHAKE_SALT = _PROTECT["salt"]
BRIDGE_HANDSHAKE_NONCE = _PROTECT["nonce"]


def _next_bridge_handshake_nonce(nonce: bytes) -> bytes:
    """Ground-truthed module 322508 t.nextBridgeHandshakeNonce: treats
    bytes[16:24] as a big-endian uint64 counter and increments it by 1,
    leaving bytes[0:16] untouched."""
    counter = int.from_bytes(nonce[16:24], "big") + 1
    return nonce[:16] + counter.to_bytes(8, "big")


BRIDGE_AUTHORIZE_RESPONSE_NONCE = _next_bridge_handshake_nonce(BRIDGE_HANDSHAKE_NONCE)

SECRETBOX_KEY_LEN = sodium.crypto_secretbox_KEYBYTES  # 32
SCALAR_LEN = sodium.crypto_scalarmult_SCALARBYTES  # 32


def kdf(data: bytes, salt: bytes, iterations: int) -> bytes:
    """Call the real, extracted service.js KDF (module 999558) as a Node
    subprocess oracle. Signature matches the real call: (data, salt, iterations) -> 32 bytes."""
    payload = json.dumps({
        "data_hex": data.hex(),
        "salt_hex": salt.hex(),
        "iterations": iterations,
    })
    out = subprocess.run(
        ["node", KDF_CLI, payload],
        cwd=KDF_DIR, capture_output=True, text=True, timeout=10, check=True,
    )
    return bytes.fromhex(json.loads(out.stdout)["key_hex"])


def blake2b32(parts: list) -> bytes:
    h = hashlib.blake2b(digest_size=32)
    for p in parts:
        h.update(p)
    return h.digest()


def derive_kdf_value(bridge_id: str, nvr_anonymous_device_id: str) -> bytes:
    """The `y` value in module 758383's C(): kdf(hex((bridgeInfoGet.id +
    nvr.anonymousDeviceId) with dashes stripped), BRIDGE_HANDSHAKE_SALT, 1)."""
    combined = (bridge_id + nvr_anonymous_device_id).replace("-", "")
    return kdf(bytes.fromhex(combined), BRIDGE_HANDSHAKE_SALT, 1)


class BridgeAuthorizeError(Exception):
    pass


class BridgeHandshake:
    """Per-connection state machine for the bridge side of the tbrBridge
    (keyExchange/authorize) adoption handshake."""

    def __init__(self, bridge_id: str, our_cert_der: bytes):
        self.bridge_id = bridge_id
        self.our_cert_fingerprint = hashlib.sha256(our_cert_der).digest()  # 32 raw bytes
        self.nvr_anonymous_device_id = None
        self.controller_pub = None  # p, bytes (controller's ephemeral pubkey)
        self.bridge_scalar = None  # d, bytes (our ephemeral scalar)
        self.bridge_pub = None  # bytes (our ephemeral pubkey)
        self.shared_secret = None  # S, 32 bytes

    def handle_bridge_info_get(self, params: dict) -> dict:
        return {"id": self.bridge_id, "isReady": True}

    def handle_key_exchange(self, params: dict) -> dict:
        self.controller_pub = bytes.fromhex(params["key"])
        self.bridge_scalar = os.urandom(SCALAR_LEN)
        self.bridge_pub = sodium.crypto_scalarmult_base(self.bridge_scalar)
        return {"key": self.bridge_pub.hex()}

    def handle_authorize(self, params: dict, nvr_client_cert_der):
        """params: {clientID, secret}. nvr_client_cert_der: the DER bytes of
        the TLS client certificate the NVR presented to US on this
        connection (None if it didn't / our TLS server didn't request one)."""
        self.nvr_anonymous_device_id = params.get("clientID") or ""
        shared_point = sodium.crypto_scalarmult(self.bridge_scalar, self.controller_pub)
        kdf_value = derive_kdf_value(self.bridge_id, self.nvr_anonymous_device_id)
        # Mix-in order from module 758383's C(): sharedPoint, controllerPub(p),
        # bridgePub(h from controller's POV == our own pub here), kdfValue.
        self.shared_secret = blake2b32([
            shared_point, self.controller_pub, self.bridge_pub, kdf_value,
        ])

        controller_secret_plaintext = None
        verify_error = None
        try:
            ciphertext = base64.b64decode(params["secret"])
            plaintext = sodium.crypto_secretbox_open(
                ciphertext, BRIDGE_HANDSHAKE_NONCE, self.shared_secret
            )
            controller_secret_plaintext = plaintext
            if nvr_client_cert_der is not None:
                expected = hashlib.sha256(nvr_client_cert_der).digest()
                if plaintext != expected:
                    verify_error = (
                        f"authorize secret mismatch: decrypted={plaintext.hex()} "
                        f"expected_sha256(nvr_client_cert_der)={expected.hex()}"
                    )
            else:
                verify_error = (
                    "authorize secret decrypted OK but no NVR client cert was "
                    "captured on this connection to compare against "
                    f"(decrypted={plaintext.hex()})"
                )
        except Exception as e:
            verify_error = f"authorize secret decrypt failed: {e!r}"

        our_ciphertext = sodium.crypto_secretbox(
            self.our_cert_fingerprint,
            BRIDGE_AUTHORIZE_RESPONSE_NONCE,
            self.shared_secret,
        )
        return (
            {"secret": base64.b64encode(our_ciphertext).decode("ascii")},
            controller_secret_plaintext,
            verify_error,
        )
