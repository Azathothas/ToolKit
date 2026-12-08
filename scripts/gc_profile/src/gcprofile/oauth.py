"""Google sign-in for one profile, with the official Colab CLI's OAuth client.

Three ways in, all ending in the same stored credential:

* loopback  - a browser on this machine redirects to http://localhost:PORT and
              the code is caught automatically (best on a desktop);
* paste     - Google's landing page shows a code you paste back (works over SSH);
* two-step  - `login --print-url` then `login --code CODE`, for agents and
              scripts that cannot hold a prompt open. The PKCE verifier waits,
              sealed, in the profile's secrets between the two calls.

The stored token is exactly `google.oauth2.credentials.Credentials.to_json()`,
the format the official CLI keeps in its keyring, so `gc_profile colab ...`
passthrough uses the same grant without a second sign-in.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import secrets as pysecrets
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable

from .config import Profile, ensure_profile_layout, profile_dir
from .errors import AuthRequired, GcError
from .fsutil import iso, read_json, write_json
from .secrets import SecretStore

TOKEN_SECRET = "token"
PENDING_SECRET = "pending-login"
PENDING_TTL = 15 * 60
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
HTTP_TIMEOUT = (10, 30)

# The same scopes the official CLI requests, so its passthrough commands
# (Drive mount, public API) work with a grant made here. compat falls back to
# known values if upstream ever moves them.
from .compat import REMOTE_REDIRECT_URI, SCOPES, oauth_client_config, using_own_client  # noqa: E402

REQUIRED_SCOPES = frozenset({
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/userinfo.email",
})


def client_config() -> dict:
    try:
        return oauth_client_config()
    except (OSError, ValueError) as error:
        raise GcError("oauth_client_unreadable", f"The OAuth client config cannot be read: {error}",
                      hint="Check GC_PROFILE_OAUTH_CLIENT, or unset it to use the official CLI's client.",
                      exit_code=2) from None


def _flow(redirect_uri: str, *, code_verifier: str | None = None, state: str | None = None):
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_config(
        client_config(), SCOPES, state=state,
        code_verifier=code_verifier, autogenerate_code_verifier=code_verifier is None,
    )
    flow.redirect_uri = redirect_uri
    return flow


def _auth_url(flow, *, email: str | None, remote: bool) -> tuple[str, str]:
    # No include_granted_scopes: the client is shared with gcloud, and merging
    # earlier grants would widen what this profile's token can do.
    extra = {"prompt": "consent", "access_type": "offline"}
    if remote:
        extra["token_usage"] = "remote"
    if email:
        extra["login_hint"] = email
    return flow.authorization_url(**extra)


def _exchange(flow, code: str):
    # Partial consent: clear the requested scopes so oauthlib does not raise on
    # a narrower grant, then keep exactly what Google granted.
    flow.oauth2session.scope = None
    try:
        token = flow.fetch_token(code=code.strip())
    except Exception as error:  # oauthlib raises many shapes; all mean "no grant"
        if _client_blocked(error):
            raise _blocked_error(error) from None
        raise GcError("oauth_exchange_failed", f"Google refused the authorization code: {error}",
                      hint="Codes are single-use and expire within minutes; start the sign-in again.") from None
    flow.oauth2session.scope = token.get("scope")
    return flow.credentials


# ---- identity -------------------------------------------------------------------------------

@dataclass
class Identity:
    email: str
    sub: str
    verified: bool
    name: str | None = None


def userinfo(credentials) -> Identity:
    from google.auth.transport.requests import AuthorizedSession

    import requests

    try:
        with AuthorizedSession(credentials) as session:
            response = session.get(USERINFO_URL, timeout=HTTP_TIMEOUT)
    except (requests.RequestException, OSError) as error:
        raise GcError("network", f"Could not reach Google userinfo: {error}") from None
    if response.status_code != 200:
        raise GcError("identity_unavailable", f"Google userinfo returned HTTP {response.status_code}.")
    try:
        body = response.json()
    except ValueError:
        raise GcError("identity_unavailable", "Google userinfo answered with non-JSON.") from None
    if not body.get("email") or not body.get("sub"):
        raise GcError("identity_unavailable", "Google userinfo returned no email for this grant.",
                      hint="Grant the email scope when signing in.")
    return Identity(email=body["email"], sub=body["sub"], verified=body.get("email_verified") is True,
                    name=body.get("name"))


# ---- storage --------------------------------------------------------------------------------

def _store(profile: Profile) -> SecretStore:
    return SecretStore(ensure_profile_layout(profile.name))


def account_path(profile: Profile):
    return profile_dir(profile.name) / "account.json"


def save_credentials(profile: Profile, credentials, identity: Identity) -> dict:
    granted = set(credentials.granted_scopes or credentials.scopes or [])
    missing = sorted(REQUIRED_SCOPES - granted) if granted else []
    if missing:
        raise GcError("scope_missing", "The grant lacks scopes Colab needs: " + ", ".join(missing),
                      hint="Sign in again and leave the Colab and email boxes ticked.")
    if not credentials.refresh_token:
        raise GcError("no_refresh_token", "Google returned no refresh token.",
                      hint="Sign in again; gc_profile always asks for offline access with consent.")
    _store(profile).put(TOKEN_SECRET, credentials.to_json().encode("utf-8"))
    account = {
        "email": identity.email,
        "sub": identity.sub,
        "emailVerified": identity.verified,
        "name": identity.name,
        "scopes": sorted(granted) if granted else None,
        "signedInAt": iso(),
    }
    write_json(account_path(profile), account, private=True)
    return account


def load_account(profile: Profile) -> dict | None:
    value = read_json(account_path(profile), default=None)
    return value if isinstance(value, dict) else None


def load_credentials(profile: Profile, *, refresh: bool = True):
    """Return valid Credentials for the profile, refreshing and re-saving as needed."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    store = _store(profile)
    raw = store.get(TOKEN_SECRET)
    if raw is None:
        raise AuthRequired(profile.name)
    account = load_account(profile) or {}
    if profile.email and account.get("email") and account["email"].casefold() != profile.email.casefold():
        # The profile's email changed (or the name was reused) after sign-in:
        # never act as the old account under the new label.
        raise AuthRequired(profile.name, f"'{profile.name}' expects {profile.email} but its grant is for "
                           f"{account['email']}.", reason="account_mismatch")
    try:
        info = json.loads(raw)
        credentials = Credentials.from_authorized_user_info(info)
    except (ValueError, KeyError) as error:
        raise AuthRequired(profile.name, f"The stored token for '{profile.name}' is unreadable ({error}).",
                           reason="token_corrupt") from None
    if refresh and (not credentials.valid or _expires_within(credentials, 300)):
        try:
            credentials.refresh(Request())
        except RefreshError as error:
            if _client_blocked(error):
                raise _blocked_error(error) from None
            if getattr(error, "retryable", False):
                # google-auth marks a 5xx or 429 from the token endpoint retryable: Google could not answer
                # now, which says nothing about the grant. Transient, never "sign in again".
                raise GcError("auth_unavailable", f"Google's token endpoint could not refresh '{profile.name}' "
                              f"right now: {error}",
                              hint="Retry in a minute; the grant itself is intact (no new sign-in needed).") from None
            raise AuthRequired(profile.name, f"Google refused to refresh '{profile.name}': {error}",
                               reason="token_revoked") from None
        except Exception as error:  # network: keep the token, report the cause
            raise GcError("network", f"Could not reach Google to refresh the token: {error}") from None
        store.put(TOKEN_SECRET, credentials.to_json().encode("utf-8"))
    return credentials


