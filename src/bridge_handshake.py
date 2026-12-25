"""Bridge-side (server-side) reconstruction of the SuperLink/Thread-bridge
adoption handshake, built directly from service.js module 758383's real
`C` handshake function (invoked from openTbrBridgeSession) and module
322508's crypto constants, both ground-truthed 2026-12-25 via grep/dd
extraction of the live NVR's service.js.

**This supersedes the previous (2026-12-24) reconstruction based on module
719902 / class A, which used action names `authKeys`/`authSecret` and a
sequence-index secretbox nonce S(i)/S(i+1). Live wire capture against the
real NVR proved those action names wrong for this bridge/port: the NVR
actually sends `keyExchange` then `authorize`, which matches module
758383's (tbrBridge / "thread" logger) naming and, per that module's own
source, uses two *static* 24-byte secretbox nonces, not a counter.**

Controller (NVR) is the WS client; we (the bridge) are the WS server on
:8571. The controller drives the sequence with three RPCs, in order:

  1. bridgeInfoGet {}            -> bridge replies {id: <our own id>, isReady: true}
  2. keyExchange {key: hex(C_pub)} -> bridge replies {key: hex(B_pub)}
  3. authorize {clientID: nvr.anonymousDeviceId, secret: base64(...)}
                                  -> bridge replies {secret: base64(...)}

Real JS, module 758383's `C` (the controller/client side of the handshake):

    C = async (e, t, r, o) => {
      const c = await D(e);                              // bridgeInfoGet -> {id, isReady?}
      const d = randomBytes(scalarLength);                // controller's ephemeral scalar
      const p = scalarMult.base(d);                       // controller's ephemeral pubkey
      const m = await w(e, "keyExchange", {key: hex(p)});
      const f = T(m);                                     // validate tbrKeyExchangeResponse
      const h = Buffer.from(f.data.key, "hex");            // BRIDGE's ephemeral pubkey
      const v = (c.id + t.anonymousDeviceId).replace(/-/g, "");
      const y = kdf(Buffer.from(v, "hex"), BRIDGE_HANDSHAKE_SALT, 1);
      const E = blake2bInit(32);
      blake2bUpdate(E, scalarMult(d, h));                  // ECDH shared point
      blake2bUpdate(E, p);                                 // controller pubkey
      blake2bUpdate(E, h);                                 // bridge pubkey
      blake2bUpdate(E, y);
      const S = blake2bFinal(E);                           // derived shared secret (32 bytes)
      const _ = sha256(DER-of(r));                         // r = controller's own mTLS client cert (PEM)
      const I = secretbox(_, BRIDGE_HANDSHAKE_NONCE, S);
      const authResp = A(await w(e, "authorize", {
        clientID: t.anonymousDeviceId ?? "",
        secret: base64(I),
      }));
      verifyBridgeAuthorizeSecret(authResp.data.secret, BRIDGE_AUTHORIZE_RESPONSE_NONCE, S, o);
      // o = DER of the BRIDGE's TLS server cert, as seen by the controller
      // during this WS connection's TLS upgrade (getBridgePeerCertDer).
      return c;
    }

module 322508 (devices.bridges crypto constants), verbatim constants:

    BRIDGE_HANDSHAKE_SALT = 64 raw bytes (see below)
    BRIDGE_HANDSHAKE_NONCE = 24 bytes: 20 zero bytes + [85,66,78,85] ("UBNU")
    nextBridgeHandshakeNonce(nonce) = nonce with its last-8-bytes-as-BE-uint64
                                       incremented by 1 (operates on bytes 16..23)
    BRIDGE_AUTHORIZE_RESPONSE_NONCE = nextBridgeHandshakeNonce(BRIDGE_HANDSHAKE_NONCE)

    verifyBridgeAuthorizeSecret(secretB64, nonce, key, peerCertDer):
      plaintext = secretbox.open(base64_decode(secretB64), nonce, key)
      must equal sha256(peerCertDer) exactly (timingSafeEqual), else throw

So, from OUR (bridge/server) side, symmetric to the above:
  - keyExchange: receive controller's ephemeral pubkey, generate our own
    ephemeral keypair, reply with our pubkey. Shared secret S is computed
    identically (scalarMult is commutative: scalarMult(ourScalar,
    controllerPub) == scalarMult(controllerScalar, ourPub)); blake2b mix-in
    order MUST be (sharedPoint, controllerPub, bridgePub, kdfValue) exactly
    as above, order matters.
  - authorize: receive {clientID, secret}. secret must decrypt (secretbox,
    BRIDGE_HANDSHAKE_NONCE, S) to exactly sha256(DER of the client TLS cert
    the NVR itself presented to US during our TLS handshake) -- i.e. our own
    tls.getpeercert(binary_form=True) on this connection, IF the NVR
    performs mutual-TLS and presents a client cert (requires our TLS server
    to actually request one via CERT_OPTIONAL, not CERT_NONE).
  - Our authorize reply: {secret: base64(secretbox(sha256(our own TLS
    server cert DER), BRIDGE_AUTHORIZE_RESPONSE_NONCE, S))}.

The KDF (module 999558) is a deliberately obfuscated, non-standard
construction -- verified NOT pbkdf2/hmac-sha256/plain sha256 concat. Rather
than reverse engineer it, we run the real extracted module as a black-box
Node subprocess (kdf_cli.js) and treat it as an oracle.
"""
import base64
import hashlib
import json
import os
import subprocess

import nacl.bindings as sodium

KDF_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kdf")
KDF_CLI = os.path.join(KDF_DIR, "kdf_cli.js")

# BRIDGE_HANDSHAKE_SALT -- 64 raw bytes, extracted verbatim from service.js
# module 322508 (t.BRIDGE_HANDSHAKE_SALT), 2026-12-25. This is a DIFFERENT
# value from the previous (now-invalidated) reconstruction attributed to
# module 552818/719902 -- that module pair is not the codepath actually
# exercised by the live NVR for this bridge.
BRIDGE_HANDSHAKE_SALT = bytes(64)  # placeholder: the real value is extracted from service.js at install time

# BRIDGE_HANDSHAKE_NONCE -- 24 raw bytes (secretbox nonce length), extracted
# verbatim from module 322508: 20 zero bytes followed by [85,66,78,85]
# (ASCII "UBNU").
BRIDGE_HANDSHAKE_NONCE = bytes([0] * 20 + [85, 66, 78, 85])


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
