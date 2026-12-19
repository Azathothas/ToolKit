"""Owner portal session policy. The session opener receives an origin from verified lease inventory."""

import base64
import hashlib
import re
import secrets

import httpx

from .errors import ValidationError

HOST_KEY_PATH = "/run/codex-ssh/host_key.pub"
MAX_DOWNLOAD_CONNECTIONS = 4


def lease_token():
    return secrets.token_hex(32)


def session_cookie(asb, origin, *, transport=None):
    if not re.fullmatch(r"https://[a-z0-9-]+\.chatgpt\.site", origin):
        raise ValidationError("Invalid owner portal origin.")
    headers, _ = asb._headers()
    bearer = headers.get("Authorization", "")
    if not bearer.startswith("Bearer ") or not bearer[7:].strip():
        raise ValidationError("Missing portal bearer.")
    with httpx.Client(transport=transport, follow_redirects=False, timeout=20) as client:
        # A standalone request omits client defaults while retaining required HTTP framing.
        request = httpx.Request("POST", origin + "/_portals/native-session", headers={"Authorization": bearer})
        reply = client.send(request, stream=True)
        reply.close()  # Session authorization uses only the status and Set-Cookie headers.
        cookie = client.cookies.get("__Host-portals_native_0") if reply.status_code == 204 else None
        if reply.status_code != 204 or not cookie:
            error = ValidationError(f"Portal session refused (HTTP {reply.status_code}).")
            error.status_code = reply.status_code
            raise error
        return cookie


def host_key_pin(service, environment):
    from .compute_session import require_no_platform_state

    require_no_platform_state(HOST_KEY_PATH)  # a read of the platform's published key, never its state dirs
    result = service.execute(environment, ["/bin/cat", HOST_KEY_PATH], cwd="/tmp", output_bytes_cap=4096)
    parts = result.get("stdout", "").strip().split()
    if result.get("exit_code") != 0 or len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise ValidationError("Invalid portal SSH host key.")
    try:
        key = base64.b64decode(parts[1], validate=True)
    except ValueError as exc:
        raise ValidationError("Invalid portal SSH public key encoding.") from exc
    if len(key) != 51 or key[:19] != bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020"):
        raise ValidationError("Invalid Ed25519 host key.")
    return "SHA256:" + base64.b64encode(hashlib.sha256(key).digest()).decode().rstrip("=")
