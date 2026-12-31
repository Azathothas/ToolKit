# SPDX-License-Identifier: 0BSD
"""ChatGPT/Codex auth.json reader, JWT inspector, and safe single-flight token refresh.

Reads $CODEX_HOME/auth.json fresh on every call so external rotations by Codex CLI
are picked up immediately. Never spends Codex CLI's rotating refresh_token casually:
prefers `codex app-server` account/read {refreshToken: true}, and only falls back to
direct OAuth refresh behind auth.lock when explicitly enabled (--allow-direct-refresh).

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import base64
import datetime as dt
import errno
import hashlib
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from filelock import Timeout as FileLockTimeout

from .windows_console import NO_WINDOW
from .profile_locks import FileLock
from .profile_paths import make_directory
from . import __version__
from .diagnostic_state import (
    OPEN_RENEWAL_NAME,
    REFRESH_REPORT_NAME,
    auth_stamp,
    load_refresh_report,
    revoked_sign_in,
)
from .errors import AuthError, BackendError, SignInRevoked
from .fileio import atomic_write_text, read_shared
from .runtime_env import (
    CodexCandidate,
    clock_skew_report,
    codex_candidates,
    codex_child_env,
    codex_cli_user_agent,
    make_httpx_client,
    note_clock_offset,
    refresh_order,
    server_clock_offset,
    terminate_process_tree,
)
from .upstream import check_status, current_deadline, request_deadline

if TYPE_CHECKING:
    import httpx

OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
EXPIRY_SKEW_SECONDS = 300.0
MAX_OAUTH_ERROR_BODY_BYTES = 32 * 1024

TERMINAL_OAUTH_ERROR_CODES: frozenset[str] = frozenset(
    {
        "refresh_token_reused",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "token_revoked",
        "token_invalidated",
        "invalid_grant",
    }
)


def _extract_oauth_error_code(resp: httpx.Response) -> str | None:
    """Parse bounded (<=32 KiB) OAuth JSON error code without exposing body text."""
    return error_code(resp.content[:MAX_OAUTH_ERROR_BODY_BYTES])


def error_code(raw: bytes | str) -> str | None:
    """The typed reason in the JSON error body of a sign-in or service refusal. None: the body names no reason."""
    try:
        data = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    err = data.get("error")
    if not err and isinstance(data.get("detail"), dict):
        err = data["detail"]
    if isinstance(err, dict):
        code = err.get("code") or err.get("type")
        if isinstance(code, str) and code.strip():
            return code.strip().lower()
    if isinstance(err, str) and err.strip():
        return err.strip().lower()
    code = data.get("code")
    return code.strip().lower() if isinstance(code, str) and code.strip() else None


def _compute_days_until(iso_ts: str | None, *, now: float | None = None) -> float | None:
    if not iso_ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        cur = dt.datetime.fromtimestamp(time.time() if now is None else now, tz=dt.UTC)
        return round((parsed - cur).total_seconds() / 86400.0, 2)
    except ValueError:
        return None


@dataclass(frozen=True)
class JwtClaims:
    email: str | None
    chatgpt_account_id: str | None
    chatgpt_user_id: str | None
    chatgpt_plan_type: str | None
    chatgpt_account_is_fedramp: bool
    exp: int | None
    chatgpt_subscription_active_until: str | None = None
    chatgpt_residency_requirement: str | None = None
    iat: int | None = None

    def is_expired(self, *, now: float | None = None, skew_seconds: float = EXPIRY_SKEW_SECONDS) -> bool:
        """Expired on the server's clock as measured (runtime_env.server_clock_offset) when `now` is omitted."""
        if self.exp is None:
            return False
        current = time.time() + server_clock_offset() if now is None else now
        return current >= (float(self.exp) - skew_seconds)

    def plan_days_remaining(self, *, now: float | None = None) -> float | None:
        return _compute_days_until(self.chatgpt_subscription_active_until, now=now)

    def to_safe_dict(self) -> dict[str, Any]:
        days_left = self.plan_days_remaining()
        out: dict[str, Any] = {
            "email": self.email,
            "chatgpt_account_id": self.chatgpt_account_id,
            "chatgpt_user_id": self.chatgpt_user_id,
            "chatgpt_plan_type": self.chatgpt_plan_type,
            "chatgpt_account_is_fedramp": self.chatgpt_account_is_fedramp,
            "exp": self.exp,
            "expired": self.is_expired(),
        }
        if self.chatgpt_subscription_active_until:
            out["plan_active_until"] = self.chatgpt_subscription_active_until
            out["plan_days_remaining"] = days_left
        if self.chatgpt_residency_requirement:
            out["chatgpt_residency_requirement"] = self.chatgpt_residency_requirement
        return out


@dataclass(frozen=True)
class AuthCredentials:
    access_token: str = field(repr=False)
    account_id: str
    refresh_token: str | None = field(repr=False)
    claims: JwtClaims
    auth_path: Path
    last_refresh_days: float | None = field(default=None, compare=False)
    last_refresh_at: float | None = None

    def refresh_age_seconds(self, now: float) -> float | None:
        # last_refresh is written on the local clock. Never turn a future date
        # into evidence of a fresh login, or round up when deciding to rotate.
        return _age_seconds(self.last_refresh_at, now)

    @property
    def last_refresh_status(self) -> str:
        if self.last_refresh_days is not None:
            return "known"
        return "unknown" if self.last_refresh_at is None else "clock_skew"

    @property
    def last_refresh_advisory(self) -> str:
        if self.last_refresh_status == "unknown":
            return "Credential age is unknown. No usable last_refresh timestamp was recorded."
        days = self.last_refresh_days
        if days is None:
            return "Credential age is uncertain. Check the system clock and the last_refresh timestamp."
        return f"Credentials were last refreshed {days:.2f} days ago. The sign-in lifetime is unknown."

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "auth_path": str(self.auth_path),
            "account_id": self.account_id,
            "has_access_token": bool(self.access_token),
            "has_refresh_token": bool(self.refresh_token),
            "last_refresh_days": self.last_refresh_days,
            "last_refresh_status": self.last_refresh_status,
            "last_refresh_advisory": self.last_refresh_advisory,
            "claims": self.claims.to_safe_dict(),
        }


_IDENTITY_KEYS = frozenset({"account_id", "chatgpt_account_id", "chatgpt_user_id"})