def _client_blocked(error: Exception) -> bool:
    text = str(error).lower()
    return "invalid_client" in text or "unauthorized_client" in text or "deleted_client" in text


def _blocked_error(error: Exception) -> GcError:
    # Distinct from a revoked grant: signing in again with the same client
    # would fail the same way, in a loop.
    return GcError("oauth_client_blocked", f"Google rejected the OAuth client itself: {error}",
                   hint="Point GC_PROFILE_OAUTH_CLIENT at a Desktop OAuth client JSON you own (publishing status "
                        "'In production'), then sign in again with the loopback flow.")


def _expires_within(credentials, seconds: int) -> bool:
    from datetime import datetime, timezone

    if credentials.expiry is None:
        return False
    expiry = credentials.expiry
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return (expiry - datetime.now(timezone.utc)).total_seconds() < seconds


def logout(profile: Profile, *, revoke: bool) -> dict:
    store = _store(profile)
    raw = store.get(TOKEN_SECRET)
    revoked = None
    if raw is not None and revoke:
        import requests

        token = json.loads(raw).get("refresh_token")
        if token:
            try:
                response = requests.post(REVOKE_URL, data={"token": token}, timeout=HTTP_TIMEOUT)
                revoked = response.status_code == 200
            except requests.RequestException:
                revoked = False
    removed = store.delete(TOKEN_SECRET)
    store.delete(PENDING_SECRET)
    with contextlib.suppress(FileNotFoundError):
        account_path(profile).unlink()
    return {"removed": removed, "revoked": revoked}


# ---- verification shared by every flow -----------------------------------------------------

def finish(profile: Profile, credentials, *, allow_other_email: bool = False,
           before_save: Callable[[str], None] | None = None) -> tuple[dict, Identity]:
    """Verify who signed in, run the caller's last check, then (and only then) save."""
    identity = userinfo(credentials)
    if profile.email and identity.email.casefold() != profile.email.casefold() and not allow_other_email:
        raise GcError("account_mismatch",
                      f"Signed in as {identity.email}, but profile '{profile.name}' is {profile.email}. Nothing was saved.",
                      hint="Sign in with the right Google account, or pass --adopt-email to rebind the profile.")
    if before_save is not None:
        before_save(identity.email)
    return save_credentials(profile, credentials, identity), identity


