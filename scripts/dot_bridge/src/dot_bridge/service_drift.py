# SPDX-License-Identifier: 0BSD
"""Read-only checks of the wire contract used to renew a lease."""

import hashlib
import json
import re
import ssl
import threading
import time
from contextlib import suppress
from urllib.parse import urljoin, urlsplit, urlunsplit

import certifi
import httpx

from . import upstream
from .container_lock import compute_root, workspace_root
from .errors import BridgeError, ValidationError
from .fileio import atomic_write_text, read_shared, _ensure_private_dir
from .profile_locks import FileLock
from .wire import RPC_METHODS

HOUR = 3600
REQUIREMENTS = (
    ("install_script", "installScript"),
    ("lease_expires_at", "leaseExpiresAt"),
)


def _read(path):
    try:
        return json.loads(read_shared(path))
    except FileNotFoundError:
        return {}


def reserve(root, now, *, urgent):
    """Charge before sending. Concurrent timers and restarts share the rolling budget."""
    _ensure_private_dir(root)
    path = root / "service-contract.json"
    with FileLock(str(path) + ".lock", timeout=1, mode=0o600):
        state = _read(path)
        budget = state.setdefault("budget", {})
        lane = "urgent" if urgent else "regular"
        attempts = [t for t in budget.get(lane, []) if now - t < 24 * HOUR]
        if len(attempts) >= 3 or attempts and now - attempts[-1] < (900 if urgent else 8 * HOUR):
            return False
        budget[lane] = [*attempts, now]
        atomic_write_text(path, json.dumps(state), private=True)
        return True


def shape(body):
    spec = body.get("spec") if isinstance(body, dict) else None
    if not isinstance(spec, dict):
        return dict(kind="unavailable")
    missing = ["spec." + snake for snake, camel in REQUIREMENTS if snake not in spec and camel not in spec]
    if not missing:
        return dict(kind="ok")
    known = {name for pair in REQUIREMENTS for name in pair}
    names = sorted(k for k in spec if k not in known and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,63}", k))
    return dict(kind="field", old=", ".join(missing), seen=", ".join("spec." + k for k in names[:5]) or "missing")


def address(url):
    """Keep the origin and a comparable fingerprint of the potentially private path."""
    try:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname:
            host = parts.hostname
            if ":" in host:
                host = f"[{host}]"
            if parts.port:
                host += f":{parts.port}"
            origin = urlunsplit((parts.scheme, host, "", "", ""))[:160]
            fingerprint = hashlib.sha256((parts.path or "/").encode("utf-8")).hexdigest()[:16]
            return f"{origin} (path {fingerprint})"
    except ValueError:
        pass
    return "unrecognized address"


def redirect(url, location):
    try:
        target = address(urljoin(url, location)) if location and location.strip() else "missing Location"
    except ValueError:
        target = "malformed Location"
    kind = "address" if target.startswith(("https://", "http://")) else "unavailable"
    return dict(kind=kind, old=address(url), seen=target)


def response_result(response, url, method):
    status = response.status_code
    if status in (301, 302, 303, 307, 308):
        return redirect(url, response.headers.get("location"))
    if status in (401, 403):
        return dict(kind="authentication")
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        return dict(kind="unavailable")
    data = upstream.diagnostic_bytes(response)
    if len(data) > upstream.MAX_DIAGNOSIS_BYTES:
        return dict(kind="unavailable")
    try:
        body = json.loads(data)
    except (ValueError, RecursionError):
        body = None
    envelope = body if isinstance(body, dict) else {}
    error = envelope.get("error") if isinstance(envelope.get("error"), dict) else {}
    from .asb import _rpc_code

    code = _rpc_code(
        error.get("code"),
        envelope.get("code"),
        error.get("status"),
        envelope.get("status"),
        response.headers.get("grpc-status"),
    )
    result = status_result(status, code, url, method)
    if result or not isinstance(body, dict) or body.get("error"):
        return result or dict(kind="unavailable")
    return shape(body.get("response", body))


def status_result(status, code, url, method):
    code = str(code or "").upper()
    if status in (401, 403) or code in ("16", "UNAUTHENTICATED", "7", "PERMISSION_DENIED"):
        return dict(kind="authentication")
    if code in ("12", "UNIMPLEMENTED"):
        return dict(kind="method", old=method, seen=code)
    if code in ("5", "NOT_FOUND"):
        return dict(kind="lease")
    if status == 404 and code in ("", "404"):
        return dict(kind="endpoint", old=address(url), seen="HTTP 404")
    if status != 200 or code not in ("", "0", "OK"):
        return dict(kind="unavailable")
    return None


def transport_failure(error, *, proxy):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ssl.SSLCertVerificationError):
            code = getattr(error, "verify_code", None)
            return dict(
                kind="proxy_tls" if proxy else "certificate",
                old="publicly trusted TLS certificate",
                seen=("TLS verification failed via configured proxy" if proxy else "TLS verification failed")
                + (f" (verify code {code})" if code is not None else ""),
            )
        error = error.__cause__ or error.__context__
    return dict(kind="network")


CHANGES = {"address", "endpoint", "method", "field", "certificate", "proxy_tls"}
CONFIRM_S = 15 * 60