def hide_identity(data: Any) -> Any:
    """People paste command output into issues. An alias still tells two accounts apart."""
    if isinstance(data, list):
        return [hide_identity(item) for item in data]
    if not isinstance(data, dict):
        return data
    out = {}
    for key, value in data.items():
        if key == "email" and isinstance(value, str) and value:
            value = value[0] + "***@***"
        elif key in _IDENTITY_KEYS and isinstance(value, str) and value:
            value = "hidden-" + hashlib.sha256(value.encode()).hexdigest()[:8]
        out[key] = hide_identity(value)
    return out


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode the unverified JWT payload segment for metadata and expiry inspection."""
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload_b64 + padding)
        parsed = json.loads(decoded.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def extract_claims(access_token: str, id_token: str | None = None) -> JwtClaims:
    payload = decode_jwt_payload(access_token)
    id_payload = decode_jwt_payload(id_token) if id_token else {}

    id_auth_ns = id_payload.get("https://api.openai.com/auth")
    access_auth_ns = payload.get("https://api.openai.com/auth")
    auth_ns: dict[str, Any] = {}
    if isinstance(id_auth_ns, dict):
        auth_ns.update({k: v for k, v in id_auth_ns.items() if v is not None})
    if isinstance(access_auth_ns, dict):
        auth_ns.update({k: v for k, v in access_auth_ns.items() if v is not None})

    id_profile_ns = id_payload.get("https://api.openai.com/profile")
    access_profile_ns = payload.get("https://api.openai.com/profile")
    profile_ns: dict[str, Any] = {}
    if isinstance(id_profile_ns, dict):
        profile_ns.update({k: v for k, v in id_profile_ns.items() if v is not None})
    if isinstance(access_profile_ns, dict):
        profile_ns.update({k: v for k, v in access_profile_ns.items() if v is not None})

    email = profile_ns.get("email") or payload.get("email") or id_payload.get("email")
    account_id = auth_ns.get("chatgpt_account_id")
    user_id = auth_ns.get("chatgpt_user_id")
    plan_type = auth_ns.get("chatgpt_plan_type")
    is_fedramp = bool(auth_ns.get("chatgpt_account_is_fedramp", False))
    active_until = auth_ns.get("chatgpt_subscription_active_until")
    residency = auth_ns.get("chatgpt_residency_requirement")

    exp_raw = payload.get("exp")
    exp = int(exp_raw) if isinstance(exp_raw, (int, float)) and not isinstance(exp_raw, bool) else None
    iat_raw = payload.get("iat")
    iat = int(iat_raw) if isinstance(iat_raw, (int, float)) and not isinstance(iat_raw, bool) else None

    return JwtClaims(
        email=str(email) if isinstance(email, str) and email else None,
        chatgpt_account_id=str(account_id) if isinstance(account_id, str) and account_id else None,
        chatgpt_user_id=str(user_id) if isinstance(user_id, str) and user_id else None,
        chatgpt_plan_type=str(plan_type) if isinstance(plan_type, str) and plan_type else None,
        chatgpt_account_is_fedramp=is_fedramp,
        exp=exp,
        chatgpt_subscription_active_until=str(active_until) if isinstance(active_until, str) and active_until else None,
        chatgpt_residency_requirement=str(residency) if isinstance(residency, str) and residency else None,
        iat=iat,
    )


def _age_seconds(timestamp: float | None, now: float) -> float | None:
    if timestamp is None or timestamp > now or server_clock_offset():
        return None
    return now - timestamp


def _refresh_timestamp(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OSError, OverflowError):
        return None


UNREADABLE_WAIT_S = 1.0


_doctor_snapshot = ContextVar("doctor_snapshot", default=None)


@contextmanager
def doctor_snapshot(home, binary):
    """Share one local observation between quota, model health and the sign-in report."""
    token = _doctor_snapshot.set((home, binary, {}))
    try:
        yield
    finally:
        _doctor_snapshot.reset(token)


class _LoginError(AuthError):
    """A local scope lookup can discard this error without ever probing an executable."""

    def __init__(self, auth_path, message):
        super().__init__(message)
        self.home = auth_path.parent
        snapshot = _doctor_snapshot.get()
        self.binary = snapshot[1] if snapshot else ...
        self.notice = None

    def __str__(self):
        if self.notice is None:
            from .errors import redact_text
            from .post_install import sign_in_step

            step = sign_in_step(self.home, self.binary)
            self.notice = redact_text(f"{super().__str__()}. Run `{step.command}`.")
        return self.notice


def load_auth_file(codex_home: Path) -> AuthCredentials:
    snapshot = _doctor_snapshot.get()
    if snapshot is None or snapshot[0] != codex_home:
        return _read_auth_file(codex_home)
    cache = snapshot[2]
    if not cache:
        try:
            cache["credentials"] = _read_auth_file(codex_home)
        except AuthError as exc:
            cache["error"] = exc
    if "error" in cache:
        raise cache["error"].with_traceback(None)
    return cache["credentials"]


def _read_auth_file(codex_home: Path) -> AuthCredentials:
    auth_path = codex_home / "auth.json"
    if not auth_path.is_file():
        raise _LoginError(auth_path, f"No ChatGPT login in {auth_path}")
    for wait in (UNREADABLE_WAIT_S, None):
        try:
            raw = json.loads(read_shared(auth_path, encoding="utf-8-sig"))
            break
        except (OSError, ValueError) as exc:
            if wait is None:
                raise _LoginError(auth_path, f"Could not read {auth_path}: {exc}") from exc
        time.sleep(wait)  # Another program can write it at this moment.
    return _credentials(raw, auth_path)


def _credentials(raw: Any, auth_path: Path) -> AuthCredentials:
    if not isinstance(raw, dict):
        raise AuthError(f"Invalid auth.json format in {auth_path}.")

    tokens = raw.get("tokens")
    if not isinstance(tokens, dict):
        tokens = raw

    access_token = tokens.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise _LoginError(auth_path, f"No ChatGPT access_token in {auth_path}")

    id_token = tokens.get("id_token") if isinstance(tokens.get("id_token"), str) else None
    refresh_token = tokens.get("refresh_token") if isinstance(tokens.get("refresh_token"), str) else None
    claims = extract_claims(access_token, id_token=id_token)

    account_id = tokens.get("account_id")
    if not isinstance(account_id, str) or not account_id.strip():
        account_id = claims.chatgpt_account_id
    if not account_id:
        raise AuthError(f"No account_id found in {auth_path} or access token claims.")

    timestamp = _refresh_timestamp(raw.get("last_refresh"))
    age = _age_seconds(timestamp, time.time())
    creds = AuthCredentials(
        access_token=access_token.strip(),
        account_id=account_id.strip(),
        refresh_token=refresh_token.strip() if refresh_token else None,
        claims=claims,
        auth_path=auth_path,
        last_refresh_at=timestamp,
        last_refresh_days=None if age is None else round(age / 86400, 2),
    )
    # Check both tokens before relying on the merged claims (access overrides ID).
    try:
        _check_rotation_owner(creds, tokens, {})
    except BackendError:
        raise _AccountChanged() from None
    return creds


class _AccountChanged(AuthError):
    def __init__(self):
        super().__init__("Inconsistent Dot login. Reconnect with the selected account.")


class AccountPin:
    """Bind once on selection. Never hold this lock during I/O or refresh coordination."""

    def __init__(self):
        self._lock = threading.Lock()
        self._account: str | None = None

    def check(self, creds: AuthCredentials, *, bind: bool = True) -> AuthCredentials:
        account = creds.account_id
        claim = getattr(getattr(creds, "claims", None), "chatgpt_account_id", None)
        if not isinstance(account, str) or not account.strip() or claim not in (None, account):
            raise _AccountChanged()
        with self._lock:
            if self._account is None and bind:
                self._account = account
            if self._account is not None and self._account != account:
                raise _AccountChanged()
        return creds


def _login_changed() -> BackendError:
    return BackendError("Sign-in changed during refresh. Retry with the current profile.", status_code=409)


def _snapshot(path: Path):
    try:
        with path.open("rb") as source:
            data = source.read()
            stat = os.fstat(source.fileno())
    except OSError as exc:
        raise _login_changed() from exc
    return data, (stat.st_dev, stat.st_ino, stat.st_mtime_ns, hashlib.sha256(data).digest())


class _RefreshDocument(dict):
    """The pre-request generation. Never merge a response into a later sign-in."""

    def __init__(self, current: AuthCredentials):
        self.path = current.auth_path
        data, self.generation = _snapshot(self.path)
        try:
            raw = json.loads(data)
            owner = _credentials(raw, self.path)
        except (ValueError, AuthError, OverflowError) as exc:
            raise _login_changed() from exc
        if owner != current:
            raise _login_changed()
        super().__init__(raw)

    def verify(self):
        if _snapshot(self.path)[1] != self.generation:
            raise _login_changed()


def _atomic_write_json(path: Path, payload: _RefreshDocument) -> None:
    """Check after staging, including on a retry of a Windows sharing violation."""
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, text, mode=0o600, before_replace=payload.verify)
    data, generation = _snapshot(path)
    if data != text.encode():
        raise _login_changed()
    payload.generation = generation


def _check_rotation_owner(current: AuthCredentials, stored: dict, reply: dict) -> None:
    # Check each source separately. Merging identity and access claims can mask a conflict.
    accounts = {current.account_id}
    users = set()
    for fields in (stored, reply):
        sources = [fields]
        for name in ("access_token", "id_token"):
            value = fields.get(name)
            if isinstance(value, str):
                payload = decode_jwt_payload(value.strip())
                sources.append(payload)
                namespace = payload.get("https://api.openai.com/auth")
                if isinstance(namespace, dict):
                    sources.append(namespace)
        for source in sources:
            for names, values in (
                (("account_id", "chatgpt_account_id"), accounts),
                (("user_id", "chatgpt_user_id"), users),
            ):
                for name in names:
                    value = source.get(name)
                    if value is None:
                        continue
                    if not isinstance(value, str) or not value.strip():
                        raise BackendError("Invalid OAuth identity claim.", status_code=502)
                    values.add(value.strip())
    if len(accounts) > 1 or len(users) > 1:
        raise BackendError("OAuth returned credentials for a different account or user.", status_code=502)


@dataclass(eq=False)
class _IdleWatch:
    stop: threading.Event
    monotonic: Callable[[], float]
    last_use: float


@dataclass(frozen=True)
class _IdleAttempt:
    observed: AuthCredentials
    stop: threading.Event
    ready: Callable[[], bool]

    def eligible(self, current: AuthCredentials) -> bool:
        # Include the account, refresh credential and precise timestamp, even
        # when an external login reused the access token or is already expired.
        return not self.stop.is_set() and current == self.observed and self.ready()


class _Flight:
    __slots__ = ("done", "error", "result", "started")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.started = time.monotonic()
        self.result: AuthCredentials | None = None
        self.error: BaseException | None = None


# One in-process refresh per CODEX_HOME. auth.json stays the source of truth and the
# cross-process dot_bridge_refresh.lock still serialises processes; this table only lets
# threads of one process share a refresh instead of queueing a codex child each.
_FLIGHTS_LOCK = threading.Lock()
_FLIGHTS: dict[str, _Flight] = {}
_IDLE_WATCHES: dict[str, set[_IdleWatch]] = {}
_COOLDOWN_UNTIL: dict[str, float] = {}
_COOLDOWN_REVISION: dict[str, bytes] = {}
_EARLY_NEXT: dict[str, float] = {}
_EXPIRED_FAILURES: dict[str, tuple[tuple[bytes, str | None, bool], float, AuthError]] = {}
FLIGHT_WAIT_SECONDS = 120.0
PROACTIVE_REFRESH_SECONDS = EXPIRY_SKEW_SECONDS
FAILED_REFRESH_COOLDOWN_SECONDS = 60.0
# A renewal of an expired key that failed answers for the same key this long. A report of several calls waits once.
EXPIRED_REFRESH_COOLDOWN_SECONDS = 20.0
# A cold MSIX codex.exe under Defender can take well over 20 s to answer.
APP_SERVER_TIMEOUT_SECONDS = 60.0
# How long an expired token waits for a running ChatGPT Desktop to rotate auth.json itself.
DESKTOP_ROTATION_WAIT_SECONDS = 20.0
DESKTOP_ROTATION_POLL_SECONDS = 0.5
# A refresh key is good for one renewal. If the official program ends while its request is under way, the new key is
# lost, and the next try sends a used one, which can end the whole sign-in. So the program gets the time that its own
# request can take. With a key that has run out it renews before it answers `initialize`, and once more when asked.
RENEWAL_ANSWER_SECONDS = 60.0
# A program that another process left behind and that still runs then hangs.
RENEWAL_LIMIT_SECONDS = 120.0
# The steps of one renewal go on this long. No caller waits longer than FLIGHT_WAIT_SECONDS for them.
LADDER_SECONDS = 200.0
STARTER_SECONDS = 30.0
# Every official program of a profile renews in the last five minutes of a key, and all of them at once. So the bridge
# renews on the last day of the key, or in the last quarter of a shorter one: alone, under its lock, and beside the
# caller, who uses the key that still counts.
EARLY_REFRESH_SECONDS = 86400.0
EARLY_REFRESH_SHARE = 0.25
# A try that brought no new key is repeated after this time, by whichever process comes first.
EARLY_AGAIN_SECONDS = 3600.0
# A key has run out or is refused. An official program of the profile often notices that through the same message, and
# it renews without a lock. So it goes first, and the bridge takes its key.
HEAD_START_SECONDS = 3.0
# A key that the service refuses so soon after it was issued is refused for another reason.
FRESH_KEY_SECONDS = 600.0
# One process looks at the record of the last try at most this often.
EARLY_LOOK_SECONDS = 60.0
# These renew a key that still counts. Nothing is urgent: one program, no wait for others, no direct request.
CALM_REASONS = frozenset({"early", "asked_for"})
# The program ended or was ended before it said what became of the refresh key.
LOST_OUTCOMES = frozenset({"refresh_timeout", "refresh_app_server_exited"})
# The official program waits 45 s for the service. Then it answers, but does not say that the service was silent.
SILENT_SERVICE_SECONDS = 40.0
# A key that the service named as revoked: how long a caller waits for the one try to renew it, which goes on beside
# the answer, and how long the refusal answers for the same auth.json before the service is asked again.
REVOKED_WAIT_SECONDS = 10.0
REVOKED_RECHECK_SECONDS = 300.0
NO_REASON_401 = "HTTP 401 without a reason from the service. A proxy can answer like this."
JSONRPC_METHOD_NOT_FOUND = -32601
# A rotated token issued more than this far from the local clock says the clock is off.
IAT_SKEW_MIN_SECONDS = 60.0


def key_mark(creds: AuthCredentials) -> str:
    """Tells one key from another without showing it."""
    return hashlib.sha256(creds.access_token.encode()).hexdigest()[:32]


def _born(pid: int) -> float | None:
    """What tells a running process from a later one with its PID. None: it does not run.

    On Linux in ticks since the start of the system: a start time as a date moves when the clock is set."""
    import psutil

    try:
        if sys.platform == "linux":
            fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
            return None if fields[0] in ("Z", "X") else float(fields[19])
        return psutil.Process(pid).create_time()
    except (psutil.Error, OSError, ValueError, IndexError):
        return None


# Starts the program from a process that ends at once and says its PID. So it is in no process tree of ours, and whoever
# ends our tree does not end it.
_DETACH = """
import json, subprocess, sys
ways = [{"start_new_session": True}]
if sys.platform == "win32":  # No window, a group of its own, and out of the job if the job allows it.
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    ways = [{"creationflags": flags | subprocess.CREATE_BREAKAWAY_FROM_JOB}, {"creationflags": flags}]
for way in ways:
    try:
        program = subprocess.Popen(sys.argv[1:], stdin=0, stdout=1, stderr=subprocess.DEVNULL, **way)
        said = {"pid": program.pid}
        break
    except OSError as exc:
        said = {"error": exc.strerror or str(exc)}
