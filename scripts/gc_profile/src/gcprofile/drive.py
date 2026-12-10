"""Google Drive for runtimes, and narrow access tokens from a profile's grant.

Two ways a runtime reaches the account's Drive:

- `drive mount NAME`: Colab's own DriveFS mount (`google.colab.drive.mount`). Colab asks for a consent
  click per runtime (measured: a fresh runtime asks again, whatever the account approved before). The
  consent is checked first, without touching the kernel, and a missing one is the structured error
  `drive_consent_required` with the URL; `--wait` polls until it is given, and only `--open` opens a browser.
- `drive token NAME`: a short-lived access token for `drive.file` alone, minted on this machine from the
  profile's existing sign-in (no OAuth client of its own, no click) and written into the runtime's
  /dev/shm. It sees only the files this client created. Drive's API counts such a request against a
  quota project the account owns (the sign-in's own client has none for Drive): `drive setup` makes or
  picks one, enables Drive's API there, and records it as the profile's `driveProject`.

`token` mints the same token for this machine (a file, or the bare token on stdout for a pipe).
"""

from __future__ import annotations

import json
import os
import secrets
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath

from .config import Config, Profile
from .errors import EXIT_CANNOT_RUN, GcError, UsageError
from .output import Output, kv

DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
CLOUD_PLATFORM = "https://www.googleapis.com/auth/cloud-platform"
# The scopes `token` mints. Only narrow ones: a token is handed to a runtime or another machine, and
# cloud-platform (which the grant also holds) would be the whole Google Cloud account.
TOKEN_SCOPES = {"drive.file": DRIVE_FILE}
DEFAULT_MOUNT = "/content/drive"
# Where `drive token` puts the token on a runtime: tmpfs, root only, never the disk Colab snapshots.
RUNTIME_TOKEN = "/dev/shm/gc_profile/drive-token.json"
PROPAGATION = "/tun/m/credentials-propagation/"
CONSENT_POLL_SECONDS = 5.0
MOUNT_IDLE_TIMEOUT = 300.0
DRIVE_API = "https://www.googleapis.com/drive/v3"
CRM = "https://cloudresourcemanager.googleapis.com/v1"
SERVICE_USAGE = "https://serviceusage.googleapis.com/v1"
DRIVE_SERVICE = "drive.googleapis.com"
# A freshly enabled API takes a little while to answer: how long `drive setup` checks before it gives up.
ENABLE_SETTLE_SECONDS = 120.0


def add_commands(add) -> None:
    p = add("token", "mint a short-lived access token with one narrow scope from the profile's sign-in")
    p.add_argument("--scope", default="drive.file", choices=sorted(TOKEN_SCOPES),
                   help="the one scope the token carries (default drive.file)")
    where = p.add_mutually_exclusive_group()
    where.add_argument("--out", metavar="FILE",
                       help="write {access_token, expires_at, scope, quota_project} there (mode 0600)")
    where.add_argument("--raw", action="store_true",
                       help="print the bare token on stdout and nothing else (for a pipe; no JSON)")

    p = add("drive", "Google Drive on a runtime: Colab's mount (a consent click per runtime) or a drive.file token")
    p.add_argument("action", choices=("setup", "status", "mount", "unmount", "token"),
                   help="setup: a quota project for drive.file tokens; status/mount/unmount: Colab's DriveFS mount; "
                        "token: write a fresh drive.file token into the runtime's /dev/shm")
    p.add_argument("target", nargs="?", help="session name (status, mount, unmount, token)")
    p.add_argument("--path", default=None, help=f"mount point (default {DEFAULT_MOUNT}); for token: where the "
                                                f"token file goes (default {RUNTIME_TOKEN})")
    p.add_argument("--wait", type=float, default=0, metavar="SECONDS",
                   help="mount: when Colab asks for consent, print the URL and wait this long for it, counted from "
                        "when the URL is printed (the consent check before it takes a few seconds; default 0: fail at "
                        "once with drive_consent_required)")
    p.add_argument("--open", action="store_true", help="mount: also open the consent URL in a browser here")
    p.add_argument("--project", help="setup: the GCP project to use (default: the profile's driveProject, else "
                                     "its only project, else a new one with --create)")
    p.add_argument("--create", action="store_true", help="setup: create a new project for Drive tokens")


