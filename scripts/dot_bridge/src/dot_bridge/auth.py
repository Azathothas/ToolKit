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
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from filelock import FileLock

from .errors import AuthError, BackendError
from .runtime_env import codex_cli_user_agent, make_httpx_client, run_subprocess_tree_safe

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
    try:
        raw = resp.content[:MAX_OAUTH_ERROR_BODY_BYTES]
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    err = data.get("error")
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

    def is_expired(self, *, now: float | None = None, skew_seconds: float = EXPIRY_SKEW_SECONDS) -> bool:
        if self.exp is None:
            return False
        current = time.time() if now is None else now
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

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "auth_path": str(self.auth_path),
            "account_id": self.account_id,
            "has_access_token": bool(self.access_token),
            "has_refresh_token": bool(self.refresh_token),
            "claims": self.claims.to_safe_dict(),
        }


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
    exp = int(exp_raw) if isinstance(exp_raw, (int, float)) else None

    return JwtClaims(
        email=str(email) if isinstance(email, str) and email else None,
        chatgpt_account_id=str(account_id) if isinstance(account_id, str) and account_id else None,
        chatgpt_user_id=str(user_id) if isinstance(user_id, str) and user_id else None,
        chatgpt_plan_type=str(plan_type) if isinstance(plan_type, str) and plan_type else None,
        chatgpt_account_is_fedramp=is_fedramp,
        exp=exp,
        chatgpt_subscription_active_until=str(active_until) if isinstance(active_until, str) and active_until else None,
        chatgpt_residency_requirement=str(residency) if isinstance(residency, str) and residency else None,
    )