if "pid" in said and sys.platform == "win32":
    try:  # Of several jobs around us an outer one can hold the program although Windows accepted the first way.
        import ctypes
        held = ctypes.c_int()
        ctypes.windll.kernel32.IsProcessInJob(ctypes.c_void_p(int(program._handle)), None, ctypes.byref(held))
        said["in_job"] = bool(held.value)
    except Exception:
        pass
sys.stderr.write("\\n" + json.dumps(said))
"""


def _start_app_server(argv: list[str], env: dict[str, str]) -> tuple[subprocess.Popen, int, bool]:
    """The pipes, the PID, and whether a Windows job of the caller holds the program and can end it."""
    pipes: dict[str, Any] = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "env": env}
    pipes.update({"creationflags": NO_WINDOW} if os.name == "nt" else {"start_new_session": True})
    try:
        starter = subprocess.Popen([sys.executable, "-I", "-S", "-c", _DETACH, *argv], stderr=subprocess.PIPE, **pipes)
    except OSError:
        starter = None
    if starter is not None:
        assert starter.stderr is not None
        late = threading.Event()
        limit = threading.Timer(STARTER_SECONDS, lambda: (late.set(), starter.kill()))
        limit.daemon = True
        limit.start()
        with starter.stderr:
            lines = starter.stderr.read().splitlines()
        code = starter.wait()
        limit.cancel()
        # The system can write warnings of its own around the answer, for example about LD_PRELOAD.
        for line in reversed(lines):
            try:
                said = json.loads(line)
            except ValueError:
                continue
            if isinstance(said, dict) and isinstance(said.get("pid"), int):
                return starter, said["pid"], said.get("in_job") is True
            if isinstance(said, dict) and "error" in said:
                raise OSError(said["error"])
        if code == 0 or late.is_set():
            # The program perhaps runs, and a second one would use the same key.
            raise OSError("no answer from the process that starts it")
    # No help from the starter, for example after an update that removed its Python. The program itself may be fine.
    proc = subprocess.Popen(argv, stderr=subprocess.DEVNULL, **pipes)
    return proc, proc.pid, False


def run_app_server_rpc(
    argv: list[str],
    *,
    env: dict[str, str],
    requests: list[dict[str, Any]],
    timeout: float,
    opened: Callable[[int, bool], None] | None = None,
) -> dict[Any, dict[str, Any]]:
    """Speak JSON-RPC to `codex app-server` over stdio and return the replies by id.

    Each request waits for its own reply before the next is written, and stdin stays
    open until the last reply (a server that exits on EOF cannot drop a pending refresh).
    Notifications (no id) are written without waiting. Typed AuthError codes:
    refresh_spawn_failed, refresh_timeout, refresh_app_server_exited.

    When its input closes, also at the end of this process, the program finishes a renewal, stores the key and exits.
    Before the first request `opened` gets its PID and whether a Windows job of the caller holds it.
    """
    deadline = time.monotonic() + timeout
    try:
        proc, pid, in_job = _start_app_server(argv, env)
    except OSError as exc:
        raise AuthError(
            f"Could not start `{Path(argv[0]).name} app-server`: {exc.strerror or exc}.", code="refresh_spawn_failed"
        ) from exc
    born = _born(pid)
    lines: queue.Queue[bytes | None] = queue.Queue()

    def pump() -> None:
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                lines.put(raw)
        finally:
            lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    replies: dict[Any, dict[str, Any]] = {}
    asked = None
    try:
        if opened is not None:
            opened(pid, in_job)
        for message in requests:
            if time.monotonic() >= deadline:
                raise AuthError("The app-server request deadline expired.", code="refresh_timeout")
            assert proc.stdin is not None
            try:
                proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode("utf-8"))
                proc.stdin.flush()
            except OSError as exc:
                raise AuthError(
                    "codex app-server closed its input before the refresh.", code="refresh_app_server_exited"
                ) from exc
            want = message.get("id")
            if (message.get("params") or {}).get("refreshToken"):
                asked = want
                deadline = max(deadline, time.monotonic() + RENEWAL_ANSWER_SECONDS)
            while want is not None and want not in replies:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AuthError(
                        f"codex app-server did not answer {message.get('method')} within {timeout:.0f} s.",
                        code="refresh_timeout",
                        details={"unanswered": asked is not None},
                    )
                try:
                    raw = lines.get(timeout=remaining)
                except queue.Empty:
                    continue
                if raw is None:
                    raise AuthError(
                        f"codex app-server exited before answering {message.get('method')}.",
                        code="refresh_app_server_exited",
                    )
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue  # a log line on stdout is not a reply
                if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
                    replies[msg.get("id")] = msg
        return replies
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass  # already gone: nothing left to tell it
        end = time.monotonic() + 5
        while (runs := born is not None and _born(pid) == born) and time.monotonic() < end:
            time.sleep(0.05)
        if runs:
            terminate_process_tree(pid, started=born)  # No request can be under way any more.


def _program_mark(candidate: CodexCandidate) -> str:
    """Tells programs of one source apart without their paths in the report."""
    return hashlib.sha256(candidate.path.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def _account_reply_outcome(replies: dict[Any, dict[str, Any]]) -> str:
    """ok | not_signed_in | refresh_protocol_changed | refresh_rpc_error, from the replies to ids 1 and 2."""
    for rid in (1, 2):
        reply = replies.get(rid)
        if not isinstance(reply, dict):
            return "refresh_protocol_changed"
        error = reply.get("error")
        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            return "refresh_protocol_changed" if code == JSONRPC_METHOD_NOT_FOUND else "refresh_rpc_error"
    result = replies[2].get("result")
    if not isinstance(result, dict) or "account" not in result:
        return "refresh_protocol_changed"
    return "ok" if result.get("account") is not None else "not_signed_in"


def recover_unauthorized(auth: Any, code: str | None, used_token: str, *, refreshed: bool) -> None:
    """The one rule for HTTP 401 of the service, with the typed `code` of its body. Returns to repeat once.

    A code that names the key as revoked gets one try to renew it, then SignInRevoked. Any other 401 is an
    expired key until a renewal fails. A 401 without a code can also come from a proxy, so it never says revoked."""
    if code in TERMINAL_OAUTH_ERROR_CODES:
        if refreshed:
            if auth.newer_key(used_token):
                return  # Another program renewed the key or signed in meanwhile.
            raise auth.refused(code, used_token)
        auth.renew_revoked(code, used_token)
        return
    if code and not re.fullmatch(r"[a-z0-9_]{1,64}", code):
        code = None
    said = f"The service answered HTTP 401 ({code})." if code else NO_REASON_401
    if refreshed:
        raise AuthError(f"{said} A renewed key did not help. Run `dot_bridge doctor --live`.")
    try:
        auth.refresh(previous_access_token=used_token)
    except AuthError as exc:
        if exc.code == "refresh_failed" and not code:
            raise AuthError(f"{NO_REASON_401} {exc}", code=exc.code, details=exc.details) from exc
        raise


class AuthManager:
    """Per-CODEX_HOME credential provider with safe single-flight token refresh.

    Contract for callers that send requests:
    - `read()` refreshes proactively inside `proactive_window` seconds of expiry. A
      non-terminal failure there returns the still-valid token and backs off for
      `FAILED_REFRESH_COOLDOWN_SECONDS`; an expired token always raises.
    - On HTTP 401 call `refresh(previous_access_token=<token sent>)` once and retry
      once. Concurrent 401s with the same token share one refresh.

    Expiry is judged on the server's clock (runtime_env.server_clock_offset), never on a
    local clock alone. The refresh ladder, every step reported in `last_refresh` and in
    `.dot_bridge/refresh-last.json`:
    1. `codex app-server` account/read {refreshToken: true} with the explicit CLI or newest detected CLI,
       the reply parsed and the rotation of auth.json verified;
    2. when the token is already expired, a bounded wait for a running ChatGPT Desktop to
       rotate auth.json itself;
    3. the same handshake with every other discovered codex binary;
    4. direct OAuth refresh, only with --allow-direct-refresh.
    """

    def __init__(
        self,
        codex_home: Path,
        *,
        allow_direct_refresh: bool = False,
        codex_bin: str | None = None,
        oauth_url: str = OAUTH_TOKEN_URL,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
        proactive_window: float = PROACTIVE_REFRESH_SECONDS,
        monotonic: Callable[[], float] | None = None,
        app_server_timeout: float | None = None,
        desktop_wait_seconds: float | None = None,
        in_own_process: bool = False,
    ) -> None:
        self._pin = AccountPin()
        self.codex_home = codex_home
        self.allow_direct_refresh = allow_direct_refresh
        self.in_own_process = in_own_process  # The process of renewal.py. It does not start another one.
        self.codex_bin = codex_bin
        self.oauth_url = oauth_url
        self._http_client = http_client
        self._clock = clock
        # Back-off is a duration, so it runs on a monotonic clock (an injected test clock stands in for both).
        self._monotonic = monotonic or (time.monotonic if clock is time.time else clock)
        self.proactive_window = max(0.0, float(proactive_window))
        self.app_server_timeout = float(
            APP_SERVER_TIMEOUT_SECONDS if app_server_timeout is None else app_server_timeout
        )
        wait = DESKTOP_ROTATION_WAIT_SECONDS if desktop_wait_seconds is None else desktop_wait_seconds
        self.desktop_wait_seconds = max(0.0, float(wait))
        self.last_refresh: dict[str, Any] | None = None
        self._key = os.path.normcase(str(Path(codex_home).expanduser().resolve()))

    def _now(self) -> float:
        """The server's idea of now, as far as it was measured; the local clock otherwise."""
        return self._clock() + server_clock_offset()

    def _renewal_record(self) -> dict[str, Any]:
        try:
            data = json.loads(read_shared(self.codex_home / ".dot_bridge" / OPEN_RENEWAL_NAME))
        except (OSError, ValueError, RecursionError):
            return {}
        return data if isinstance(data, dict) else {}

    def _open_renewal(self) -> dict[str, Any]:
        """The last program that was asked to renew a key: PID, start and the time since the start of the system."""
        data = self._renewal_record()
        good = isinstance(data.get("pid"), int) and data["pid"] > 0
        return data if good and all(isinstance(data.get(k), (int, float)) for k in ("born", "asked")) else {}

    def _note_renewal(self, pid: int = 0, key: str | None = None) -> None:
        """Lets other processes wait for the program after the end of this one. PID 0: before its start."""
        record = {"pid": pid, "born": pid and _born(pid), "asked": time.monotonic(), "asked_at": time.time()}
        old = self._renewal_record()
        record.update({name: old[name] for name in ("early", "key") if name in old})
        if key:
            record["key"] = key
        try:
            atomic_write_text(self.codex_home / ".dot_bridge" / OPEN_RENEWAL_NAME, json.dumps(record) + "\n")
        except OSError as exc:
            if not pid and exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EROFS):
                # The program could not store the new key either.
                raise AuthError(
                    "The key was not renewed, because the disk is full or read-only.",
                    code="refresh_failed",
                    details={"disk": True},
                ) from exc

    def unanswered(self, creds: AuthCredentials) -> bool:
        """The last request to renew this key got no answer, so its refresh key is perhaps used up.

        A second request could end a sign-in that is still good. So nothing that can wait sends one."""
        record, report = self._renewal_record(), load_refresh_report(self.codex_home) or {}
        if not record and (self.codex_home / ".dot_bridge" / OPEN_RENEWAL_NAME).exists():
            return True  # Nobody can read it, so nobody knows.
        asked = record.get("asked_at")
        if record.get("key") != key_mark(creds) or not isinstance(asked, (int, float)):
            return False
        if report.get("caller_ended"):
            return True  # Another program wrote auth.json since, but this is still the key of the request.
        at, attempts = _refresh_timestamp(report.get("at")), report.get("attempts")
        # The report has whole seconds.
        if at is None or not 0 <= at - int(asked) < SILENT_SERVICE_SECONDS or not isinstance(attempts, list):
            return True
        lost = [
            a for a in attempts if isinstance(a, dict) and (a.get("unanswered") or a.get("outcome") in LOST_OUTCOMES)
        ]
        return bool(lost) or not attempts

    def _wait_for_open_renewal(self, idle: _IdleAttempt | None) -> bool:
        """A program that another process started can still have the only copy of the new key. Wait for its end."""
        while (record := self._open_renewal()) and _born(record["pid"]) == record["born"]:
            if idle:
                return False
            if not 0 <= time.monotonic() - record["asked"] < RENEWAL_LIMIT_SECONDS:
                terminate_process_tree(record["pid"], started=record["born"])
                return True
            self._remaining()
            time.sleep(0.2)
        return True

    def _renew_beside(self, creds: AuthCredentials) -> None:
        """Start an early renewal if one is due. The caller does not wait, not even for the start."""
        claims, left = creds.claims, (creds.claims.exp or 0) - self._now()
        if not claims.iat or not claims.exp or claims.iat >= claims.exp or self.codex_bin == "":
            return
        if not creds.refresh_token:
            return  # The login of a tunnel, for example. Whoever made it renews it.
        if left > min(EARLY_REFRESH_SECONDS, (claims.exp - claims.iat) * EARLY_REFRESH_SHARE):
            return
        with _FLIGHTS_LOCK:
            if self._key in _FLIGHTS or self._monotonic() < _EARLY_NEXT.get(self._key, -math.inf):
                return
            _EARLY_NEXT[self._key] = self._monotonic() + EARLY_LOOK_SECONDS
        try:
            # The end of this process waits for the start, a tenth of a second at most, and not for the renewal. Only
            # where that end would end the renewal too, it waits for both.
            threading.Thread(target=self._start_early, args=(creds, left), name="bridge-early", daemon=False).start()
        except RuntimeError:
            pass  # The key still counts, and the next use of it tries again.

    def _start_early(self, creds: AuthCredentials, left: float) -> None:
        from . import renewal

        try:
            # The last five minutes belong to the official programs, if there are any.
            if left <= EXPIRY_SKEW_SECONDS and renewal.official_program_runs():
                return
            if (ends := renewal.ends_with_us()) and not renewal.runs_long():
                return  # A command, and the end of its container would cut off the renewal.
            if not self._claim_early(creds):
                return
            pid = renewal.start(self.codex_home, key_mark(creds), "early", codex_bin=self.codex_bin, wait=False)
            until = time.monotonic() + RENEWAL_LIMIT_SECONDS
            while ends and pid and _born(pid) is not None and time.monotonic() < until:
                time.sleep(0.2)
        except Exception:  # noqa: BLE001 - nobody waits for this, and the key still counts
            return

    def _claim_early(self, creds: AuthCredentials) -> bool:
        """Of many processes the first one renews. A key that nobody can renew is tried once an hour.

        After a try without an answer the key that still counts stays in use until its end."""
        try:
            with FileLock(str(self.codex_home / "dot_bridge_refresh.lock"), timeout=0):
                record = self._renewal_record()
                last = record.get("early")
                if isinstance(last, (int, float)) and 0 <= time.time() - last < EARLY_AGAIN_SECONDS:
                    return False
                if self.unanswered(creds):
                    return False
                atomic_write_text(
                    self.codex_home / ".dot_bridge" / OPEN_RENEWAL_NAME,
                    # Without the time of a request, because this one is none yet.
                    json.dumps({k: v for k, v in record.items() if k != "asked_at"} | {"early": time.time()}) + "\n",
                )
                return True
        except (FileLockTimeout, OSError):
            return False  # Another one renews right now, or nothing can be written here.

    def _refresh_outside(self, previous_access_token: str | None, refresh_reason: str) -> AuthCredentials | None:
        """The renewal in a process that no job of ours can end. None: there is no such way, so it runs in here."""
        from . import renewal

        current = self._pin.check(load_auth_file(self.codex_home))
        if previous_access_token and current.access_token != previous_access_token:
            return None  # Another program was faster. The steps in here find that out without a second process.
        before, last = auth_stamp(self.codex_home), load_refresh_report(self.codex_home)
        pid = renewal.start(
            self.codex_home,
            key_mark(current),
            refresh_reason,
            codex_bin=self.codex_bin,
            direct=self.allow_direct_refresh,
        )
        born = pid and _born(pid)
        if not pid:
            return None
        while True:
            runs = born is not None and _born(pid) == born
            if (found := self._rotated(previous_access_token, before)) is not None:
                self.last_refresh = load_refresh_report(self.codex_home)
                return self._pin.check(found)
            if not runs:
                break
            self._remaining()
            time.sleep(0.2)
        self.last_refresh = load_refresh_report(self.codex_home)
        if self.last_refresh != last and (mark := revoked_sign_in(self.codex_home)):
            raise SignInRevoked(self.codex_home, mark["code"])
        attempts = (self.last_refresh or {}).get("attempts")
        if self.last_refresh == last or not isinstance(attempts, list) or not attempts:
            return None  # It ended before it asked anything. The steps in here find the reason.
        raise self._not_renewed(attempts)

    @contextmanager
    def _watch_idle(self, stop: threading.Event):
        """Observe use across this listener's clients without creating a usage file."""
        watch = _IdleWatch(stop, self._monotonic, self._monotonic())
        with _FLIGHTS_LOCK:
            _IDLE_WATCHES.setdefault(self._key, set()).add(watch)
        try:
            yield watch
        finally:
            with _FLIGHTS_LOCK:
                watches = _IDLE_WATCHES[self._key]
                watches.remove(watch)
                if not watches:
                    del _IDLE_WATCHES[self._key]

    def _note_use(self) -> None:
        with _FLIGHTS_LOCK:
            for watch in _IDLE_WATCHES.get(self._key, ()):
                watch.last_use = watch.monotonic()

    def _refresh_idle(self, idle: _IdleAttempt) -> AuthCredentials | None:
        """Never queue background work behind another refresh or bypass its cooldown."""
        self._pin.check(idle.observed)
        with _FLIGHTS_LOCK:
            if self._key in _FLIGHTS or self._cooling(idle.observed):
                return None
            flight = _FLIGHTS[self._key] = _Flight()
        return self._lead(flight, idle.observed.access_token, "forced", idle=idle)

    def read(self, *, refresh_if_expired: bool = True) -> AuthCredentials:
        self._note_use()
        # A non-refreshing selection binds subsequent reads, even on other
        # threads. Standalone inspection can still follow external logins.
        creds = self._pin.check(load_auth_file(self.codex_home), bind=not refresh_if_expired)
        if not refresh_if_expired:
            return creds
        if mark := revoked_sign_in(self.codex_home):
            checked = _refresh_timestamp(mark.get("checked_at"))
            if checked is not None and 0 <= time.time() - checked < REVOKED_RECHECK_SECONDS:
                raise SignInRevoked(self.codex_home, mark["code"])
            # Ask the service again. Nobody says "revoked" until it repeats the refusal.
            self._save_report(
                {**(load_refresh_report(self.codex_home) or {}), "revoked": {**mark, "asking": time.time()}}
            )
        now = self._now()
        if creds.claims.exp and 0 < creds.claims.exp - now <= 1800:
            from .events import publish

            publish(self.codex_home, "signin.ending", "sign-in", once=creds.claims.exp)
        expired = creds.claims.is_expired(now=now, skew_seconds=0.0)
        if creds.claims.iat and not expired:
            self._renew_beside(creds)
            return creds
        # A key that does not say when it was issued: renewed in its last five minutes, while the caller waits.
        if not creds.claims.is_expired(now=now, skew_seconds=self.proactive_window):
            return creds
        self._pin.check(creds)
        if expired:
            if mark:
                return self.renew_revoked(mark["code"], creds.access_token, "proactive_expiry")
            return self.refresh(previous_access_token=creds.access_token, refresh_reason="proactive_expiry")
        with _FLIGHTS_LOCK:
            if self._cooling(creds):
                return creds
        try:
            return self.refresh(previous_access_token=creds.access_token, refresh_reason="proactive_expiry")
        except AuthError as exc:
            if isinstance(exc, _AccountChanged) or exc.code == "reauth_required":
                raise
            # The token still works; the failure is in last_refresh / refresh-last.json.
            self._cool_down(creds)
            return creds
        except BackendError:
            # Transient network or 5xx failure while the current token still works.
            self._cool_down(creds)
            return creds

    def _cooling(self, creds):
        if (
            self._monotonic() < _COOLDOWN_UNTIL.get(self._key, -math.inf)
            and _COOLDOWN_REVISION.get(self._key) == hashlib.sha256(creds.access_token.encode()).digest()
        ):
            return True
        _COOLDOWN_REVISION.pop(self._key, None)
        _COOLDOWN_UNTIL.pop(self._key, None)
        return False

    def _cool_down(self, creds) -> None:
        with _FLIGHTS_LOCK:
            _COOLDOWN_REVISION[self._key] = hashlib.sha256(creds.access_token.encode()).digest()
            _COOLDOWN_UNTIL[self._key] = self._monotonic() + FAILED_REFRESH_COOLDOWN_SECONDS

    def refresh(
        self,
        *,
        previous_access_token: str | None = None,
        refresh_reason: str = "unauthorized_recovery",
    ) -> AuthCredentials:
        """Single-flight refresh: one per CODEX_HOME in this process, one across processes.

        A thread that finds a refresh in flight waits and reuses its result or error,
        unless that result is the very token this caller was refused with.
        """
        self._note_use()
        # The same key and the same means to renew it. Another manager can have a program or a right that this lacks.
        key = (
            (hashlib.sha256(previous_access_token.encode()).digest(), self.codex_bin, self.allow_direct_refresh)
            if previous_access_token
            else None
        )
        with _FLIGHTS_LOCK:
            failed = _EXPIRED_FAILURES.get(self._key)
        if (
            failed
            and failed[0] == key
            and self._monotonic() < failed[1]
            and self._published_successor(previous_access_token) is None
        ):
            raise failed[2]
        try:
            return self._refresh_shared(previous_access_token, refresh_reason)
        except AuthError as exc:
            if key and exc.code == "refresh_failed" and refresh_reason != "forced":
                until = self._monotonic() + EXPIRED_REFRESH_COOLDOWN_SECONDS
                with _FLIGHTS_LOCK:
                    _EXPIRED_FAILURES[self._key] = (key, until, exc)
            raise

    def _refresh_shared(self, previous_access_token, refresh_reason) -> AuthCredentials:
        deadline = current_deadline()
        for _ in range(2):
            if deadline is not None and deadline <= time.monotonic():
                raise BackendError("Token refresh timed out.", status_code=504)
            with _FLIGHTS_LOCK:
                flight = _FLIGHTS.get(self._key)
                leader = flight is None
                if leader:
                    flight = _FLIGHTS[self._key] = _Flight()
            assert flight is not None
            if leader:
                # Callers can leave while the owner finishes persisting a single-use rotation.
                try:
                    # The end of the caller's budget ends its wait below, never the renewal. Without direct OAuth a
                    # program does the work, and it goes on after the end of this process.
                    until = flight.started + LADDER_SECONDS
                    thread = threading.Thread(
                        target=self._bounded_lead,
                        args=(
                            flight,
                            previous_access_token,
                            refresh_reason,
                            until,
                        ),
                        name="bridge-refresh",
                        daemon=not self.allow_direct_refresh,
                    )
                    thread.start()
                except (RuntimeError, OSError) as exc:
                    with _FLIGHTS_LOCK:
                        _FLIGHTS.pop(self._key, None)
                    flight.error = BackendError("Cannot start credential refresh.", status_code=503)
                    flight.done.set()
                    raise flight.error from exc
            # Do not replace a live rotation on timeout. A persisted successor
            # can satisfy followers even if its owner is stuck after publication.
            until = flight.started + FLIGHT_WAIT_SECONDS
            if deadline is not None:
                until = min(until, deadline)
            while not flight.done.is_set():
                if not leader and previous_access_token and (deadline is None or deadline > time.monotonic()):
                    current = self._published_successor(previous_access_token)
                    if current is not None:
                        return current
                remaining = until - time.monotonic()
                if remaining <= 0:
                    break
                flight.done.wait(min(1.0, remaining))
            if not flight.done.is_set():
                if deadline is not None:
                    raise BackendError("Token refresh timed out.", status_code=504)
                raise AuthError("Token refresh is still running in another thread. Retry later.", code="refresh_busy")
            if flight.error is not None:
                raise flight.error
            result = flight.result
            if result is not None and not (previous_access_token and result.access_token == previous_access_token):
                return self._pin.check(result)
            if leader:
                break
        raise AuthError("Token refresh returned the rejected token. Run `codex login`.", code="refresh_failed")

    def _published_successor(self, previous):
        # A follower only reads. Do not contend with a live file publisher.
        try:
            with FileLock(self.codex_home / "auth.lock", timeout=0):
                current = load_auth_file(self.codex_home)
        except (AuthError, FileLockTimeout, OSError):
            return None
        if current.access_token != previous and not current.claims.is_expired(now=self._now(), skew_seconds=0):
            return self._pin.check(current)
        return None

    def _bounded_lead(self, flight, previous, reason, deadline):
        with request_deadline(deadline):
            try:
                self._lead(flight, previous, reason)
            except Exception:
                # _lead publishes the original failure to all waiters.
                return

    def _lead(
        self,
        flight: _Flight,
        previous_access_token: str | None,
        refresh_reason: str,
        *,
        idle: _IdleAttempt | None = None,
    ) -> AuthCredentials | None:
        try:
            from .recovery import track

            with track(self.codex_home, "credential_refresh"):
                flight.result = self._refresh_locked(previous_access_token, refresh_reason, idle=idle)
            if flight.result is None:
                # An idle attempt yielded to activity. Foreground waiters elect
                # a new leader instead of accepting a skipped rotation.
                return None
            self._note_use()
            with _FLIGHTS_LOCK:
                _COOLDOWN_UNTIL.pop(self._key, None)
                _COOLDOWN_REVISION.pop(self._key, None)
            return flight.result
        except BaseException as exc:
            # A refusal by the service itself is on record (revoked_sign_in). Idle maintenance goes on after a sign-in.
            if (
                isinstance(exc, AuthError)
                and exc.code == "reauth_required"
                and refresh_reason not in TERMINAL_OAUTH_ERROR_CODES
            ):
                with _FLIGHTS_LOCK:
                    for watch in _IDLE_WATCHES.get(self._key, ()):
                        watch.stop.set()
            # Waiting threads get the leader's error; an interrupt stays with the leader's thread.
            flight.error = (
                exc
                if isinstance(exc, Exception)
                else AuthError("Token refresh was interrupted. Retry.", code="refresh_busy")
            )
            raise
        finally:
            with _FLIGHTS_LOCK:
                if _FLIGHTS.get(self._key) is flight:
                    del _FLIGHTS[self._key]
            flight.done.set()

    @staticmethod
    def _remaining(limit: float = 30.0):
        deadline = current_deadline()
        if deadline is None:
            return limit
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BackendError("Token refresh timed out.", status_code=504)
        return min(limit, remaining)

    def _refresh_locked(
        self, previous_access_token: str | None, refresh_reason: str, *, idle: _IdleAttempt | None = None
    ) -> AuthCredentials | None:
        """Uses dot_bridge_refresh.lock around the app-server steps so the child `codex`
        process can freely acquire `$CODEX_HOME/auth.lock` without self-deadlocking.
        Acquires `$CODEX_HOME/auth.lock` strictly inside direct OAuth (`_refresh_direct_oauth`).
        """
        if not idle:
            make_directory(self.codex_home, parents=True, exist_ok=True)
        if not idle and not self.in_own_process:
            from . import renewal

            if renewal.held_by_job() and (found := self._refresh_outside(previous_access_token, refresh_reason)):
                return found
        coord_lock = self.codex_home / "dot_bridge_refresh.lock"
        try:
            with FileLock(str(coord_lock), timeout=0 if idle else self._remaining()):
                self._remaining()
                if not self._wait_for_open_renewal(idle):
                    return None
                return self._refresh_strategies(previous_access_token, refresh_reason, idle=idle)
        except FileLockTimeout as exc:
            if idle:
                return None
            raise AuthError("Another process holds the token refresh lock. Retry later.", code="refresh_busy") from exc

    def _refresh_strategies(
        self, previous_access_token: str | None, refresh_reason: str, *, idle: _IdleAttempt | None = None
    ) -> AuthCredentials | None:
        # Re-read after acquiring lock: Codex CLI or another worker may already have rotated auth.json.
        current = self._pin.check(load_auth_file(self.codex_home))
        if idle and not idle.eligible(current):
            return None
        if (
            previous_access_token
            and current.access_token != previous_access_token
            and not current.claims.is_expired(now=self._now(), skew_seconds=0.0)
        ):
            return self._succeeded(current, "already_rotated", None, [])

        attempts: list[dict[str, Any]] = []
        candidates, unavailable = self._codex_candidates()
        # A program that did not answer the last time goes last. Otherwise it could keep the others away for days.
        last = (load_refresh_report(self.codex_home) or {}).get("attempts")
        silent = [a.get("unanswered") for a in last if isinstance(a, dict)] if isinstance(last, list) else []
        candidates = sorted(candidates, key=lambda candidate: _program_mark(candidate) in silent)
        expired = current.claims.is_expired(now=self._now(), skew_seconds=0.0)
        urgent = expired or refresh_reason not in ("proactive_expiry", *CALM_REASONS)
        calm = refresh_reason in CALM_REASONS and not expired
        unanswered = False
        if refresh_reason == "unauthorized_recovery" and previous_access_token and not expired:
            age = current.refresh_age_seconds(self._clock())
            if age is not None and age < FRESH_KEY_SECONDS:
                raise AuthError(
                    f"The service refuses a key that is only {age:.0f} s old, so another renewal does not help. "
                    "Run `dot_bridge doctor --live`."
                )
        if refresh_reason in TERMINAL_OAUTH_ERROR_CODES and current.access_token == previous_access_token:
            revoked = refresh_reason
        else:
            revoked = (revoked_sign_in(self.codex_home, asking=True) or {}).get("code")
        if revoked:
            # One program, no wait for the desktop app: a renewal of a revoked key is unlikely.
            urgent = False
        if calm and self.unanswered(current):
            from .model_cli import login_command

            raise AuthError(
                "The last request to renew this token got no answer, so its refresh token is perhaps used up. A second "
                "request could end the sign-in. Use the access token until it ends, or sign in again: "
                f"{login_command(self.codex_home)}",
                code="refresh_failed",
            )
        if revoked or calm:
            candidates = candidates[:1]
        if urgent and not idle:
            from . import renewal

            if renewal.official_program_runs():
                first = self._wait_for_external_rotation(previous_access_token, attempts, seconds=HEAD_START_SECONDS)
                if first is not None:
                    return self._succeeded(first, "desktop_rotation", None, attempts)
        for index, candidate in enumerate(candidates):
            self._remaining()
            if index == 1 and urgent:
                waited = self._wait_for_external_rotation(previous_access_token, attempts, idle=idle)
                if waited is not None:
                    return self._succeeded(waited, "desktop_rotation", None, attempts)
            self._remaining()
            latest = self._pin.check(load_auth_file(self.codex_home))
            if idle and not idle.eligible(latest):
                return None
            refreshed = self._try_app_server(candidate, previous_access_token, attempts)
            if refreshed is not None:
                return self._succeeded(refreshed, "app_server", candidate.source, attempts)
            unanswered = bool(attempts[-1].get("unanswered")) and not expired
            if unanswered:
                break  # The refresh key is perhaps used up, so no second program asks at once.
        self._remaining()
        if (len(candidates) <= 1 or unanswered) and urgent:
            waited = self._wait_for_external_rotation(previous_access_token, attempts, idle=idle)
            if waited is not None:
                return self._succeeded(waited, "desktop_rotation", None, attempts)

        self._remaining()
        if idle and idle.stop.is_set():
            return None
        # Direct OAuth requires explicit opt-in even if `codex` is absent, preventing
        # accidental consumption of Codex CLI's rotating refresh_token.
        if unanswered or calm or not self.allow_direct_refresh:
            if revoked and previous_access_token and (found := self._rotated(previous_access_token, None)):
                return self._succeeded(found, "already_rotated", None, attempts)
            self._report("failed", None, None, attempts, revoked=(revoked, current) if revoked else None)
            if revoked:
                raise SignInRevoked(self.codex_home, revoked)
            if not candidates:
                raise AuthError(
                    "ChatGPT token needs a refresh and no codex binary is available "
                    f"({unavailable or 'disabled'}). "
                    "Run `codex login`, set --codex-bin or DOT_BRIDGE_CODEX_BIN, "
                    "or pass --allow-direct-refresh to permit direct OAuth refresh.",
                    code="refresh_unavailable",
                    details={"attempts": attempts},
                )
            raise self._not_renewed(attempts)

        auth_lock = self.codex_home / "auth.lock"
        with FileLock(str(auth_lock), timeout=0 if idle else self._remaining()):
            self._remaining()
            latest = self._pin.check(load_auth_file(self.codex_home))
            if idle and not idle.eligible(latest):
                return None
            if (
                previous_access_token
                and latest.access_token != previous_access_token
                and not latest.claims.is_expired(now=self._now(), skew_seconds=0.0)
            ):
                return self._succeeded(latest, "already_rotated", None, attempts)
            try:
                self._refresh_token_rotated = False
                refreshed = self._refresh_direct_oauth(latest, refresh_reason=refresh_reason)
                if previous_access_token and refreshed.access_token == previous_access_token:
                    raise AuthError(
                        "Token refresh returned the rejected token. Run `codex login`.", code="refresh_failed"
                    )
            except (AuthError, BackendError) as exc:
                attempt = {"strategy": "direct_oauth", "outcome": exc.code}
                if exc.details.get("rotation_save_failed"):
                    attempt["warning"] = (
                        "The rotated refresh credential could not be saved. You may need to sign in again."
                    )
                attempts.append(attempt)
                if revoked and isinstance(exc, AuthError) and not isinstance(exc, SignInRevoked):
                    exc = SignInRevoked(self.codex_home, revoked)
                refusal = (exc.reason, latest) if isinstance(exc, SignInRevoked) else None
                self._report("failed", None, None, attempts, revoked=refusal)
                raise exc
            attempts.append({"strategy": "direct_oauth", "outcome": "rotated"})
            return self._succeeded(refreshed, "direct_oauth", None, attempts)

    def _not_renewed(self, attempts: list[dict[str, Any]]) -> AuthError:
        from .model_cli import login_command

        if {a["outcome"] for a in attempts if a["strategy"] == "app_server"} == {"not_signed_in"}:
            # It says the same when the service refuses the refresh key for good.
            return AuthError(
                "codex app-server reports no signed-in account for this home. Sign in again: "
                f"{login_command(self.codex_home)}",
                code="reauth_required",
                details={"attempts": attempts},
            )
        summary = ", ".join(f"{a['strategy']}[{a.get('binary_source') or '-'}]={a['outcome']}" for a in attempts)
        return AuthError(
            f"ChatGPT token refresh did not rotate auth.json ({summary}). If the network works, sign in again: "
            f"{login_command(self.codex_home)} (or pass --allow-direct-refresh to permit direct OAuth refresh).",
            code="refresh_failed",
            details={"attempts": attempts},
        )

    def _codex_candidates(self) -> tuple[list[CodexCandidate], str | None]:
        """Binaries for the app-server steps, explicit first. An empty `codex_bin` disables them."""
        if self.codex_bin is not None and not self.codex_bin:
            return [], "disabled"
        try:
            found = codex_candidates(self.codex_bin)
        except OSError as exc:
            return [], str(exc)
        if not found:
            return [], "none configured, none on PATH, no OpenAI.Codex package"
        return refresh_order(found), None

    def _try_app_server(
        self,
        candidate: CodexCandidate,
        previous_access_token: str | None,
        attempts: list[dict[str, Any]],
    ) -> AuthCredentials | None:
        attempt: dict[str, Any] = {"strategy": "app_server", "binary_source": candidate.source}
        env = codex_child_env()
        env["CODEX_HOME"] = str(self.codex_home)
        before, key = auth_stamp(self.codex_home), key_mark(load_auth_file(self.codex_home))

        def opened(pid: int, in_job: bool = False) -> None:
            if in_job and not self.in_own_process:  # The service that started renewal.py has a job of its own.
                attempt["in_job"] = True
            self._note_renewal(pid, key)

        try:
            self._note_renewal(key=key)
            replies = run_app_server_rpc(
                [candidate.path, "app-server"],
                env=env,
                requests=[
                    {
                        "id": 1,
                        "method": "initialize",
                        "params": {"clientInfo": {"name": "dot_bridge", "version": __version__}},
                    },
                    {"method": "initialized"},
                    {"id": 2, "method": "account/read", "params": {"refreshToken": True}},
                ],
                # Not less at the end of the ladder. A program that is ended early can lose the new key.
                timeout=self.app_server_timeout,
                opened=opened,
            )
            outcome = _account_reply_outcome(replies)
        except AuthError as exc:
            if exc.code == "reauth_required" or exc.details.get("disk"):
                attempts.append(dict(attempt, outcome=exc.code))
                self._report("failed", None, None, attempts)
                raise
            outcome = exc.code
            if exc.details.get("unanswered"):
                attempt["unanswered"] = _program_mark(candidate)
        # The disk decides. The program can store a new key and still answer with an error, or not at all.
        rotated = self._rotated(previous_access_token, before)
        outcome = "rotated" if rotated is not None else "not_rotated" if outcome == "ok" else outcome
        attempts.append(dict(attempt, outcome=outcome))
        return rotated

    def _rotated(self, previous_access_token: str | None, before: tuple[int, int] | None) -> AuthCredentials | None:
        """auth.json now holds a different, usable token; None otherwise.

        A new token that looks expired on this clock is judged by its own issue time:
        the server just minted it, so `iat` measures how far the local clock is off.
        """
        try:
            updated = self._pin.check(load_auth_file(self.codex_home))
        except _AccountChanged:
            raise
        except AuthError:
            return None
        if previous_access_token is not None:
            if updated.access_token == previous_access_token:
                return None
        elif auth_stamp(self.codex_home) == before:
            return None
        if not updated.claims.is_expired(now=self._now(), skew_seconds=0.0):
            return updated
        iat = updated.claims.iat
        if iat is not None and abs(iat - self._clock()) >= IAT_SKEW_MIN_SECONDS:
            note_clock_offset(iat - self._clock(), "token_iat")
            if not updated.claims.is_expired(now=self._now(), skew_seconds=0.0):
                return updated
        return None

    def _wait_for_external_rotation(
        self,
        previous_access_token: str | None,
        attempts: list[dict[str, Any]],
        *,
        idle: _IdleAttempt | None = None,
        seconds: float | None = None,
    ) -> AuthCredentials | None:
        """ChatGPT Desktop refreshes the shared auth.json on its own; give it a bounded chance.

        `seconds`: the head start before our first try. It is no step of the ladder, so it is not reported."""
        if self.desktop_wait_seconds <= 0:
            return None
        before = auth_stamp(self.codex_home)
        wait = min(self._remaining(self.desktop_wait_seconds), math.inf if seconds is None else seconds)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            delay = min(DESKTOP_ROTATION_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
            if idle:
                if idle.stop.wait(delay) or not idle.ready():
                    return None
            else:
                time.sleep(delay)
            if auth_stamp(self.codex_home) == before:
                continue
            rotated = self._rotated(previous_access_token, before)
            if rotated is not None:
                attempts.append({"strategy": "desktop_rotation", "outcome": "rotated"})
                return rotated
            before = auth_stamp(self.codex_home)
        if seconds is None:
            attempts.append({"strategy": "desktop_rotation", "outcome": "not_rotated", "waited_s": wait})
        return None

    def _succeeded(
        self, creds: AuthCredentials, strategy: str, binary_source: str | None, attempts: list[dict[str, Any]]
    ) -> AuthCredentials:
        self._pin.check(creds)
        self._report("ok", strategy, binary_source, attempts)
        return creds

    def renew_revoked(self, code: str, used_token: str, refresh_reason: str | None = None) -> AuthCredentials:
        """The service named this key as revoked, so a new one is unlikely. The caller waits a moment for it only.

        The program is not ended. If it stores a new key later, that key ends the record of the refusal."""
        outer = current_deadline()
        try:
            with request_deadline(time.monotonic() + REVOKED_WAIT_SECONDS):
                return self.refresh(previous_access_token=used_token, refresh_reason=refresh_reason or code)
        except BackendError as exc:
            if exc.status_code != 504 or (outer is not None and outer <= time.monotonic()):
                raise
            raise self.refused(code, used_token) from exc

    def newer_key(self, used_token: str) -> bool:
        return self._published_successor(used_token) is not None

    def refused(self, code: str, used_token: str) -> SignInRevoked:
        """The service refused a key that was renewed a moment ago. Put that on record, as `refresh` does."""
        creds = load_auth_file(self.codex_home)
        if creds.access_token == used_token:
            self._report("failed", None, None, [], revoked=(code, creds))
        return SignInRevoked(self.codex_home, code)

    def _revoked_mark(self, revoked: tuple[str, AuthCredentials] | None, now: str) -> dict[str, Any] | None:
        """What `revoked_sign_in` reads. A later failure of another kind keeps the refusal of the same auth.json."""
        old = revoked_sign_in(self.codex_home, asking=True)
        if revoked is None:
            return old
        code, creds = revoked
        # The stamp comes first: a sign-in at this moment gets no mark, or one that its own write ends.
        stamp = auth_stamp(self.codex_home)
        try:
            here = load_auth_file(self.codex_home)
        except AuthError:
            return None
        if stamp is None or (here.access_token, here.refresh_token) != (creds.access_token, creds.refresh_token):
            return None
        since = old["since"] if old and isinstance(old.get("since"), str) else now
        return {"code": code, "since": since, "checked_at": now, "auth_stamp": list(stamp)}

    def _report(
        self,
        status: str,
        strategy: str | None,
        binary_source: str | None,
        attempts: list[dict[str, Any]],
        *,
        revoked: tuple[str, AuthCredentials] | None = None,
    ) -> None:
        """Record the outcome for doctor and gateway status. No token or account data."""
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        report = {
            "status": status,
            "strategy": strategy,
            "binary_source": binary_source,
            "fallback_used": (bool(strategy) and strategy not in ("app_server", "already_rotated"))
            or any(a["outcome"] != "rotated" for a in attempts),
            "attempts": attempts,
            "at": now,
            "clock": clock_skew_report(),
        }
        if status == "failed" and (mark := self._revoked_mark(revoked, now)):
            report["revoked"] = mark
            from .events import publish

            publish(self.codex_home, "signin.ended", "sign-in", once=mark["since"])
        if attempts and attempts[-1]["strategy"] == "direct_oauth":
            report["refresh_token_rotated"] = self._refresh_token_rotated
            if warning := attempts[-1].get("warning"):
                report["warning"] = warning
        self.last_refresh = report
        self._save_report(report)

    def _save_report(self, report: dict[str, Any]) -> None:
        try:
            atomic_write_text(
                self.codex_home / ".dot_bridge" / REFRESH_REPORT_NAME, json.dumps(report, indent=2) + "\n"
            )
        except OSError:
            pass  # the report is diagnostics only; the refresh result stands either way

    def _refresh_direct_oauth(
        self,
        current: AuthCredentials,
        *,
        refresh_reason: str = "unauthorized_recovery",
    ) -> AuthCredentials:
        if not current.refresh_token:
            raise AuthError(
                f"Cannot refresh token for {current.auth_path}: no refresh_token present. Run `codex login`.",
                code="reauth_required",
            )
        auth_path = current.auth_path
        raw = _RefreshDocument(current)
        target_dict = raw.get("tokens") if isinstance(raw.get("tokens"), dict) else raw
        _check_rotation_owner(current, target_dict, {})
        if refresh_reason in TERMINAL_OAUTH_ERROR_CODES:
            refresh_reason = "unauthorized_recovery"
        reason = (
            refresh_reason if refresh_reason in ("proactive_expiry", "unauthorized_recovery", "forced") else "forced"
        )
        body = {
            "client_id": OAUTH_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_reason": reason,
            "refresh_token": current.refresh_token,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": codex_cli_user_agent(),
            "originator": "codex_cli_rs",
        }
        import httpx

        client = self._http_client
        own_client = client is None
        if client is None:
            client = make_httpx_client(timeout=20.0)
        try:
            resp = client.post(
                self.oauth_url,
                json=body,
                headers=headers,
                timeout=self._remaining(20.0),
            )
        except httpx.HTTPError as exc:
            raise BackendError(
                f"Transient network error during OAuth token refresh (retry later): {exc}",
                status_code=503,
            ) from exc
        finally:
            if own_client:
                client.close()

        if resp.status_code != 200:
            check_status(self, resp)
            err_code = _extract_oauth_error_code(resp)
            if resp.status_code in (400, 401) and err_code in TERMINAL_OAUTH_ERROR_CODES:
                raise SignInRevoked(self.codex_home, err_code)
            if resp.status_code == 429 or resp.status_code >= 500:
                retry_hdr = resp.headers.get("Retry-After")
                retry_secs: float | None = None
                if retry_hdr and retry_hdr.strip().isdigit():
                    retry_secs = min(float(int(retry_hdr.strip())), 86400.0)
                raise BackendError(
                    f"Transient OAuth token refresh failure (HTTP {resp.status_code}); retry later.",
                    status_code=resp.status_code,
                    retry_after=retry_secs,
                )
            raise AuthError(
                f"OAuth token refresh returned HTTP {resp.status_code}"
                + (f" ({err_code})" if err_code else "")
                + ". Run `codex login` for this profile.",
                code="reauth_required" if resp.status_code in (400, 401) else "auth_error",
            )
        try:
            token_data = resp.json()
        except ValueError as exc:
            raise BackendError("OAuth token refresh returned non-JSON payload.", status_code=502) from exc

        if not isinstance(token_data, dict):
            raise BackendError("OAuth token refresh response must be an object.", status_code=502)

        raw.verify()
        _check_rotation_owner(current, target_dict, token_data)
        # Under auth.lock the issuer may already have revoked the previous single-use credential.
        rotated = token_data.get("refresh_token")
        if isinstance(rotated, str) and rotated.strip() and rotated.strip() != current.refresh_token:
            target_dict["refresh_token"] = rotated.strip()
            try:
                _atomic_write_json(auth_path, raw)
            except OSError as exc:
                raise BackendError(
                    "Could not save the rotated refresh credential. Check disk space and permissions. "
                    "You may need to sign in again.",
                    status_code=503,
                    details={"rotation_save_failed": True},
                ) from exc
            self._refresh_token_rotated = True

        new_access = token_data.get("access_token")
        if not isinstance(new_access, str) or not new_access.strip():
            raise BackendError("OAuth token refresh response did not contain access_token.", status_code=502)
        identity = token_data.get("id_token")
        now = self._now()
        for is_identity, value in ((False, new_access), (True, identity)):
            if value is None:
                continue
            claims = decode_jwt_payload(value.strip()) if isinstance(value, str) else {}
            if is_identity and not claims:
                raise BackendError("OAuth returned an invalid identity token.", status_code=502)
            if "exp" in claims:
                expiry = claims["exp"]
                if type(expiry) is not int and not (type(expiry) is float and math.isfinite(expiry)):
                    raise BackendError("OAuth returned an invalid expiry.", status_code=502)
                if expiry <= now:
                    raise BackendError("OAuth returned expired credentials.", status_code=502)
        if new_access.strip() == current.access_token:
            # Only the recoverable rotation may survive this failure.
            raise AuthError("Token refresh returned unchanged access. Run `codex login`.", code="refresh_failed")
        if identity is not None:
            target_dict["id_token"] = identity.strip()
        target_dict["access_token"] = new_access.strip()
        try:
            candidate = _credentials(raw, auth_path)
        except (AuthError, ValueError, OverflowError) as exc:
            raise BackendError("OAuth returned unusable credentials.", status_code=502) from exc
        if candidate.account_id != current.account_id or candidate.claims.chatgpt_account_id not in (
            None,
            current.account_id,
        ):
            raise BackendError("OAuth returned credentials for a different account.", status_code=502)
        if candidate.claims.is_expired(now=self._now(), skew_seconds=0.0):
            raise BackendError("OAuth returned expired access.", status_code=502)
        raw["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        try:
            _atomic_write_json(auth_path, raw)
        except OSError as exc:
            raise BackendError(
                "Could not save refreshed access. Check disk space and permissions.", status_code=503
            ) from exc
        raw.verify()
        return _credentials(raw, auth_path)
