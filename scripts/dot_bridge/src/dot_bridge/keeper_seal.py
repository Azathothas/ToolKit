"""Seal a keeper update for the public key received on the console of this start.

Nothing in the package uses this yet. It needs cryptography, which an installation does not have."""

import base64
import hashlib
import hmac
import json

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

DOMAIN = b"dot-bridge keeper v1"


def seal(signing_key, start, update, *, inspection=None):
    """Use the saved start receipt and a fresh inspect from the trusted container channel."""
    identity = ("boot", "pid", "birth", "start")
    if (
        not isinstance(inspection, dict)
        or inspection.get("live") is not True
        or inspection.get("event") != "keeper_empty"
        or any(not start.get(k) or start[k] != inspection.get(k) for k in identity)
    ):
        raise ValueError("Keeper start identity is unconfirmed. Inspect it on the original container channel.")
    public = base64.b64decode(start["public"], validate=True)
    if hashlib.sha256(public).hexdigest() != start["start"]:
        raise ValueError("Keeper console identity changed. Start the keeper again.")
    private = x25519.X25519PrivateKey.generate()
    eph = private.public_key().public_bytes_raw()
    shared = private.exchange(x25519.X25519PublicKey.from_public_bytes(public))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=eph + public, info=DOMAIN).derive(shared)
    payload = json.dumps(update, allow_nan=False, separators=(",", ":")).encode()
    if len(payload) + 16 > 1 << 20:
        raise ValueError("Keeper update exceeds 1 MiB. Reduce the list.")
    box = AESGCM(key).encrypt(bytes(12), payload, None)
    signature = signing_key.sign(DOMAIN + public + eph + box)
    receipt_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=eph + public, info=DOMAIN + b" receipt").derive(
        shared
    )

    def confirm(reply):
        try:
            data = base64.b64decode(reply["receipt"], validate=True)
            mac = base64.b64decode(reply["mac"], validate=True)
            if hmac.compare_digest(mac, hmac.digest(receipt_key, data, "sha256")):
                return json.loads(data)
        except (KeyError, TypeError, ValueError):
            pass
        raise ValueError("Keeper update unconfirmed. Check its state over the container channel.")

    return {
        "cmd": "take",
        **{k: base64.b64encode(v).decode("ascii") for k, v in (("eph", eph), ("box", box), ("sig", signature))},
    }, confirm
