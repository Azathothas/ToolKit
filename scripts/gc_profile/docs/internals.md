# Internals

How `gc_profile` talks to Colab, how profiles stay apart, and why it is built
this way. Statements marked **observed** were checked live by this repository's
own runs (see [measurements/](../measurements/README.md)). The rest is read from
the pinned official client, `google-colab-cli==0.8.1`.

---

## Layering

```
gc_profile (src/gcprofile)
 ├─ config.py      ~/.gc_profiles.json: validate whole file, lock, atomic write, rolling backups
 ├─ secrets.py     per-profile sealed files (DPAPI on Windows, 0600 elsewhere)
 ├─ oauth.py       sign-in flows -> Credentials.to_json() in the profile's `token` secret
 ├─ colab.py       tunnel API as raw JSON (ccu-info, assignments, assign, unassign, keep-alive)
 ├─ kernel.py      code on the kernel via colab_cli.runtime.ColabRuntime (no history log)
 ├─ runtimes.py    up/ps/down/exec/sh/ssh/ssh-config/put/get/keepalive commands
 ├─ keepalive.py   detached supervisor per runtime
 ├─ measure.py     measurement runs, lifetime and concurrency experiments
 ├─ tailscale.py   userspace tailscaled on a runtime (fallback transport)
 ├─ upstream.py    runs `python -m colab_cli.cli` with the profile's environment
 └─ guest/         stdlib-only scripts uploaded into runtimes
official colab CLI 0.8.1 (same venv): sessions.json format, kernel client, SSH bridge
```

## Isolation of the official CLI

The official CLI hard-codes `~/.config/colab-cli/{sessions,settings}.json`, its
history and log, and one keyring entry, `("google-colab-cli", "oauth_token")`.
For a profile, `upstream.profile_env()` sets:

| variable | value | effect |
| --- | --- | --- |
| `USERPROFILE`, `HOME`, `HOMEDRIVE`, `HOMEPATH` | profile home | every `~` the CLI resolves (on Windows `expanduser` reads `USERPROFILE`) |
| `PYTHON_KEYRING_BACKEND` | `gcprofile.keyring_backend.ProfileKeyring` | the keyring slot maps to the profile's sealed `token` secret |
| `GC_PROFILE_DIR` | profile directory | where that backend looks |
| `COLAB_CLI_PUBLIC_API` | `0` | the tunnel API (0.8.x default), see below |

Removed from the inherited environment: `GOOGLE_APPLICATION_CREDENTIALS`,
`CLOUDSDK_CONFIG`, `PYTHON_KEYRING_BACKEND`, `KEYRING_PROPERTY_*` and
`COLAB_CLI_*`. A parent tool's credentials can therefore never leak into a
profile. Each profile's `settings.json` turns off the CLI's PyPI update check:
`uv.lock` owns the version.

`gc_profile`'s own commands do not shell out for API calls. They build
`Credentials` from the same secret and call Colab directly. They pass explicit
paths to `colab_cli.state.StateStore`, so the runtimes they create appear in the
official CLI's `sessions.json`.

## Sign-in

- Client: the OAuth client bundled with the official CLI
  (`colab_cli/oauth_config.json`, an "installed app" client). Scopes are
  exactly `colab_cli.auth.PUBLIC_SCOPES`: openid, userinfo.profile,
  userinfo.email, cloud-platform, colaboratory, drive.file.
- Loopback: `http://localhost:PORT/` with PKCE and a `state` check. Paste and
  two-step: redirect `https://sdk.cloud.google.com/applicationdefaultauthcode.html`
  with `token_usage=remote`, the same landing page `gcloud` uses. Between
  `--print-url` and `--code` the PKCE verifier waits in the profile's sealed
  `pending-login` secret for at most 15 minutes.
- Every flow asks for `access_type=offline` and `prompt=consent`, so Google
  always returns a refresh token. The flow checks identity through
  `openidconnect.googleapis.com/v1/userinfo` and requires the colaboratory and
  email scopes before anything is saved.

## Colab tunnel API (what 0.8.1 uses)

All on `https://colab.research.google.com` with `authuser=0`,
`Accept: application/json` and `X-Colab-Client-Agent: colab-cli`. Replies may
start with the XSSI guard `)]}'\n`. A POST must carry a body (`{}`), or some
edges answer 411.

| call | request | reply |
| --- | --- | --- |
| meter | `GET /tun/m/ccu-info` | `currentBalance`, `consumptionRateHourly`, `assignmentsCount`, and (**observed**) `eligibleGpus`, `ineligibleGpus`, `eligibleTpus` - all kept raw |
| list | `GET /tun/m/assignments` | `assignments[]`: `endpoint`, `variant` (0 CPU), `machineShape` (0 standard, 1 high-RAM), `accelerator`, `runtimeProxyInfo{url, token, tokenExpiresInSeconds}` |
| assign | `GET /tun/m/assign?nbh=…&variant=DEFAULT&accelerator=NONE[&shape=hm]`, then the same URL as POST with `X-Goog-Colab-Token: <token from the GET>` | the GET returns either an XSRF `token` or an existing assignment; the POST returns `endpoint` and `runtimeProxyInfo` |
| unassign | `GET /tun/m/unassign/<endpoint>`, then POST with its token | **observed**: HTTP 204, no body; a second unassign of the same endpoint is a 404 |
| keep-alive | `GET /tun/m/<endpoint>/keep-alive/` with `X-Colab-Tunnel: Google` | **observed**: HTTP 200; what the web UI pings, the official CLI removed its pinger in 2026-09 |

