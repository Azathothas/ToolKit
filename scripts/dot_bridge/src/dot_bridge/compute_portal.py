"""Owner portal session policy. The session opener receives an origin from verified lease inventory."""

import base64
import hashlib
import json
import math
import os
import re
import secrets
import time

from .errors import ValidationError

HOST_KEY_PATH = "/run/codex-ssh/host_key.pub"
MAX_DOWNLOAD_CONNECTIONS = 4


def lease_token():
    return secrets.token_hex(32)


# The portal's session of this account, kept beside the lease's keys in a folder that only its owner can open. It is
# bound to the login that made it. A new sign-in takes its place when the portal refuses it.
SESSION_FILE = "portal-session"
SESSION_KEEP_S = 3600
SESSION_MARGIN_S = 60


class KeptSession:
    def __init__(self, home, worker):
        self.home, self.worker = home, worker

    def _directory(self):
        from .compute_keys import directory

        return directory(self.home, self.worker)

    @staticmethod
    def _login(asb):
        credentials = asb.auth.read(refresh_if_expired=False)
        if credentials.claims.is_expired(skew_seconds=0.0):
            raise ValueError
        return hashlib.sha256(credentials.access_token.encode()).hexdigest()

    def read(self, asb, origin):
        """The kept cookie, or None. Nothing about it can fail a login: without it the bridge signs in again."""
        try:
            with self._directory() as parent, os.fdopen(parent.open_file(SESSION_FILE), "rb") as stream:
                parent.verify_file(SESSION_FILE, stream.fileno(), parent.inspect(SESSION_FILE), single_link=True)
                kept = json.loads(stream.read(16_384))
            good = kept["origin"] == origin and 0 < kept["until"] - time.time() <= SESSION_KEEP_S
            return kept["cookie"] if good and kept["login"] == self._login(asb) else None
        except Exception:  # noqa: BLE001
            return None

    def store(self, asb, origin, cookie, expires):
        try:
            until = min(time.time() + SESSION_KEEP_S, (expires or math.inf) - SESSION_MARGIN_S)
            data = json.dumps(dict(origin=origin, login=self._login(asb), cookie=cookie, until=until)).encode()
            with self._directory() as parent, parent.stage(SESSION_FILE, data, overwrite=True, mode=0o600) as staged:
                staged[0]()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def outlived(exc):
        """A refusal of the entry or of the relay. An outage says nothing about the session."""
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return isinstance(status, int) and status < 500 and status not in (408, 425, 429)


def session_cookie(asb, origin, *, transport=None, kept=None):
    import httpx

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
        cookies = {c.name: c for c in client.cookies.jar} if reply.status_code == 204 else {}
        cookie = cookies.get("__Host-portals_native_0")
        if cookie is None or not cookie.value:
            error = ValidationError(f"Portal session refused (HTTP {reply.status_code}).")
            error.status_code = reply.status_code
            raise error
    if kept is not None:
        kept.store(asb, origin, cookie.value, cookie.expires)
    return cookie.value


def host_key_pin(service, environment):
    from .compute_session import require_no_platform_state

    require_no_platform_state(HOST_KEY_PATH)  # a read of the platform's published key, never its state dirs
    result = service.execute(environment, ["/bin/cat", HOST_KEY_PATH], cwd="/tmp", output_bytes_cap=4096)
    parts = result.get("stdout", "").strip().split()
    if result.get("exit_code") != 0 or not parts:  # The platform writes it while a container starts.
        raise ValidationError("Invalid portal SSH host key.", details={"reason": "platform_key_unreadable"})
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise ValidationError("Invalid portal SSH host key.")
    try:
        key = base64.b64decode(parts[1], validate=True)
    except ValueError as exc:
        raise ValidationError("Invalid portal SSH public key encoding.") from exc
    if len(key) != 51 or key[:19] != bytes.fromhex("0000000b") + b"ssh-ed25519" + bytes.fromhex("00000020"):
        raise ValidationError("Invalid Ed25519 host key.")
    return "SHA256:" + base64.b64encode(hashlib.sha256(key).digest()).decode().rstrip("=")