# ---- tokens ----------------------------------------------------------------------------------------------

def _granted(credentials) -> set[str]:
    return set(getattr(credentials, "granted_scopes", None) or getattr(credentials, "scopes", None) or [])


def mint(profile: Profile, scope: str = DRIVE_FILE) -> dict:
    """An access token for `scope` alone, from the profile's refresh token. Never logged, never printed here.

    Google's token endpoint narrows a refresh to any subset of the granted scopes (measured 2026-12-10: the
    answer and tokeninfo both carry drive.file alone, 3599 s). Returns {access_token, expires_in, expires_at,
    scope}.
    """
    import requests

    from .oauth import load_credentials

    credentials = load_credentials(profile, refresh=False)
    granted = _granted(credentials)
    if granted and scope not in granted:
        raise GcError("scope_missing", f"'{profile.name}''s grant does not include {scope}.",
                      hint=f"Sign in again: gc_profile -p {profile.name} login")
    if not credentials.refresh_token:
        raise GcError("no_refresh_token", f"'{profile.name}' has no refresh token to mint from.",
                      hint=f"Sign in again: gc_profile -p {profile.name} login")
    try:
        response = requests.post(credentials.token_uri, timeout=30, data={
            "grant_type": "refresh_token", "refresh_token": credentials.refresh_token,
            "client_id": credentials.client_id, "client_secret": credentials.client_secret, "scope": scope})
    except requests.RequestException as error:
        raise GcError("network", f"Could not reach Google's token endpoint: {error}") from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 500 or response.status_code == 429:
        raise GcError("auth_unavailable", f"Google's token endpoint answered HTTP {response.status_code}.",
                      hint="Retry in a minute; the grant itself is intact.")
    if response.status_code != 200 or not body.get("access_token"):
        code = body.get("error") or f"HTTP {response.status_code}"
        if code == "invalid_grant":
            raise GcError("token_revoked", f"Google refused '{profile.name}''s grant ({body.get('error_description')}).",
                          hint=f"Sign in again: gc_profile -p {profile.name} login")
        raise GcError("token_mint_failed", f"Google did not mint a {scope} token: {code}"
                      + (f" ({body.get('error_description')})" if body.get("error_description") else ""))
    expires_in = int(body.get("expires_in") or 3600)
    narrowed = set((body.get("scope") or scope).split())
    if narrowed - {scope}:
        # Never hand out more than was asked for, whatever the endpoint decided.
        raise GcError("token_mint_failed", f"Google answered with more than {scope}: {' '.join(sorted(narrowed))}.")
    return {"access_token": body["access_token"], "expires_in": expires_in, "scope": scope,
            "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).strftime("%Y-%m-%dT%H:%M:%SZ")}


def drive_project(profile: Profile) -> str | None:
    value = profile.raw.get("driveProject")
    return value if isinstance(value, str) and value else None


def token_file_body(minted: dict, project: str | None) -> bytes:
    return (json.dumps({"access_token": minted["access_token"], "token_type": "Bearer",
                        "expires_at": minted["expires_at"], "scope": minted["scope"],
                        "quota_project": project}) + "\n").encode("utf-8")


def _write_private(path: str, data: bytes) -> None:
    """Write a file only its owner can read (mode 0600 off Windows), replacing it atomically."""
    from pathlib import Path

    from .fsutil import atomic_write

    atomic_write(Path(path), data, private=True)


def cmd_token(args, out: Output):
    profile = Config.load().resolve(getattr(args, "profile", None))
    scope = TOKEN_SCOPES[args.scope]
    minted = mint(profile, scope)
    project = drive_project(profile)
    if args.raw:
        # The one output that carries a credential, on purpose and alone: a pipe into another machine.
        import sys

        sys.stdout.write(minted["access_token"] + "\n")
        sys.stdout.flush()
        out.discard()
        return 0
    if args.out:
        _write_private(args.out, token_file_body(minted, project))
    if project is None and scope == DRIVE_FILE:
        out.warn(f"'{profile.name}' has no driveProject: Drive's API refuses this token without a quota project "
                 f"(SERVICE_DISABLED). Run: gc_profile -p {profile.name} drive setup")
    data = {"profile": profile.name, "scope": scope, "expiresAt": minted["expires_at"],
            "expiresIn": minted["expires_in"], "quotaProject": project, "out": args.out,
            "header": {"X-Goog-User-Project": project} if project else None}
    out.result(data, lambda d: print(kv([(k, v) for k, v in d.items() if k != "header"])
                                      + ("" if d["out"] else "\n(the token itself: --out FILE or --raw)")))


# ---- drive setup: a quota project ------------------------------------------------------------------------

def _google(session, method: str, url: str, *, what: str, ok=(200,), **kwargs):
    import requests

    try:
        response = session.request(method, url, timeout=60, **kwargs)
    except requests.RequestException as error:
        raise GcError("network", f"{what}: {error}") from None
    if response.status_code not in ok:
        try:
            detail = (response.json().get("error") or {}).get("message") or response.text[:300]
        except ValueError:
            detail = response.text[:300]
        raise GcError("setup_failed", f"{what}: HTTP {response.status_code}: {detail}",
                      details={"status": response.status_code, "step": what})
    return response.json() if response.content else {}


def _wait_operation(session, url: str, what: str, timeout: float = 180.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        op = _google(session, "GET", url, what=what)
        if op.get("done"):
            if op.get("error"):
                raise GcError("setup_failed", f"{what}: {op['error'].get('message')}", details={"step": what})
            return op
        if time.monotonic() > deadline:
            raise GcError("setup_failed", f"{what}: not done after {timeout:.0f} s.", details={"step": what})
        time.sleep(3)


def _drive_answers(project: str, token: str) -> tuple[int, str | None]:
    import requests

    try:
        response = requests.get(f"{DRIVE_API}/about", params={"fields": "user/emailAddress"}, timeout=30,
                                headers={"Authorization": "Bearer " + token, "X-Goog-User-Project": project})
    except requests.RequestException as error:
        return 0, str(error)
    if response.status_code == 200:
        return 200, None
    try:
        return response.status_code, (response.json().get("error") or {}).get("message")
    except ValueError:
        return response.status_code, response.text[:200]


def setup(profile: Profile, *, project: str | None, create: bool, out: Output) -> dict:
    from google.auth.transport.requests import AuthorizedSession

    from .oauth import load_credentials

    credentials = load_credentials(profile)
    if CLOUD_PLATFORM not in _granted(credentials):
        raise GcError("scope_missing", f"'{profile.name}''s grant lacks cloud-platform, which setup needs.",
                      hint=f"Sign in again: gc_profile -p {profile.name} login")
    session = AuthorizedSession(credentials)
    created = False
    chosen = project or (None if create else drive_project(profile))
    if chosen is None and not create:
        listed = _google(session, "GET", f"{CRM}/projects", what="list projects",
                         params={"filter": "lifecycleState:ACTIVE", "pageSize": 50}).get("projects") or []
        if len(listed) == 1:
            chosen = listed[0]["projectId"]
        elif listed:
            raise UsageError(f"'{profile.name}' has {len(listed)} projects: name one with --project, or --create a "
                             "new one.", hint="gc_profile -p NAME drive setup --project ID")
        else:
            create = True
    if create:
        chosen = "gc-profile-drive-" + secrets.token_hex(3)
        out.info(f"Creating project {chosen} for '{profile.name}'...")
        try:
            # A display name takes letters, digits, spaces and hyphens only.
            op = _google(session, "POST", f"{CRM}/projects", what="create project",
                         json={"projectId": chosen, "name": "gc-profile drive"})
        except GcError as error:
            if "terms of service" in error.message.lower():
                error.hint = ("This account has never opened Google Cloud: sign in to https://console.cloud.google.com "
                              "as it once and finish the first-run prompt, then run drive setup again.")
            raise
        if op.get("name"):
            _wait_operation(session, f"{CRM}/{op['name']}", "create project")
        created = True
    state = _google(session, "GET", f"{SERVICE_USAGE}/projects/{chosen}/services/{DRIVE_SERVICE}",
                    what="read Drive's API state").get("state")
    enabled_now = False
    if state != "ENABLED":
        out.info(f"Enabling Drive's API in {chosen}...")
        op = _google(session, "POST", f"{SERVICE_USAGE}/projects/{chosen}/services/{DRIVE_SERVICE}:enable",
                     what="enable Drive's API", json={})
        if op.get("name") and not op.get("done"):
            _wait_operation(session, f"{SERVICE_USAGE}/{op['name']}", "enable Drive's API")
        enabled_now = True
    config = Config.load()
    entry = config.profiles[profile.name]
    changed = entry.get("driveProject") != chosen
    entry["driveProject"] = chosen
    config.save(f"drive-setup-{profile.name}")
    # Proof, with the token a runtime will get: drive.file alone, this project named.
    minted = mint(profile)
    deadline = time.monotonic() + ENABLE_SETTLE_SECONDS
    while True:
        status, message = _drive_answers(chosen, minted["access_token"])
        if status == 200 or time.monotonic() > deadline:
            break
        time.sleep(5)
    del minted
    if status != 200:
        raise GcError("drive_unverified", f"Drive's API did not accept a drive.file token through {chosen} "
                      f"(HTTP {status}: {message}).", hint="A newly enabled API can take a few minutes; run "
                      f"gc_profile -p {profile.name} drive setup again.",
                      details={"project": chosen, "created": created, "enabled": True})
    return {"profile": profile.name, "project": chosen, "created": created, "enabledNow": enabled_now,
            "changed": changed or created or enabled_now, "verified": True}


# ---- Colab's own mount: consent per runtime ----------------------------------------------------------------

def _parse(response) -> dict:
    text = getattr(response, "text", "") or ""
    for candidate in (text, text.split("\n", 1)[-1], text.rsplit("\n", 1)[-1]):
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def _post(api, url: str, params: dict, token: str, *, dryrun: bool):
    return api.session.request("POST", url, params={**params, "dryrun": "true" if dryrun else "false"},
                               headers={"x-goog-colab-token": token}, timeout=60,
                               files={"file_id": (None, "empty.ipynb")})


def _propagate(api, endpoint: str, *, dryrun: bool, token: str | None = None) -> dict:
    """One credentials-propagation round for Drive, as Colab's front end makes it.

    {"granted": True, "token": T} once the account has approved Drive for this runtime (and, with dryrun False,
    the runtime's metadata server now serves the user's credentials), {"granted": False, "url": ..., "token": T}
    when a consent click is needed, else a GcError. `token` continues the authorization a consent URL was made
    for: the URL's state carries it, so the approval belongs to that round, and a fresh round would ask again
    (measured 2026-12-10: an approval of one round's URL left a new round's dry run unapproved).
    """
    import requests

    from .colab import COLAB

    url = COLAB + PROPAGATION + endpoint
    params = {"authuser": "0", "authtype": "dfs_ephemeral", "version": "2", "propagate": "true", "record": "false"}
    try:
        if token is None:
            first = api.session.request("GET", url, params={**params, "dryrun": "true"}, timeout=60)
            token = _parse(first).get("token") if first.status_code == 200 else None
            if not token:
                raise GcError("drive_propagation_failed", f"Colab did not start a Drive authorization for {endpoint} "
                              f"(HTTP {first.status_code}).", details={"status": first.status_code})
        answer = _post(api, url, params, token, dryrun=True)
        data = _parse(answer)
        if not data.get("success"):
            consent = data.get("unauthorized_redirect_uri")
            if consent:
                return {"granted": False, "url": consent, "token": token}
            raise GcError("drive_propagation_failed", f"Colab refused Drive for {endpoint} (HTTP "
                          f"{answer.status_code}): {data.get('error') or data.get('message') or 'no reason given'}.",
                          hint="If the browser showed an account chooser, the consent must come from the profile's "
                               "own account.", details={"status": answer.status_code})
        if not dryrun:
            final = _post(api, url, params, token, dryrun=False)
            if final.status_code != 200:
                raise GcError("drive_propagation_failed", f"Colab did not hand Drive credentials to {endpoint} "
                              f"(HTTP {final.status_code}).", details={"status": final.status_code})
        return {"granted": True, "token": token}
    except requests.RequestException as error:
        raise GcError("network", f"Drive authorization for {endpoint}: {error}") from None


def _settle(api, endpoint: str, token: str) -> bool:
    """After a consent click: propagate in the round the URL belongs to. True once Colab takes it."""
    import requests

    from .colab import COLAB

    url = COLAB + PROPAGATION + endpoint
    params = {"authuser": "0", "authtype": "dfs_ephemeral", "version": "2", "propagate": "true", "record": "false"}
    try:
        if _parse(_post(api, url, params, token, dryrun=True)).get("success"):
            return _post(api, url, params, token, dryrun=False).status_code == 200
        final = _post(api, url, params, token, dryrun=False)
        return final.status_code == 200 and bool(_parse(final).get("success", True))
    except requests.RequestException:
        return False


def _consent_error(profile: Profile, name: str, endpoint: str, url: str, *, waited: float = 0) -> GcError:
    return GcError("drive_consent_timeout" if waited else "drive_consent_required",
                   (f"Nobody approved Drive for runtime '{name}' within {waited:g} s." if waited else
                    f"Colab needs a consent click before it mounts Drive on runtime '{name}'."),
                   hint=f"Open the URL as the profile's own account and approve, then run gc_profile -p "
                        f"{profile.name} drive mount {name} again (or with --wait 600 to poll). The consent is per "
                        "runtime: a new runtime asks again.",
                   details={"url": url, "profile": profile.name, "name": name, "endpoint": endpoint,
                            "perRuntime": True})


def _wait_consent(api, profile: Profile, name: str, endpoint: str, url: str, wait: float, open_browser: bool,
                  out: Output, token: str | None = None) -> None:
    out.event("drive_consent_required", url=url, profile=profile.name, name=name, endpoint=endpoint,
              waitSeconds=wait)
    out.info(f"Approve Drive for '{name}' as {profile.email or profile.name}:\n\n{url}\n\nWaiting up to {wait:g} s...")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001 (a missing browser is not a failure; the URL was printed)
            pass
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        # Never past the deadline: a poll is itself a round trip or two to Colab.
        time.sleep(max(0.0, min(CONSENT_POLL_SECONDS, deadline - time.monotonic() - 2)))
        if token is not None and _settle(api, endpoint, token):
            return
        if token is None and _propagate(api, endpoint, dryrun=True).get("granted"):
            return
    raise _consent_error(profile, name, endpoint, url, waited=wait)


def _reply_hook(api, endpoint: str, outcome: dict):
    """The kernel's `request_auth {authType: dfs_ephemeral}`: propagate, then answer so the cell goes on.

    Runs on the websocket's thread: it never raises (an exception there would leave the kernel waiting).
    """

    def hook(message, wsclient) -> bool:
        content = message.get("content") or {}
        if (content.get("request") or {}).get("authType") != "dfs_ephemeral":
            return False
        try:
            outcome.update(_propagate(api, endpoint, dryrun=False))
        except GcError as error:
            outcome["error"] = error
        except Exception as error:  # noqa: BLE001
            outcome["error"] = GcError("drive_propagation_failed", f"Drive authorization failed: {error}")
        try:
            reply = wsclient.session.msg("input_reply", {"value": {
                "type": "colab_reply", "colab_msg_id": (message.get("metadata") or {}).get("colab_msg_id")}})
            if "header" in message:
                reply["parent_header"] = message["header"]
            wsclient.stdin_channel.send(reply)
        except Exception as error:  # noqa: BLE001
            outcome.setdefault("error", GcError("drive_mount_failed", f"Could not answer the kernel: {error}"))
        return True

    return hook


def _mounted(profile: Profile, name: str, path: str) -> bool | None:
    from .runtimes import _exec_capture

    result = _exec_capture(profile, name, f"import os\nprint(os.path.ismount({path!r}))", 60)
    text = (result.stdout or "").strip().splitlines()
    return {"True": True, "False": False}.get(text[-1] if text else "")


def _runtime(profile: Profile, target: str | None):
    from .colab import configured_backend
    from .runtimes import _api, _named

    name, _state, endpoint = _named(profile, target)
    if configured_backend(profile) == "public":
        raise GcError("bad_backend", "Drive needs the tunnel backend (Colab's credentials propagation).",
                      exit_code=EXIT_CANNOT_RUN)
    return name, endpoint, _api(profile)


def status(profile: Profile, target: str | None, path: str) -> dict:
    name, endpoint, api = _runtime(profile, target)
    with api:
        consent = _propagate(api, endpoint, dryrun=True)
    data = {"profile": profile.name, "name": name, "endpoint": endpoint, "path": path,
            "consent": "granted" if consent["granted"] else "required", "consentUrl": consent.get("url"),
            "mounted": _mounted(profile, name, path)}
    data["tokenFile"] = _token_file_state(profile, name)
    return data


def mount(profile: Profile, target: str | None, path: str, *, wait: float, open_browser: bool, out: Output) -> dict:
    from .runtimes import _exec_capture

    started = time.monotonic()
    name, endpoint, api = _runtime(profile, target)
    with api:
        if _mounted(profile, name, path):
            return {"profile": profile.name, "name": name, "endpoint": endpoint, "path": path, "mounted": True,
                    "changed": False, "consent": "granted", "seconds": round(time.monotonic() - started, 1)}
        consent = _propagate(api, endpoint, dryrun=True)
        waited = False
        if not consent["granted"]:
            if wait <= 0:
                raise _consent_error(profile, name, endpoint, consent["url"])
            _wait_consent(api, profile, name, endpoint, consent["url"], wait, open_browser, out,
                          token=consent.get("token"))
            waited = True
        out.info(f"Mounting Drive at {path} on '{name}'...")
        outcome: dict = {}
        code = f"from google.colab import drive\ndrive.mount({path!r})"
        result = _exec_capture(profile, name, code, MOUNT_IDLE_TIMEOUT, colab_request_hook=_reply_hook(api, endpoint,
                                                                                                         outcome))
    if isinstance(outcome.get("error"), GcError):
        raise outcome["error"]
    if outcome.get("granted") is False:
        raise _consent_error(profile, name, endpoint, outcome["url"])
    if not _mounted(profile, name, path):
        raise GcError("drive_mount_failed", f"Drive is not mounted at {path} on '{name}'.",
                      details={"stdout": (result.stdout or "")[-600:], "stderr": (result.stderr or "")[-600:],
                               "remoteExitCode": result.exit_code})
    return {"profile": profile.name, "name": name, "endpoint": endpoint, "path": path, "mounted": True,
            "changed": True, "consent": "granted", "waitedForConsent": waited,
            "seconds": round(time.monotonic() - started, 1)}


def unmount(profile: Profile, target: str | None, path: str) -> dict:
    from .runtimes import _exec_capture, _named

    name, _state, endpoint = _named(profile, target)
    if not _mounted(profile, name, path):
        return {"profile": profile.name, "name": name, "endpoint": endpoint, "path": path, "mounted": False,
                "changed": False}
    result = _exec_capture(profile, name, "from google.colab import drive\ndrive.flush_and_unmount()",
                           MOUNT_IDLE_TIMEOUT)
    still = _mounted(profile, name, path)
    if still:
        raise GcError("drive_unmount_failed", f"Drive is still mounted at {path} on '{name}'.",
                      details={"stdout": (result.stdout or "")[-600:], "stderr": (result.stderr or "")[-600:]})
    return {"profile": profile.name, "name": name, "endpoint": endpoint, "path": path, "mounted": False,
            "changed": True, "flushed": True}


# ---- drive token: a drive.file token on the runtime ----------------------------------------------------------

def push_code(body: bytes, path: str) -> str:
    """A cell that writes the token file root-only on tmpfs (atomically), and prints only its expiry."""
    return (
        "import json, os\n"
        f"p = {path!r}\n"
        "d = os.path.dirname(p)\n"
        "os.makedirs(d, mode=0o700, exist_ok=True)\n"
        "os.chmod(d, 0o700)\n"
        "t = p + '.tmp'\n"
        "fd = os.open(t, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
        f"os.write(fd, {body!r})\n"
        "os.close(fd)\n"
        "os.replace(t, p)\n"
        "print('GCP_RESULT ' + json.dumps({'ok': True, 'path': p, 'expiresAt': json.loads(open(p).read())['expires_at']}))\n")


def push_token(profile: Profile, name: str, path: str = RUNTIME_TOKEN) -> dict:
    """Mint a drive.file token here and write it into the runtime; the token never touches this disk."""
    from .measure import parse_result
    from .runtimes import _exec_capture

    if not PurePosixPath(path).is_absolute():
        raise UsageError("--path for drive token must be absolute.")
    minted = mint(profile)
    project = drive_project(profile)
    body = token_file_body(minted, project)
    del minted
    try:
        result = _exec_capture(profile, name, push_code(body, path), 120, history=False)
    finally:
        del body
    data = parse_result(result.stdout or "") or {}
    if not data.get("ok"):
        raise GcError("drive_token_failed", f"Could not write the token into '{name}'.",
                      details={"stderr": (result.stderr or "")[-400:]})
    return {"path": path, "expiresAt": data.get("expiresAt"), "quotaProject": project}


def _token_file_state(profile: Profile, name: str, path: str = RUNTIME_TOKEN) -> dict | None:
    from .measure import parse_result
    from .runtimes import _exec_capture

    code = ("import json, os\n"
            f"p = {path!r}\n"
            "r = {'ok': True, 'path': p, 'exists': os.path.exists(p)}\n"
            "if r['exists']:\n"
            "    try: r['expiresAt'] = json.load(open(p)).get('expires_at')\n"
            "    except Exception as e: r['error'] = type(e).__name__\n"
            "print('GCP_RESULT ' + json.dumps(r))\n")
    data = parse_result(_exec_capture(profile, name, code, 60).stdout or "") or {}
    data.pop("ok", None)
    return data or None


def cmd_drive(args, out: Output):
    profile = Config.load().resolve(getattr(args, "profile", None))
    if args.action != "setup" and (args.project or args.create):
        raise UsageError("--project and --create go with drive setup.")
    if args.action not in ("mount",) and (args.wait or args.open):
        raise UsageError("--wait and --open go with drive mount.")
    if args.action == "setup":
        if args.target:
            raise UsageError("drive setup takes no runtime NAME (it is per profile).")
        data = setup(profile, project=args.project, create=args.create, out=out)
        return out.result(data, lambda d: print(f"{d['profile']}: Drive tokens use project {d['project']}"
                                                f"{' (created)' if d['created'] else ''}; verified"))
    if args.action == "token":
        from .runtimes import _named

        name, _state, endpoint = _named(profile, args.target)
        if drive_project(profile) is None:
            out.warn(f"'{profile.name}' has no driveProject: Drive's API refuses the token without one. Run: "
                     f"gc_profile -p {profile.name} drive setup")
        pushed = push_token(profile, name, args.path or RUNTIME_TOKEN)
        return out.result({"profile": profile.name, "name": name, "endpoint": endpoint, **pushed},
                          lambda d: print(f"{d['name']}: drive.file token at {d['path']} until {d['expiresAt']}"))
    path = args.path or DEFAULT_MOUNT
    if not PurePosixPath(path).is_absolute():
        raise UsageError("--path must be an absolute path on the runtime.")
    if args.action == "status":
        data = status(profile, args.target, path)
    elif args.action == "mount":
        data = mount(profile, args.target, path, wait=args.wait, open_browser=args.open, out=out)
    else:
        data = unmount(profile, args.target, path)
    out.result(data, lambda d: print(kv([(k, json.dumps(v) if isinstance(v, (dict, list)) else v)
                                         for k, v in d.items()])))


def register():
    from .cli import HANDLERS

    HANDLERS.update({"token": cmd_token, "drive": cmd_drive})


register()