# ---- paste and two-step flows --------------------------------------------------------------

def _remote_supported() -> None:
    if using_own_client():
        raise GcError("remote_flow_unsupported",
                      "The paste/two-step sign-in uses a landing page registered only to the official CLI's client.",
                      hint="With your own OAuth client, sign in with the loopback flow: gc_profile login", exit_code=2)


def begin_remote(profile: Profile) -> str:
    _remote_supported()
    flow = _flow(REMOTE_REDIRECT_URI)
    url, state = _auth_url(flow, email=profile.email, remote=True)
    pending = {"verifier": flow.code_verifier, "state": state, "created": time.time(), "redirect": REMOTE_REDIRECT_URI}
    _store(profile).put(PENDING_SECRET, json.dumps(pending).encode("utf-8"))
    return url


def complete_remote(profile: Profile, code: str):
    store = _store(profile)
    raw = store.get(PENDING_SECRET)
    if raw is None:
        raise GcError("no_pending_login", f"No sign-in is waiting for a code on '{profile.name}'.",
                      hint=f"Start one with: gc_profile -p {profile.name} login --print-url")
    pending = json.loads(raw)
    if time.time() - pending.get("created", 0) > PENDING_TTL:
        store.delete(PENDING_SECRET)
        raise GcError("pending_login_expired", "The waiting sign-in is older than 15 minutes.",
                      hint=f"Start again with: gc_profile -p {profile.name} login --print-url")
    code = _extract_code(code)
    flow = _flow(pending["redirect"], code_verifier=pending["verifier"], state=pending["state"])
    credentials = _exchange(flow, code)
    store.delete(PENDING_SECRET)
    return credentials


def _extract_code(text: str) -> str:
    """Accept a bare code or the whole landing/redirect URL someone pasted."""
    text = text.strip()
    if "code=" in text:
        query = urllib.parse.urlsplit(text).query or text.split("?", 1)[-1]
        values = urllib.parse.parse_qs(query).get("code")
        if values:
            return values[0]
    return text


# ---- loopback flow --------------------------------------------------------------------------

class _CodeCatcher(http.server.BaseHTTPRequestHandler):
    """Answers the browser's redirect. Hits without the right `state` are
    answered and ignored, so a stray local page cannot end a sign-in."""

    result: dict = {}
    expected_state = ""
    timeout = 10  # per connection: a silent client cannot stall the loop

    def do_GET(self):  # noqa: N802 (stdlib name)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        state_ok = pysecrets.compare_digest(query.get("state", [""])[0], self.expected_state)
        if not state_ok or ("code" not in query and "error" not in query):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if "code" in query:
            type(self).result = {"code": query["code"][0]}
            body = b"<h2>gc_profile: signed in.</h2><p>You can close this tab and return to the terminal.</p>"
        else:
            type(self).result = {"error": query["error"][0]}
            body = b"<h2>gc_profile: sign-in failed.</h2><p>Return to the terminal for details.</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):  # keep the terminal (and JSON stdout) clean
        return


def login_loopback(profile: Profile, *, announce: Callable[[str], None], open_browser: bool,
                   timeout: float = 600, port: int = 0):
    try:
        server = http.server.HTTPServer(("127.0.0.1", port), _CodeCatcher)
    except OSError as error:
        raise GcError("port_unavailable", f"Cannot listen on 127.0.0.1:{port}: {error}",
                      hint="Pick another --port, or omit it for any free port.", exit_code=2) from None
    server.timeout = 0.5
    # 127.0.0.1, not "localhost": the browser must reach exactly the socket
    # bound here, never an IPv6 ::1 that nothing listens on.
    flow = _flow(f"http://127.0.0.1:{server.server_address[1]}/")
    url, state = _auth_url(flow, email=profile.email, remote=False)
    _CodeCatcher.expected_state = state
    _CodeCatcher.result = {}
    try:
        announce(url)
        if open_browser:
            with contextlib.suppress(Exception):
                import webbrowser

                webbrowser.open(url, new=1, autoraise=True)
        # Served on the main thread with a short poll, so Ctrl+C works at once.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not _CodeCatcher.result:
            server.handle_request()
    finally:
        server.server_close()
    result = _CodeCatcher.result
    if "code" not in result:
        if "error" in result:
            raise GcError("oauth_denied", f"Google returned '{result['error']}' instead of a code.")
        raise GcError("oauth_timeout", f"No sign-in arrived within {timeout:.0f}s.",
                      hint="Run login again, or use --paste on a machine without a local browser.")
    return _exchange(flow, result["code"])