- `nbh` is the UUID's text with `-` replaced by `_`, padded with `.` to 44
  characters. It binds an assignment, so `assign` re-GETs with the **same**
  `nbh` after an ambiguous POST failure. A slow success is adopted rather than
  doubled.
- 412 means too many runtimes or a temporary limit. **Observed** on Colab
  Pro: the 4th concurrent CPU runtime is refused with 412; three is the cap.
- Endpoints encode shape and region: `m-s-usc1b7-…` (standard, us-central1),
  `m-hm-ase1a0-…` (high-RAM, asia-southeast1) were assigned minutes apart:
  the region is Colab's choice, not the caller's. 502/503/504 mean no
  capacity. 401 means sign in again.
- The runtime proxy token lasts about an hour. `kernel.py` refreshes it from
  `assignments` when it is within 5 minutes of expiry.
- Jupyter traffic goes to `runtimeProxyInfo.url` with
  `X-Colab-Runtime-Proxy-Token`, and the WebSocket also gets
  `colab-runtime-proxy-token=` in the query. SSH is
  `wss://<runtime>/colab/ssh` with header `X-Colab-Ssh-Pubkey`. It must have no
  `Origin` header, accepts ed25519/ECDSA keys only, and is bridged by
  `colab ssh --proxy-mode`.

**Coming:** Google announced (google-colab-cli#289) that 1.0 moves to
`colaboratory.googleapis.com` and requires a GCP quota project. The tunnel API
"will likely be turned down". The `quotaProject` profile field is already
sent as `X-Goog-User-Project` on public-API calls.

## Resilience: what happens when Colab changes something

| if Colab... | gc_profile |
| --- | --- |
| changes the listing's shape, or answers 2xx with a page | raises `schema_changed` / `unexpected_reply`; nothing is pruned |
| drops a runtime from the listing that still answers | keeps it (`listing_inconsistent`), never assigns a duplicate |
| answers 404 on unassign (gone, or route moved) | `release_unverified` unless the listing and a second signal agree |
| throttles an account (503 HTML on POST assign) | `throttled` + per-account cooldown file; budget refuses locally; `up --profiles` fails over |
| redirects an API call (to sign-in or elsewhere) | `auth_redirect` / `redirected`, never parsed as data |
| returns a google.rpc ErrorInfo | its own slug: `public_api_disabled`, `quota_project_denied`, `scope_insufficient` |
| removes the keep-alive route | keep-alive records `keepalive.degraded` and continues on exec alone |
| turns the tunnel API down | `--backend public` (or `auto`, which switches on 404/410/3xx) with a quota project |
| blocks the borrowed OAuth client | `oauth_client_blocked` (not `token_revoked`); `GC_PROFILE_OAUTH_CLIENT` takes your own client |
| moves an upstream internal gc_profile uses | `compat.py` holds every such import; `tests/test_upstream_contract.py` and `doctor` ("upstream contract") fail by name |
| posts a version notice (how a turndown would be announced) | `doctor` reads upstream's `notices.json` and the latest PyPI release |

Secrets never reach output: `errors.redact` scrubs runtime proxy tokens,
bearer/refresh tokens and Tailscale keys from every error message, hint and
detail, and the CLI's error printer runs it again.

### Bumping the official CLI pin

1. `uv lock --upgrade-package google-colab-cli`
2. `uv run --frozen pytest` (the contract test must stay green)
3. diff upstream `runtime.py`, `state.py`, `contents.py`, `client.py`, `auth.py`, `commands/ssh.py`
4. live smoke: `up`, `sh`, `put`/`get`, `ssh`, `keepalive` for one interval, `down`; `ledger --open` empty
5. update this file

### Windows launcher note

The launchers run `uv sync` as its own step and then `uv run --no-sync python
-m gcprofile`. A running gc_profile (a measurement, a keep-alive) can hold
files uv would replace; the sync then fails with a warning and the installed
version runs, instead of every call failing until those processes exit.

## Ledger

`ledger.jsonl` is append-only. Each line has `event`, `at`, `host`, `pid` and
`tool`, plus the fields for that event. Events are listed in
`ledger.EVENTS`. `ledger --open` pairs openers (`runtime.create`,
`keepalive.start`, `tailscale.join`, `measure.start`) with closers
(`runtime.release`/`runtime.gone`, `keepalive.stop`, `tailscale.leave`,
`measure.finish`) by key, which is the runtime endpoint or the run ID. `ps`
and the keep-alive supervisor write `runtime.gone` when Colab reclaims a
runtime on its own.

## Why Python and not PowerShell

`ag_profile` and `cc_profile` are single-file PowerShell, because they launch
desktop apps. Colab's client, its kernel protocol and its SSH bridge are
Python. Reusing them directly gives JSON, keep-alive and measurements without
parsing another CLI's text, and the same code runs on Windows and Linux. The
launchers keep the ToolKit conventions: exit codes 0/1/2, one JSON object with
`--json`, a profiles file next to a `.d` data directory, validation before
every write, and backups.
