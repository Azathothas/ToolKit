# SPDX-License-Identifier: 0BSD
"""Prove the identity of a loopback gateway before using its bearer on that connection."""

import hashlib
import hmac
import http.client
import json
import re
import secrets
import time
from typing import Any

from .errors import ValidationError


def _valid_proof(health: Any, token: str, instance: str | None, nonce: str) -> bool:
    if not isinstance(health, dict) or health.get("status") != "ok" or health.get("instance") != instance:
        return False
    if not isinstance(health.get("proof"), str) or not re.fullmatch("[0-9a-f]{64}", health["proof"]):
        return False
    key = hashlib.sha256(token.encode()).digest()
    proof = hmac.digest(key, f"health:{instance or ''}:{nonce}".encode(), "sha256").hex()
    return hmac.compare_digest(health.get("proof", ""), proof)


def verified_connection(row, token, timeout):
    if not token:
        raise ValidationError("No gateway credential.")
    for attempt in range(2):
        conn = http.client.HTTPConnection("127.0.0.1", row["port"], timeout=min(timeout, 3))
        try:
            nonce = secrets.token_hex(32)
            conn.request("GET", "/healthz", headers={"X-Bridge-Challenge": nonce})
            health = conn.getresponse()
            if health.status in (429, 503) and attempt == 0:
                conn.close()
                time.sleep(0.15)
                continue
            if health.status in (429, 503):
                raise ValidationError("Gateway busy. Retry shortly.", code="gateway_busy")
            body = health.read(65537)
            if (
                health.status != 200
                or len(body) > 65536
                or conn.sock is None
                or not _valid_proof(json.loads(body), token, row["instance"], nonce)
            ):
                raise ValidationError("Gateway identity check failed. Run dot_bridge gateway status.")
            conn.auto_open = False
            conn.sock.settimeout(timeout)
            return conn
        except BaseException:
            conn.close()
            raise