def advance(state, result, now):
    """Two matching observations, separated by more than a short outage, open a finding."""
    if result["kind"] == "ok":
        state.pop("pending", None)
        state.pop("active", None)
    elif result["kind"] not in CHANGES or result == state.get("active"):
        state.pop("pending", None)
    elif result != state.get("pending", {}).get("result"):
        state["pending"] = dict(result=result, since=now)
    elif now - state["pending"]["since"] >= CONFIRM_S:
        state["active"] = result
        state.pop("pending")


def probe(asb, environment, client):
    method = RPC_METHODS["READ_ENVIRONMENT_SPEC"]
    headers, _ = asb._headers(refresh=False)
    with client.stream(
        "POST",
        asb.asb_url,
        headers=headers,
        json={"method": method, "request": {"environment_id": environment}},
        timeout=8,
        follow_redirects=False,
    ) as response:
        return response_result(response, asb.asb_url, method)


def record(home, root, result, now, *, ordinary=False):
    from .events import _append
    from .compute_disturbance import contract_detail

    _ensure_private_dir(root)
    path = root / "service-contract.json"
    with FileLock(str(path) + ".lock", timeout=1, mode=0o600):
        state = _read(path)
        if state.get("at", -1) > now:
            return state
        previous = state.get("active")
        if (
            ordinary
            and result["kind"] == "ok"
            and any(
                finding and finding.get("kind") in ("certificate", "proxy_tls")
                for finding in (previous, state.get("pending", {}).get("result"))
            )
        ):
            return state  # The configured CA cannot establish public trust.
        occasion = state.get("pending", {}).get("since", now)
        advance(state, result, now)
        current = state.get("active")
        if previous != current:
            if current:
                kind, detail = "service.contract_changed", contract_detail(current)
                state["since"] = occasion
            else:
                kind = "service.contract_restored"
                detail = f"Renewal contract restored ({previous['kind']}); previously observed {previous['seen']}, expected {previous['old']}."
            with suppress(ValidationError):
                _append(home, kind, "renewal", detail, once=f"{root.name}/{state.get('since', 0)}")
        state.update(at=now, last=result["kind"])
        atomic_write_text(path, json.dumps(state), private=True)
        return state


class Monitor:
    """The timer owns one monitor. Its I/O never occupies a renewal or visit slot."""

    def __init__(self, home, asb):
        self.home, self.asb = home, asb
        self.next_check = self.next_sample = self.next_urgent = 0
        self.latest = None
        self.failed = threading.Event()
        self.thread = None
        self.lock = threading.Lock()

    def sample(self, row, reply=None, *, failure=None):
        now = time.monotonic()
        if now < self.next_sample:
            return
        with self.lock:
            if now >= self.next_sample:
                if failure is None:
                    result = shape(reply)
                else:
                    result = (
                        (failure.details or {}).get("contract_redirect")
                        or status_result(failure.status_code, failure.rpc_code, self.asb.asb_url, failure.method)
                        or dict(kind="unavailable")
                    )
                self.latest = (row.get("account"), time.time(), result)
                self.next_sample = now + HOUR

    def tick(self, leases):
        now = time.monotonic()
        urgent = self.failed.is_set() and now >= self.next_urgent
        if (now < self.next_check and not urgent) or (self.thread and self.thread.is_alive()):
            return
        if urgent:
            self.failed.clear()
            self.next_urgent = now + CONFIRM_S
        self.next_check = now + HOUR
        rows = [r for r in leases.values() if r.get("environment_id") and r.get("state") == "running"]
        if rows:
            self.thread = threading.Thread(target=self.check, args=(rows, urgent), daemon=True, name="lease-contract")
            with suppress(RuntimeError):  # Diagnostic thread exhaustion must not end the lease timer.
                self.thread.start()

    def check(self, rows, urgent):
        # A diagnostic cannot end the lease timer or affect the outcome of a renewal.
        with suppress(BridgeError, OSError, ValueError, TypeError, KeyError, httpx.HTTPError):
            root = workspace_root(compute_root(self.home, self.asb))
            row = next((r for r in rows if r.get("account") == root.name), None)
            if row is None:
                return
            with self.lock:
                latest, self.latest = self.latest, None
            now = time.time()
            sampled_at = now
            result = None
            if latest and latest[0] == root.name and 0 <= now - latest[1] <= HOUR + 10:
                sampled_at, result = latest[1:]
            path = root / "service-contract.json"
            state = _read(path)
            ordinary = True
            pending = state.get("pending")
            confirm = pending and now - pending["since"] >= CONFIRM_S
            urgent = urgent or bool(confirm)
            sampled_change = result is not None and result["kind"] in CHANGES and sampled_at > state.get("at", -1)
            if not sampled_change and (
                reserve(root, now, urgent=urgent) or urgent and reserve(root, now, urgent=False)
            ):
                sampled_at = now
                ordinary = False
                public = ssl.create_default_context(cafile=certifi.where())
                with httpx.Client(verify=public) as client:
                    try:
                        result = probe(self.asb, row["environment_id"], client)
                    except httpx.TransportError as exc:
                        from .network_health import _proxy_for

                        result = transport_failure(exc, proxy=bool(_proxy_for(httpx.URL(self.asb.asb_url))))
            if result is not None:
                state = record(self.home, root, result, sampled_at, ordinary=ordinary)
            if pending := state.get("pending"):
                self.next_check = min(
                    self.next_check,
                    time.monotonic() + max(CONFIRM_S - (now - pending["since"]), CONFIRM_S if confirm else 1),
                )