def load_auth_file(codex_home: Path) -> AuthCredentials:
    """Read $CODEX_HOME/auth.json fresh from disk."""
    auth_path = codex_home / "auth.json"
    if not auth_path.is_file():
        raise AuthError(f"No ChatGPT login in {auth_path}. Run `codex login` for this profile.")
    try:
        raw = json.loads(auth_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise AuthError(f"Could not read {auth_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise AuthError(f"Invalid auth.json format in {auth_path}.")

    tokens = raw.get("tokens")
    if not isinstance(tokens, dict):
        tokens = raw

    access_token = tokens.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise AuthError(f"No ChatGPT access_token in {auth_path}. Run `codex login`.")

    id_token = tokens.get("id_token") if isinstance(tokens.get("id_token"), str) else None
    refresh_token = tokens.get("refresh_token") if isinstance(tokens.get("refresh_token"), str) else None
    claims = extract_claims(access_token, id_token=id_token)

    account_id = tokens.get("account_id")
    if not isinstance(account_id, str) or not account_id.strip():
        account_id = claims.chatgpt_account_id
    if not account_id:
        raise AuthError(f"No account_id found in {auth_path} or access token claims.")

    return AuthCredentials(
        access_token=access_token.strip(),
        account_id=account_id.strip(),
        refresh_token=refresh_token.strip() if refresh_token else None,
        claims=claims,
        auth_path=auth_path,
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically via temp file in same directory + os.replace with Windows IO retry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        last_err: OSError | None = None
        for attempt in range(1, 12):
            try:
                os.replace(tmp_path, path)
                return
            except OSError as exc:
                last_err = exc
                time.sleep(0.05 * attempt)
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


class AuthManager:
    """Per-CODEX_HOME credential provider with safe single-flight token refresh."""

    def __init__(
        self,
        codex_home: Path,
        *,
        allow_direct_refresh: bool = False,
        codex_bin: str | None = None,
        oauth_url: str = OAUTH_TOKEN_URL,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.codex_home = codex_home
        self.allow_direct_refresh = allow_direct_refresh
        self.codex_bin = codex_bin
        self.oauth_url = oauth_url
        self._http_client = http_client

    def read(self, *, refresh_if_expired: bool = True) -> AuthCredentials:
        creds = load_auth_file(self.codex_home)
        if refresh_if_expired and creds.claims.is_expired():
            return self.refresh(previous_access_token=creds.access_token, refresh_reason="proactive_expiry")
        return creds

    def refresh(
        self,
        *,
        previous_access_token: str | None = None,
        refresh_reason: str = "unauthorized_recovery",
    ) -> AuthCredentials:
        """Single-flight refresh.

        Uses dot_bridge_refresh.lock around Strategy 1 (`codex app-server`) so the child
        `codex` process can freely acquire `$CODEX_HOME/auth.lock` without self-deadlocking.
        Acquires `$CODEX_HOME/auth.lock` strictly inside Strategy 2 (`_refresh_direct_oauth`).
        """
        self.codex_home.mkdir(parents=True, exist_ok=True)
        coord_lock = self.codex_home / "dot_bridge_refresh.lock"
        with FileLock(str(coord_lock), timeout=30):
            # Re-read after acquiring lock: Codex CLI or another worker may already have rotated auth.json.
            current = load_auth_file(self.codex_home)
            if (
                previous_access_token
                and current.access_token != previous_access_token
                and not current.claims.is_expired()
            ):
                return current

            # Strategy 1: Prefer Codex CLI's own app-server refresh so its rotating refresh_token stays intact.
            codex_exe = self._find_codex_binary()
            if codex_exe is not None:
                refreshed = self._refresh_via_codex_app_server(
                    codex_exe,
                    previous_access_token=previous_access_token,
                )
                if refreshed is not None:
                    return refreshed

            # Strategy 2: Direct OAuth refresh requires explicit opt-in even if `codex` is absent from PATH,
            # preventing accidental consumption of Codex CLI's rotating refresh_token.
            if not self.allow_direct_refresh:
                if codex_exe is None:
                    raise AuthError(
                        "ChatGPT token expired and `codex` was not found on PATH. "
                        "Run `codex login` or pass --allow-direct-refresh to permit direct OAuth refresh."
                    )
                raise AuthError(
                    "ChatGPT token expired and `codex app-server` refresh did not rotate auth.json. "
                    "Run `codex login` or pass --allow-direct-refresh to permit direct OAuth refresh."
                )

            auth_lock = self.codex_home / "auth.lock"
            with FileLock(str(auth_lock), timeout=30):
                latest = load_auth_file(self.codex_home)
                if (
                    previous_access_token
                    and latest.access_token != previous_access_token
                    and not latest.claims.is_expired()
                ):
                    return latest
                return self._refresh_direct_oauth(latest, refresh_reason=refresh_reason)

    def _find_codex_binary(self) -> str | None:
        if self.codex_bin is not None:
            return self.codex_bin if self.codex_bin else None
        return shutil.which("codex")

    def _refresh_via_codex_app_server(
        self,
        codex_exe: str,
        *,
        previous_access_token: str | None = None,
    ) -> AuthCredentials | None:
        env = dict(os.environ)
        env["CODEX_HOME"] = str(self.codex_home)
        requests_payload = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "dot_bridge", "version": "0.1.0"}},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "account/read",
                    "params": {"refreshToken": True},
                }
            )
            + "\n"
        )
        try:
            proc = run_subprocess_tree_safe(
                [codex_exe, "app-server"],
                input_text=requests_payload,
                env=env,
                timeout=20.0,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0 and not proc.stdout:
            return None
        updated = load_auth_file(self.codex_home)
        if updated.claims.is_expired():
            return None
        if previous_access_token and updated.access_token == previous_access_token:
            return None
        return updated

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
        client = self._http_client
        own_client = client is None
        if client is None:
            client = make_httpx_client(timeout=20.0)
        try:
            resp = client.post(
                self.oauth_url,
                json=body,
                headers=headers,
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
            err_code = _extract_oauth_error_code(resp)
            if resp.status_code in (400, 401, 403) and err_code in TERMINAL_OAUTH_ERROR_CODES:
                raise AuthError(
                    f"OAuth token refresh rejected ({err_code}; HTTP {resp.status_code}). "
                    "Run `codex login` for this profile.",
                    code="reauth_required",
                )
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
                code="reauth_required" if resp.status_code in (400, 401, 403) else "auth_error",
            )
        try:
            token_data = resp.json()
        except ValueError as exc:
            raise BackendError("OAuth token refresh returned non-JSON payload.", status_code=502) from exc

        new_access = token_data.get("access_token")
        if not isinstance(new_access, str) or not new_access.strip():
            raise BackendError("OAuth token refresh response did not contain access_token.", status_code=502)

        auth_path = self.codex_home / "auth.json"
        raw = json.loads(auth_path.read_text(encoding="utf-8-sig"))
        target_dict = raw.get("tokens") if isinstance(raw.get("tokens"), dict) else raw
        target_dict["access_token"] = new_access.strip()
        # Preserve existing refresh_token if the OAuth response omits a rotated one.
        if isinstance(token_data.get("refresh_token"), str) and token_data["refresh_token"].strip():
            target_dict["refresh_token"] = token_data["refresh_token"].strip()
        if isinstance(token_data.get("id_token"), str) and token_data["id_token"].strip():
            target_dict["id_token"] = token_data["id_token"].strip()
        raw["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        _atomic_write_json(auth_path, raw)
        return load_auth_file(self.codex_home)
