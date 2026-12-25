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
 ├─ colab.py       tunnel and public backends as raw JSON (ccu-info, assignments, assign, unassign, keep-alive)
 ├─ throttle.py    per-account assign budget, cooldown and assign lock
 ├─ ledger.py      ledger.jsonl / usage.jsonl: append, pair openers with closers, compact
 ├─ output.py      one JSON object per command; `ok` and the exit code from one place
 ├─ compat.py      every upstream (colab_cli, jupyter_kernel_client) symbol, the contract check, the sessions
 │                 store (from sessionstore.py), and a kernel client that is safe to garbage-collect half-built
 ├─ sessionstore.py gc_profile's own copy of the sessions (sessions.gc.json), mirrored into the official
 │                 CLI's sessions.json; only additions and fresher tokens are taken back from it
 ├─ kernel.py      code on the kernel via colab_cli.runtime.ColabRuntime (no history log)
 ├─ runtimes.py    up/ps/down/adopt/exec/sh/ssh/ssh-config/put/get/keepalive commands
 ├─ keepalive.py   detached supervisor per runtime
 ├─ spawn.py       windowless background processes that leave the caller's job object (breakaway, else WMI;
 │                 a systemd user service on Linux when lingering is on)
 ├─ measure.py     measurement runs, lifetime and concurrency experiments
 ├─ tailscale.py   tailscaled on a runtime, userspace (or TUN, falling back) (fallback transport)
 ├─ upstream.py    runs `python -m colab_cli.cli` with the profile's environment, inside SessionsGuard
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
`CLOUDSDK_CONFIG`, `PYTHON_KEYRING_BACKEND`, `KEYRING_PROPERTY_*`,
`GC_PROFILE_DIR` and `COLAB_CLI_PUBLIC_API` (set again, to `0`). A parent
tool's credentials can therefore never leak into a profile. The official
CLI's tuning knobs (`COLAB_CLI_REQUEST_TIMEOUT`, `COLAB_CLI_ASSIGN_RETRIES`,
`COLAB_CLI_RETRY_BACKOFF`) pass through. Each profile's `settings.json` turns off the CLI's PyPI update check:
`uv.lock` owns the version.

`gc_profile`'s own commands do not shell out for API calls. They build
`Credentials` from the same secret and call Colab directly. They pass explicit
paths to `colab_cli.state.StateStore` (through `compat.py`), so the runtimes
they create appear in the official CLI's `sessions.json`.

Upstream rewrites `sessions.json` in place (truncate, then write) and reads a
file that does not parse as "no sessions": one write cut short would make
every session look removed, and the next write would make that so. Rounds
9-11 answered with a `sessions.json.bak` and heuristics (newer backup wins,
by mtime); each opened a new hole. Round 12 gave gc_profile a copy of its own;
rounds 12-13 then grew a three-way merge, a generation, per-run journals,
tombstones, a legacy union and a backup fallback around it, each patching an
edge the previous one made. Round 14 replaced all of that with one two-way
rule (`gcprofile/sessionstore.py`, through `compat.state_store()`):

- `sessions.gc.json`, beside `sessions.json`, is gc_profile's copy and what
  a profile's sessions are: `{"format": 1, "sessions": {...}}` (plus a
  constant `generation`, only because gc_profile before round 14 refuses a
  copy without one; older keys, `tombstones` and `base`, are ignored). Only
  gc_profile writes it, always by atomic replace (a temporary file, then a
  rename, retried for up to 10 s while Windows refuses one: a scanner or a
  sync client holding it; then `sessions_write_failed`). `sessions.json` is
  a mirror of it, for the official CLI.
- The official CLI can only add to it (`absorb()`, applied wherever the
  files are read, under its lock): an entry whose endpoint gc_profile's copy
  lacks is taken (the official CLI created it: `new`, `run`, the session
  `ssh` creates), unless the ledger has that endpoint `runtime.release`d or
  `runtime.gone` with no later `runtime.create` for it
  (`ledger.released_endpoints()`, the same reading as `ledger.ended()`, which
  `ps` prunes by); a name gc_profile already
  uses (in any case) for another runtime is never replaced: the entry comes
  under a name of its own (`a-` and the endpoint's last six letters or
  digits, as `adopt --all-unnamed` names; a pass-through reports it as
  `renamed`, with an `info:` line). While the ledger cannot be read (a
  sharing violation), nothing new is taken on that read, with one warning
  per process, and nothing is lost either: `absorb()` hands back what it
  could not decide on, and every write meanwhile carries those entries
  through to `sessions.json` unchanged (`carry()`; one whose name the copy
  uses for another runtime under the name `absorb()` would give it), so the
  official CLI still sees them and the first read that can read the ledger
  takes them (or leaves out the ones it has released). Until round 16 such a
  write mirrored without them and erased them for good. For an
  endpoint both have (matched
  by endpoint, never by name): the token, URL and expiry when the official
  CLI's expiry is later and still ahead (on a tie, or with neither known,
  gc_profile's own stays), a kernel id gc_profile's copy lacks (both writers
  only ever set it once), and the official CLI's own display fields
  (`last_execution`, `running`). Nothing is ever removed because
  `sessions.json` lacks it, and nothing is decided by an mtime.
- The official CLI changes a session by reading it, asking Colab, and
  writing it back by name (`common.get_session`'s token refresh;
  `sync_sessions`' prune, behind `status`, `sessions` and `stop --all`).
  Such a write can land after gc_profile released that runtime: the ledger
  says it was released (every removal of gc_profile's own, a `down`, a
  re-roll, a runtime confirmed gone, follows its `runtime.release` or
  `runtime.gone` record), so it never comes back. The ledger is append-only
  and no older writer drops it; compaction keeps every closed line for
  `KEEP_RECENT` (7 days) in the live file, which `released_endpoints()`
  reads. `adopt`, gc_profile's own write, is not filtered: it may write an
  endpoint the ledger once called gone, and its `runtime.create` (later than
  that `runtime.gone`) takes the endpoint out of `released_endpoints()`:
  absorb and `ps --repair` treat it as live again (until round 18 a
  runtime once recorded gone, even by mistake, was excluded for good). So
  does the `purpose: relisted` record `ps` or `down` writes for a runtime
  Colab still lists after the ledger recorded its end (round 27). Its own
  read-modify-writes are one step under the lock and keyed by endpoint
  (`remove_if(name, endpoint)` for every release or gone runtime,
  `update_if` for the kernel's token refresh): a release never removes, and
  a stale refresh never touches, a later runtime that took the name; a
  refresh that lands on nothing is `session_replaced` or
  `session_not_found`, never the stale session. gc_profile's own `exec`
  writes no `running` marker (the official CLI's `status` alone shows it),
  and the kernel id it records is best effort: no session write changes an
  exec's result or exit code.
- A torn, blank, invalid or missing `sessions.json` adds nothing.
- Every gc_profile write, under the official CLI's own lock
  (`sessions.json.lock`, a reader/writer lock), absorbs, applies its change,
  replaces `sessions.gc.json`, then mirrors `sessions.json` (a rename too:
  under that lock no reader holds the file; if Windows still refuses the
  rename, an in-place write; if that fails too, a warning, and the next
  write mirrors again). A kill between the two leaves a `sessions.json` that
  lags: what it holds that the copy dropped was released first, so it adds
  nothing back. Every write also removes what older versions and killed
  writers left: `sessions.json.bak`, the `sessions.passthroughs/` journals,
  and temporary files of atomic writes (`.sessions*.tmp`, with tokens)
  older than five minutes.
- Without `sessions.gc.json` (a profile no round-14 gc_profile wrote yet),
  `sessions.json` is read by the same rule, absorbed into no sessions (as
  `repair()` does: released endpoints left out, a name that differs only in
  case from one already taken gets one of its own), and the first write
  makes that gc_profile's copy (a one-time import); a `sessions.json.bak` is
  never read, and that write removes it. While the ledger cannot be read, no
  copy is made (nor by `repair()`): it would start without the entries not
  yet taken. A write then changes `sessions.json` alone, with them carried
  through, and the import happens at the first write that can read the
  ledger. A `sessions.gc.json` that does not
  parse is `sessions_unreadable` (as is a `sessions.json` that does not
  parse before the import; the message says which), and nothing is written
  over it: `compat.read_sessions()` returns None (unknown, not "no
  sessions"). `ps --repair` runs `repair()` first, before Colab is asked
  anything: it sets the copy aside as `sessions.gc.json.damaged-STAMP-ID`
  (unique, so an earlier one is never overwritten; any write removes one
  older than 30 days) and starts again from `sessions.json` or from none.
  Then, with the listing, it restores a listed runtime that has no session
  and is not in `released_endpoints()`, under the name this profile's
  latest `runtime.create` gives it, unless that name (in any case) is
  taken. When the listing fails, the local repair stands: the answer is
  ok, with a warning that the restore was skipped.

The official CLI runs only inside gc_profile's pass-throughs (`colab --`, `ssh`, `proxy`, `colab
new` through `run_teeing_stderr`): every `upstream.exec_passthrough` goes through
`upstream.SessionsGuard`. The words are read with the official CLI's own parser
(`compat.parse_command_line`: typer's click group, so the command is found past global options and
an alias is its command, `start` being `new`); `--config`, `-c`/`--client-oauth-config` and
`--public-api`/`--no-public-api` are a usage error (they would point it at another sessions file,
OAuth client or backend), and `update` stays blocked behind any option. The same parse gives the
command's own options: help (`-h`/`--help` where the parser reads it as help, not inside `ssh`'s
command or after `--`), the `help`, `version`, `readme` and `skill` commands, and no command at all
run without the guard (they touch no session), after the refused options are checked; `new` and
`run` with a `-s NAME` the profile already has (in any case) are `session_exists` before anything
runs (the official CLI would create a second runtime, which absorb would name `a-...`). The contract
test fails if those options or commands change. No lock is held across the run (an interactive ssh
or proxy can last hours), and nothing is left on disk for it: before it, under the lock, refuse
unreadable sessions where the command may assign (`new`, `run`, `ssh`, `ssh --proxy-mode`, `exec`:
the official CLI would read none and create a runtime for the session it does not find), write the
`sessions.json` it will read (a damaged one is written back from gc_profile's copy), and keep the
sessions it was handed in this process.

After it, under the lock: absorb what it added, and mirror. Then, without the lock: a session it was
handed that is still gc_profile's and gone from its file is checked with Colab. One its `stop`
stopped itself (`SessionsGuard._stopped`: the last `session_terminated` the official CLI appended to
its history log in this run says `user_requested`, not `pruned`; with nothing to read there, and
only when the official CLI exited 0 (`exec_passthrough` hands its exit code to the guard: a failed
stop says nothing about an unassign), the session `-s` names, or with neither `-s` nor `--all` the
only one handed; its options are read by the official CLI's own parser, `read_words`, so `-sdev` and
`--session=dev` count) is a release once the listing lacks it (`verify_gone(..., released=True)`, up
to `STOP_VERIFY_SECONDS`; its proxy lingers, so it is not asked): `runtime.release`, `verifiedGone:
true`. One Colab still lists after that is kept, with a `runtime.stop_requested` record: whichever
check later confirms it gone (`ps`, `exec`, the keep-alive, `up NAME`: `forget_gone`; `down`:
`release_tracked`) records `runtime.release` for it (its minted join closes with
`runtime_released`), not `runtime.gone`. The history log's folder (HistoryLogger's default
`log_dir`, read from upstream), its `session_terminated` event and the `user_requested`/`pruned`
reasons are `compat.HISTORY_*`; `compat.history_problems` (in the contract check and
`tests/test_upstream_contract.py`) checks them against the installed upstream's `history.py` (a
default `log_dir` that is not a `~/` path is a problem, though the pinned folder is read then),
`commands/session.py` (`_stopOne` unassigns, then logs `user_requested`) and `common.py` (`State`
makes its logger as `HistoryLogger()`, with that default folder; `State.prune_session` logs
`pruned`).

Any other (`sync_sessions`' prune after one listing missed the runtime, which `stop --all` and a
stop with no `-s` run first) is dropped once two signals agree the runtime is gone (`judge_gone`:
`runtime.gone`), kept otherwise, with an `info:` line; the sessions it created are recorded in the
ledger (`runtime.create`, `purpose: colab`, the backend `upstream.PASSTHROUGH_BACKEND`, the one
`profile_env` sets: `colab ssh` and `proxy`'s auto-created runtimes too). What counts is the ledger,
not what the official CLI was handed: every session whose endpoint has no open `runtime.create` (and
that gc_profile did not release or see gone) is recorded, so one whose record failed (a ledger that
could not be read or written at the end of an earlier pass-through) is recorded by the next
pass-through, or by `ps` (for a listed one), as `purpose: reconciled`, with `assignedAt: null`
(`ledger.NULLABLE`: kept though null): it was assigned at some unknown time before that line, so
`createdAt` and `ageMinutes` are null for it, and `expectedReclaimAt` too unless its activity file
says more (then it counts from that). `ps` skips this while the profile's assign lock is held
(`throttle.assign_busy`, which does not wait; a lock that fails other than by its timeout, an I/O
error, is said in a warning and read as held): a `colab new` holds it for its whole run and records
its own session (`purpose: colab`) as it ends, so a `ps` meanwhile no longer labels that session
`reconciled` first. A pass-through `run`, `ssh` or `exec` that creates a runtime holds no such lock:
a `ps` while it runs can still record its session as `reconciled` (with no `assignedAt`) before its
own end does. That race only labels: the runtime is recorded and tracked either way.

A gc_profile killed mid-run needs no marker: what the official CLI added is absorbed by the next
read, and nothing it removed is taken. A torn `sessions.json` afterwards (the official CLI killed
mid-write) adds nothing, with a warning; after `colab stop` the sessions it named are checked with
Colab as above. After a command that may assign (`new`, `run`, `ssh`, `exec`), the runtime it got
has no session then: Colab's listing is read (best effort, at most 30 s), and each listed runtime
that no session names, that was not handed to it, that the ledger has not released and has no open
record of is recorded (`runtime.create`, `purpose: passthrough`, no name, `unconfirmed: true`), with
a warning naming `adopt` and `down`. A browser's runtime started meanwhile looks the same, so `down
--all` does not count an `unconfirmed` record as gc_profile's; `adopt` writes a named
`runtime.create` without `unconfirmed` for it, after which `ps --repair`, `sessionMissing` and `down
--all` treat it as gc_profile's. Nothing after the run replaces the official CLI's exit code: a
failure to read, settle or record is a warning.

`compat.read_sessions()` tells "no sessions" from "unreadable": the
keep-alive supervisor stops with `session_removed` only when NAME is missing
from what that read returns (so never over a damaged or emptied file), and
`ps` and `doctor` warn about unreadable sessions and about a listed
runtime the ledger knows by a name that has no session (`sessionMissing`;
`ps --repair`). `up` (and `--profiles`, for every candidate), `measure run`,
`measure lifetime`, `adopt`, `ssh` and `proxy` refuse with
`sessions_unreadable` before taking a lock or sending anything while the
sessions cannot be read: a runtime whose session could not be saved would
bill without a name.

Names: a profile or session name that differs from another only in case, or
is a Windows device name (`con`, `prn`, `aux`, `nul`, `com0`-`com9`,
`lpt0`-`lpt9`, with any extension), is refused when it is made (`add`,
`rename`, `import-ag`, `up`, `adopt`): its directory or its keep-alive files
would be another's, or a device, on Windows (and, for case, macOS). Names
already in the profiles file are still read.

`gc_profile colab -- ARGS` runs the official CLI as is. What it creates
(`new`, or `ssh`/`exec` without an existing session, which auto-create one)
bypasses gc_profile's assign path, so the passthrough compares the profile's
sessions before and after and records any new runtime as `runtime.create`
(`purpose: colab`). `new` goes through as much of the assign path as it can
without knowing the official CLI's nbh: it runs under the profile's assign
lock after the budget, cooldown and runtime-cap checks (the cap as `up`
checks it: a POST refused at the cap still feeds the throttle), with `COLAB_CLI_ASSIGN_RETRIES=0`
(the official CLI otherwise repeats a 503'd POST three times); its stderr is
shown and read, so a failure is recorded as `runtime.create_failed` (counted
by the budget) and a reported HTTP 503/429 starts the cooldown. A `new`
killed mid-assign leaves no intent: only the session file the official CLI
writes, if it gets that far, can reveal it.

## Sign-in

- Client: the OAuth client bundled with the official CLI
  (`colab_cli/oauth_config.json`, an "installed app" client). Scopes are
  exactly `colab_cli.auth.PUBLIC_SCOPES`: openid, userinfo.profile,
  userinfo.email, cloud-platform, colaboratory, drive.file.
- Loopback: `http://127.0.0.1:PORT/` with PKCE and a `state` check (the
  literal address, so a browser never tries an IPv6 `::1` nothing listens on). Paste and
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
| meter | `GET /tun/m/ccu-info` | `currentBalance`, `consumptionRateHourly`, `assignmentsCount`, and (**observed**) `eligibleGpus`, `ineligibleGpus`, `eligibleTpus` - all kept raw; a zero count may be omitted |
| list | `GET /tun/m/assignments` | `assignments[]`: `endpoint`, `variant` (0 CPU), `machineShape` (0 standard, 1 high-RAM), `accelerator`, `runtimeProxyInfo{url, token, tokenExpiresInSeconds}`; an empty listing may be `{}` |
| assign | `GET /tun/m/assign?nbh=…&variant=DEFAULT&accelerator=NONE[&shape=hm]`, then the same URL as POST with `X-Goog-Colab-Token: <token from the GET>` | the GET returns either an XSRF `token` or an existing assignment; the POST returns `endpoint` and `runtimeProxyInfo` |
| unassign | `GET /tun/m/unassign/<endpoint>`, then POST with its token | **observed**: HTTP 204, no body; a second unassign of the same endpoint is a 404 |
| keep-alive | `GET /tun/m/<endpoint>/keep-alive/` with `X-Colab-Tunnel: Google` | **observed**: HTTP 200, yet pinging it every 20 min did not delay reclaiming (kernel executions do, see the measurements); what the web UI pings, the official CLI removed its pinger in 2026-09 |

- `nbh` is the UUID's text with `-` replaced by `_`, padded with `.` to 44
  characters. It binds an assignment, so `assign` re-GETs with the **same**
  `nbh` after an ambiguous POST failure. A slow success is adopted rather than
  doubled.
- 412 means too many runtimes or a temporary limit. **Observed** on Colab
  Pro: the 4th concurrent CPU runtime is refused with 412; three is the cap.
  `up` skips the request when the meter already counts the cap (a refused
  POST still feeds the throttle); the cap it checks is 3 unless a profile's
  `maxRuntimes` or `GC_PROFILE_MAX_RUNTIMES` says otherwise (0: no local
  check). Colab's own 412 is the authority either way.
- Endpoints encode shape and region: `m-s-usc1b7-…` (standard, us-central1),
  `m-hm-ase1a0-…` (high-RAM, asia-southeast1) were assigned minutes apart:
  the region is Colab's choice, not the caller's. 502/503/504 mean no
  capacity. 401 means sign in again.
- The runtime proxy token lasts about an hour. `kernel.py` refreshes it from
  `assignments` when it is within 5 minutes of expiry; when that refresh
  fails (an OAuth refresh or listing error, a listing without the runtime
  that nothing confirms is gone) and the stored token has not expired yet,
  it uses the stored one. Every other listing that names a session stores
  its token too (`kernel.remember_proxy`: `ps`, each keep-alive cycle, `up
  NAME`, a lifetime poll), written only when the token or URL changed or the
  stored one is within those 5 minutes of expiry: a session that runs no
  exec (SSH only, `--mode ping`) keeps a live token, so when a later listing
  misses the runtime its proxy can still be asked. The liveness probe
  (`GET <proxy>/api/kernels`) treats only 404/410 as "gone": 401/403 is what
  a stale token gets and 5xx what a busy edge gets, and a token known to be
  expired is not tried on the tunnel (the meter decides instead); on the
  public backend, which has no meter, it is (a 404/410 still says gone).
- Tunnel runtimes have no runtime ID. (An earlier version recorded a made-up
  `r-<nbh uuid>`; it is ignored, since releases only ever go through the
  backend recorded with the runtime.)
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

### The public backend is a known single point of failure

`PublicApi` is the only fallback for the turndown, and it is **unverified**:
our accounts get 403 `SERVICE_DISABLED`, and a consumer account may not be
able to supply a quota project at all. Read from the announcement, not
observed: the long-running operation's `:wait` URL, the `connectionInfo` /
`runtimeSpec` field names, and what DELETE answers. There is no public meter
(`ccu_info` keeps calling the tunnel) and no keep-alive route. Consequences,
by design:

- every meter-based check (an empty listing, the second "gone" signal,
  `usage`, orphan closing in `ps`) reports `meter_unavailable` /
  `listing_unverified` or keeps things open instead of guessing; an empty
  public listing is accepted without a meter, since there will be none.
  The meter is never a "gone" signal for a public runtime, even while the
  tunnel still answers (`ColabApi.meter_agrees` is None unless
  `backend == "tunnel"`): it counts the tunnel's runtimes, not this
  listing's. There a proxy 200 means alive, a 404/410 gone (asked even with
  an expired token) and a missing proxy unknown; messages say "no second
  signal exists on the public backend" (the reason stays
  `meter_unavailable`). A runtime that stays unknown can be dropped with
  `down NAME --forget`: `runtime.gone` with `verified: false`,
  `forgotten: true`, after a warning, refused (`still_listed`) while it is
  listed and (`still_answers`) while its proxy answers;
- keep-alive runs on kernel activity alone (`--mode ping` is refused);
- a runtime is released and verified only through the backend recorded with
  it, so switching a profile's backend never "releases" a runtime the other
  backend cannot see; DELETE's 404 is "unproven", like the tunnel's;
- `doctor` warns for every profile whose backend is `public` or `auto`, and
  for a reachable public API too, until someone observes an assign and a
  release and updates this section.

## Resilience: what happens when Colab changes something

| if Colab... | gc_profile |
| --- | --- |
| changes the listing's shape, or answers 2xx with a page | raises `schema_changed` / `unexpected_reply`; nothing is pruned |
| answers an empty listing the meter contradicts (or cannot confirm, on the tunnel) | `listing_unverified`; `down --all` releases nothing and fails instead of "nothing to release" |
| answers the meter with neither `consumptionRateHourly` nor `assignmentsCount` (a literal `{}`) | no information: never "0 runtimes", so never the second signal that a runtime is gone, nor a confirmation of an empty listing (a real meter sends its rate, 0 included; JSON omits only a zero count) |
| cannot be asked (an OAuth refresh, a listing error, a changed schema) during a keep-alive cycle | the cycle's listing check is "unknown", not a failure: the no-op still runs (on the stored proxy token if needed) and only its own failure counts; a listing that shows the runtime gone (two signals) or replaced still stops the supervisor |
| drops a runtime from the listing that still answers | keeps it, whatever the meter says (`confirm_gone`: the listing and the meter are one Colab service, so one glitch can fool both, and the runtime's own proxy is the only independent check; round 17 took one the meter did not count as gone, and round 18 reverted that), never assigns a duplicate; the meter is the second signal only when the proxy cannot be asked, and only on the tunnel (`listing_inconsistent`; `meter_unavailable` when no second signal exists). Observed live, Colab's proxy kept answering 200 with a real `/api/kernels` list for 1-2 min after an unassign (204, the listing empty, the meter at rate 0 and 0 assignments), 404 from about 2.3 min: a runtime released elsewhere is seen gone that much later, the safe direction. A session whose runtime the ledger records as released or gone (with no later `runtime.create`) is pruned by `ps` without asking the proxy at all; `down`'s own release is verified by the listing and the meter even while the proxy lingers (`verify_gone`: its unassign, answered 2xx or 404, is the evidence `confirm_gone` lacks); an unassign that raised (a network error, a 5xx, a timeout) is no such evidence, so then `confirm_gone`'s rules apply (a proxy 200 is alive, the meter counts only when the proxy cannot be asked) |
| answers 404 on unassign (gone, or route moved) | `release_unverified` unless the listing and a second signal agree (then `alreadyGone: true`: it went before the call); a runtime whose end the ledger records already (`ledger.ended`: the leave before the release found it gone, or another check meanwhile) is not reported open while the check cannot decide (`verify_gone` answers None: signals disagree): that record is the proof, so `verifiedGone: true`, `alreadyGone: true`, and what the brief check (or the unassign) found is a `warning`. One Colab still lists at the end of the check (`verify_gone` answers False) proves that record (or the leave's verdict) wrong: `release_unverified` (a failed unassign's error in its `details.unassignError`), its session and tailnet join are kept, and a recorded end is reopened (`runtimes.reopen_relisted`: a `runtime.create` with `purpose: relisted`, `assignedAt: null`, so `ledger.ended` drops the stale end and `ledger --open` shows it) |
| lists a runtime whose end the ledger records (a wrong meter-only verdict, say) | `ps` reopens it the same way (`purpose: relisted`), at once (being listed is positive evidence: no debounce), with a warning and a `relisted` item in its JSON (`end`, `endAt`, `reopened`; `--no-prune` warns and writes nothing); before anything reads that end: its tailnet join is not closed as an ended runtime's, and the ledger's word on an end (a session pruned without asking the proxy) stays only for a runtime Colab does not list |
| fails the unassign call, yet the runtime is verifiably gone | released, with the call's error as a `warning` (verifiably: missing from the listing, and its proxy answers 404/410, or cannot be asked and the meter agrees) |
| throttles an account (503 HTML, or 429, on POST assign; on the public backend a create operation failing with code 8, RESOURCE_EXHAUSTED) | `throttled` + per-account cooldown file (30 min, doubling to 60), whatever ErrorInfo comes with it (`RATE_LIMIT_EXCEEDED` stays in `details.errorInfo`); a budget of 5 per 20 min refuses locally, one assign at a time per account, no request at the runtime cap; `up --profiles` fails over, but never over an assign whose outcome is unknown (`details.assignOutcome: "unknown"`): that one may still land, so it ends in `assign_in_doubt` |
| kills `up` mid-assign (SIGTERM, a timeout, TerminateProcess), or the network drops during the POST | SIGTERM/SIGHUP/SIGBREAK unwind like Ctrl-C; the `runtime.assigning` intent stays open (Colab may still complete the assign), `ps` / `down --all` reconcile it by nbh, and a retried `up NAME` takes over what landed instead of assigning a duplicate; while nothing has landed and the intent is younger than 15 minutes (45 while Colab cannot be asked about it), `up NAME` refuses (`assign_in_doubt`), `ps` lists it as `pendingAssigns` and `down --all` fails (not over one whose process still runs, `inProgress`, nor one without the sweep's `--label`s) |
| leaves a kernel busy (an exec that timed out, Ctrl-C) | the cell is interrupted (`POST /api/kernels/<id>/interrupt`) if it was ours and had started; a command that finds the kernel busy fails `kernel_busy` |
| redirects an API call (to sign-in or elsewhere) | `auth_redirect` / `redirected`, never parsed as data |
| returns a google.rpc ErrorInfo | its own slug: `public_api_disabled`, `quota_project_denied`, `scope_insufficient`, `rate_limited`; on an allocating request a throttle stays `throttled` |
| removes the keep-alive route | keep-alive records `keepalive.degraded` and continues on exec alone (from the first cycle on the public backend) |
| turns the tunnel API down | `--backend public` (or `auto`, which switches on 404/410/3xx) with a quota project |
| blocks the borrowed OAuth client | `oauth_client_blocked` (not `token_revoked`); `GC_PROFILE_OAUTH_CLIENT` takes your own client |
| moves an upstream internal gc_profile uses | `compat.py` holds every such import (state, contents, runtime, the kernel client's `interrupt` and `_manager.client`, StateStore's private load/save methods, the official CLI's command-line parser and the global options and commands gc_profile holds to its rules); `compat.contract_problems()` checks them for both `tests/test_upstream_contract.py` and `doctor` ("upstream contract"), which fail by name |
| fails a kernel client's construction (a stale kernel id, an expired token) | jupyter_kernel_client's half-built client would log an AttributeError traceback from `__del__` -> `stop()` (no `_manager`); `compat.harden_kernel_client()` gives the class `_manager = None`, so `stop()` (which checks it) does nothing for such an object |
| posts a version notice (how a turndown would be announced) | `doctor` reads upstream's `notices.json` and the latest PyPI release |

Secrets never reach output: `errors.redact` scrubs runtime proxy tokens,
bearer/refresh tokens, Tailscale keys and secrets, credentials in a URL's
query string (`token=`, `key=`, `sig=`, ...) and any value under a
secret-named key (`token`, `client_secret`, ...) from every error message,
hint and detail. It runs again over the whole answer (`Output.finish`, JSON
and human alike), every ledger line, every keep-alive log line, and every
measurement manifest, result file and row (meter, polls, steps, guest logs).

### Bumping the official CLI pin

1. `uv lock --upgrade-package google-colab-cli`
2. `uv run --frozen pytest` (the contract test must stay green)
3. diff upstream `runtime.py`, `state.py`, `contents.py`, `client.py`, `auth.py`, `history.py`, `common.py`,
   `commands/ssh.py`, `commands/session.py`
4. live smoke: `up`, `sh`, `put`/`get`, `ssh`, `keepalive` for one interval, `down`; `ledger --open` empty
5. update this file

### The official CLI's ProxyCommand

The official CLI's own `colab ssh` writes an ssh `ProxyCommand` of `python -m
colab_cli.cli ssh --proxy-mode ...`: a bare `-m`, without `-P`, run by ssh from
whatever directory ssh was started in, where `-m` alone would import a module
planted there first. gc_profile does not change upstream's command line; it is
covered because ssh inherits the official CLI's environment, in which
`upstream.profile_env` sets `PYTHONSAFEPATH=1` (the same as `-P`;
`tests/test_round11.py`, L1). gc_profile's own `ssh-config` ProxyCommand runs
`python -P -m gcprofile`.

### Windows launcher note

The launchers run `uv sync` as its own step and then `uv run --no-sync python -P -m gcprofile`. `-P`
(safe_path, Python 3.11+): `-m` alone puts the current directory first on `sys.path`, so a
`filelock.py` (or any module gc_profile imports) planted where it is run would run as the user.
Every interpreter gc_profile starts gets it too: the supervisor (which also runs in the profile's
directory), the WMI bootstrap, the official CLI (`colab_command`), the ssh-config ProxyCommand; and
`profile_env` sets `PYTHONSAFEPATH=1` for the official CLI's own ProxyCommand (`python -m
colab_cli.cli`, which ssh runs from wherever it was started). A running gc_profile (a measurement, a
keep-alive) can hold files uv would replace; the sync then fails and the installed version runs,
instead of every call failing until those processes exit. Most such failures are uv reinstalling the
project itself (editable, so nothing that runs changes; any touch of `pyproject.toml` triggers it),
so after a failed sync the launcher asks `uv sync --frozen --check --no-install-project --inexact`
whether every locked package is installed at its locked version.

Only when it is not is a warning printed, even with `-q`: after a pull that adds a dependency, new
source on old packages fails at import, and this line is the only clue. Every launcher prints the
same plain line on stderr, whatever the arguments (none of them scans its arguments for `--json` any
more), and sets `GC_PROFILE_ENV_SYNC_FAILED=1` for the run it starts (clearing one the caller had,
and in `gc_profile.ps1` restoring the caller's value afterwards, since a script may run in the
caller's session). `cli.main` pops it (no child inherits it) and `Output` puts `env_sync_failed:
...` first in a JSON answer's `warnings`, an error answer's too; text mode adds nothing to the
launcher's line. Until round 18 the launchers printed a JSON line on stderr instead, with `--json`
among gc_profile's own words. uv itself never comes from the current directory: cmd.exe (and
`where`) look there before PATH, so `gc_profile.cmd` sets `NoDefaultCurrentDirectoryInExePath=1`,
resolves `uv.exe` with `%~$PATH:I`, which searches PATH alone (else `%XDG_BIN_HOME%`,
`%USERPROFILE%\.local\bin`, `%USERPROFILE%\.cargo\bin`), and runs it by its full path; PowerShell's
`Get-Command` and a POSIX `command -v` never search it (tested with a planted `uv.exe`, `uv.cmd` and
`uv` in the working directory). gc_profile itself is no different: Windows' own search
(CreateProcess for a bare program name, and `shutil.which`, which puts the current directory first
even when given a `path=`) looks in the current directory first unless that variable is set. So
`cli.main` sets it for its process, `upstream.profile_env` for the official CLI it runs (whose ssh
and ssh-keygen it starts by bare name, from `gc_profile ssh` and `proxy`), and gc_profile's own
lookups (`fsutil.find_tool`: ssh, ssh-keygen, tailscale, cygpath, uv) search `PATH`'s absolute
directories one by one and run what they find by full path; on Windows they take only an `.exe` or
`.com`, never the `.cmd` or `.bat` that `PATHEXT` (and `shutil.which`) would take as well, which
cmd.exe would run, parsing every argument a second time (`doctor` looks for a `uv.cmd`/`uv.bat` shim
by name, to warn about it).

Until round 16, `doctor` ran a planted `ssh.exe` (`ssh -V`), and every converted path argument under
Git Bash a planted `cygpath.exe`. `gc_profile.ps1` runs its native commands with
`$ErrorActionPreference = 'Continue'`: Windows PowerShell 5.1 turns a native command's redirected
stderr into an error record, which `'Stop'` would throw before the fallback runs. Output a script's
native command writes reaches its caller as strings, decoded with `[Console]::OutputEncoding` (an
OEM code page), and pipeline input is encoded with `$OutputEncoding` (ASCII in 5.1); the launcher
sets both to UTF-8 (no BOM) for the call and restores them, and forwards `$input`, which a script
does not do by itself. It sets and restores `[Console]::InputEncoding` the same way: 5.1 writes a
native command's piped stdin through it, and under code page 65001 that is UTF-8 with a BOM, so EF
BB BF would arrive first (with no console to set, the two `[Console]` encodings are left as they
are). Under `-File` with a redirected stdin the script's pipeline input is the process's stdin:
`$input` would decode it with the console code page and re-join its lines with CRLF, so the launcher
leaves it to uv, which inherits the handle.

It looks `$input` up by name: a script that mentions it has stdin read away before it runs (so a
never-closing stdin would hang every call). Windows PowerShell 5.1 `-File` rejects a lone `-`
argument before the script runs; `--file=-` is the spelling for it. `--json` output is ASCII
(`\uXXXX`), so it survives any decoding. Re-joined lines still end in CRLF and `>` in 5.1 writes
UTF-16: byte-exact files need cmd.exe, a POSIX shell or `get`. Windows PowerShell 5.1, pwsh before
7.3, and pwsh with `$PSNativeCommandArgumentPassing = 'Legacy'` build a native command line without
escaping embedded double quotes, and drop empty arguments: `'print("hi")'` would reach uv.exe as
`print(hi)`, `'echo "a b"'` as two words.

Escaping them first does not help: 5.1 counts every `"`, escaped or not, and wraps anything with a
space at an even count in quotes of its own. In those modes `gc_profile.ps1` writes uv's whole
command line itself, each argument quoted as CommandLineToArgvW and Rust parse it (backslashes
doubled before a quote and at the end, quotes as `\"`, wrapped when it has whitespace or quotes, an
empty one as `""`), puts it in `GC_PROFILE_UV_ARGS` and runs `& uv --% %GC_PROFILE_UV_ARGS%`: `--%`
hands the line over verbatim, expanded once (a `%VAR%` inside an argument stays as typed).
gc_profile drops the variable at start-up, so no child inherits it. pwsh 7.3+ in its default
`Windows` (or `Standard`) mode passes `@args` correctly and gets them as they are. An unquoted `a,b`
is an array by the time the script sees it: pwsh 7.3+ would pass its items as separate words
(`--profiles a b`), 5.1 and Legacy mode joined with a space; the launcher joins every array argument
with `,` before either path. It resolves `uv.exe` only (`Get-Command -All`, filtered to `.exe`),
past any `uv.cmd`/`uv.bat` earlier on `PATH`: PowerShell runs a batch file through `cmd.exe /c`,
whose quote state flips at every `"` in an argument, so an `&` or `|` there would split the command
line (and `%VAR%` expand). With only a shim, an argument holding `"`, `%`, `&`, `|`, `<`, `>`, `^`,
`!` or a line break is refused (exit 2) before anything runs.

The checkout's own path reaches a shim too (`--project`): with only a shim, a `$PSScriptRoot`
holding one of those characters (`C:\A&B\`) is refused the same way. `tests/test_launchers.py`
checks all of this with a real `uv.exe` stand-in (distlib's launcher with a script that records its
argv), under Windows PowerShell 5.1 and pwsh in its default, Legacy and Standard modes, and the
README's PATH forms: the cmd.exe shim without `call` (a `call` would parse `%*` once more and double
every `^` inside quotes) and PowerShell's `Set-Alias` or function, which run `gc_profile.ps1`
itself. `gc_profile.cmd` runs `uv.exe` alone, and refuses (exit 2, before anything runs) when `PATH`
has only a `uv.cmd`/`uv.bat` shim and none of the folders uv's installer uses has `uv.exe` (until
round 16 it took the shim, even over `%USERPROFILE%\.local\bin\uv.exe`): cmd.exe runs a shim with
its arguments parsed a second time, so an `&` escaped for the first parse (`print(1)^^^&calc` typed
at a prompt reaches the launcher as `print(1)^&calc`) would split the shim's command line and run
what follows. As a batch file it is itself subject to cmd.exe's parsing of its arguments (quote `&`,
`|`, `<`, `>`, `^`; `%` in a batch file is `%%`). It reads none of its arguments itself; they reach
uv only through `%*` on the run line.

Until round 17 a `call :sync_failed %*` scanned them for `--json` (CALL parses its line a second
time, so an escaped `&` or `|` aborted it silently); round 17's SHIFT/GOTO scan (`if "%~1"==""`)
still exited 255 on a quote mid-word followed by an escaped metacharacter (`"a b"c^&x`) and stopped
at an empty `""`; round 18 removed the scan (see the failed sync above). `tests/test_launchers.py`
runs it with a `uv.exe` stand-in only.

A process without a console at all (started detached: a background job of a
console-less shell, Task Scheduler, an agent's tool) that starts a console
program without naming its standard handles gives it a new console, and the
child's stdin/stdout/stderr are that console, not the files or pipes the
parent was given: the official CLI's output, and ssh's under it, were lost
(`ssh NAME -- CMD` exited 0 with an empty capture). `upstream.child_io()`
names the handles explicitly then, with `CREATE_NO_WINDOW` (a windowless
console the official CLI's own children share, inheriting the handles);
with a console nothing changes. `tests/test_round11.py` (S1) runs the
pass-through from a `DETACHED_PROCESS` driver with its stdout in a file.

## Ledger

`ledger.jsonl` is append-only. Each line has `event`, `at`, `host`, `pid`, `pidStarted` (the
process's start time, so a reused pid is not taken for it) and `tool`, plus the fields for that
event. Events are listed in `ledger.EVENTS`; readers ignore fields and events they do not know, so
old lines stay valid. `ledger --open` pairs openers (`runtime.assigning`, `runtime.create`,
`keepalive.start`, `tailscale.join`, `measure.start`) with closers
(`runtime.create`/`runtime.create_failed` for an assign, keyed by its nbh;
`runtime.release`/`runtime.gone`, `keepalive.stop`, `tailscale.leave`, `measure.finish`, keyed by
endpoint or run ID); `runtime.stop_requested` (a `colab stop` Colab still listed afterwards) opens
and closes nothing: it makes that runtime's later end a release. `ps`, `up`, `exec`/`sh` and the
keep-alive supervisor write `runtime.gone` (and drop the local session and
`<profile>/activity/<endpoint>`) when two signals agree Colab reclaimed a runtime on its own.

Only the runtime's proxy answering 404/410 acts at once (`ColabApi.gone_signal` says which signal
agreed). When the meter is the second signal - a ledger runtime with no session (no proxy to ask),
or a session whose proxy cannot be asked (an expired token, a 401, a 5xx) - `runtimes.judge_gone`
takes it for gone only when the listing also missed it, the meter agreeing, at a check at least 3
min earlier (`runtimes.ORPHAN_DEBOUNCE`): one glitch of the listing and the meter, one Colab
service, cannot end it. The first miss is kept per endpoint in `<profile>/missed.json` (under
`missed.json.lock`), written only when the meter agrees, forgotten once the runtime is listed again,
answers, the meter disagrees or it is gone, and taken for a fresh first miss once it is over 30 min
old (`MISS_STALE`) or later than now (the clock moved back); round 19's `orphans-missed.json` is
deleted (looked for once per process). Until the second miss the runtime is "missing (unconfirmed)"
(`UNCONFIRMED`): `ps` warns (and `ps --json` lists it in `unconfirmed`, `reason: meter_once`, with
`firstMissAt`: `_ps_rows`'s `report`, which also lists every other known runtime the listing lacks,
kept or found gone at that check, under `unconfirmed` or `gone`), `up NAME` and `exec`/`sh` refuse
with `gone_unconfirmed` (also after a kernel 401/404), a keep-alive cycle notes it, and nothing is
pruned. `ps` (sessions and orphans), `exec`/`sh` (`_fresh_state`, and a kernel 401/404), `up NAME`,
the keep-alive supervisor and a session the official CLI pruned all go through it (one a `colab
stop` stopped itself is released, as by `down`: the listing's lack of it settles it, and
`forget_gone(..., released=True)` records it as one: `runtime.release` with `verifiedGone: true`,
its minted join closed with `reason: runtime_released`; so is one with a `runtime.stop_requested`
since its latest `runtime.create`, `ledger.stop_requested`: a `colab stop` Colab still listed for 10
s).

`runtimes.forget_gone` (and `down --forget`) also closes the runtime's open `tailscale.join` with a
`tailscale.leave` (`ok: false`, `reason: runtime_gone`, note "ephemeral node; the tailnet drops it")
when its `keySource` is `minted`; any other join is closed too (`reason:
runtime_ended_node_unverified`: nothing can reach the node once its runtime is gone), and the one
warning, in the JSON as `tailnetWarning`, says to remove the node in the admin console if its key
was not ephemeral (`tailscale.close_gone_join`); `up NAME` puts it in its answer's
`tailnetWarnings`. The keep-alive supervisor, whose log nobody reads (at its listing check and at
its exec, `kernel.execute(..., defer_unminted=True)`), and a session a `colab --` pass-through
dropped (no JSON of its own) leave such a join open (`defer_unminted`) for the next `ps` to close
and warn about (or a `down` of that same runtime; a `down` of another one leaves it to `ps`).
`measure lifetime` confirms a reclaim of its runtime its own way (`GONE_CONFIRM_SECONDS`,
`firstMissAt` in its polls), asking its proxy first, then records it through `forget_gone` too (the
warning as `tailnetWarning` in its manifest and answer). A verified release
(`runtimes.release_tracked`: `down`, measurements) closes the join the same way (`reason:
runtime_released` for a minted key) when no leave ran first, or one ran and failed; the warning is
`tailnetWarning` in its result. `ps` (unless `--no-prune`) also closes every open join of the
profile whose runtime the ledger has as released or gone (`runtimes.close_ended_joins`: ones an
older version, or a keep-alive, left open; `runtime_released` or `runtime_gone` by the ledger's
end), and a `down` answered "already gone" closes that runtime's own; the warning lands on the `ps`
`gone` item of that runtime, else in `ps`'s top-level `tailnetWarnings`, or on the `down` row.

`down NAME --forget` writes `runtime.gone` with `verified: false`, `forgotten: true` (`verified:
true`, note "proxy answered 404", no warning and `verifiedGone: true` in its row when its proxy
answered 404/410: that is proof); it is refused for an endpoint with neither a session nor a
`runtime.create` in the profile (`session_not_found`), while the listing names it by endpoint, the
session's URL or the recorded `runtimeId` (`still_listed`), and while its proxy answers
(`still_answers`). `ps` leaves a runtime whose owner is alive to that owner: a running keep-alive
supervisor of that very runtime (each records the endpoint it was started for, and stops with
`session_replaced` once its NAME names another one), or the unfinished measurement on this host
whose process (pid and start time) recorded the runtime's `runtime.create` (`run`, `lifetime`), at
most 170 h after its `measure.start`; `ps --no-prune` writes nothing at all. A release whose retry
is answered 404 after a 5xx or a lost reply records `runtime.release`: the first request took
effect. After only 429s (refused unprocessed; the public backend's retries wait for its Retry-After,
at most 120 s) that 404 is as unproven as a first one: `runtime.gone` once two signals agree.
`keepalive.stop` carries the reason the supervisor stopped, the same as `stopReason` in its state
file (`keepalive.py` defines them): `max_hours`, `requested` (a plain `stop`, a SIGTERM),
`session_removed`, `session_replaced`, `runtime_gone`, `runtime_released` (`down`),
`measurement_finished`, `too_many_failures`, `ping_unsupported`, `start_failed`; `dead` /
`terminated` when `stop` found it dead or had to stop it and was given no reason.

The supervisor records it on its way out; `stop` records it for one that was dead or had to be
stopped, with `method` (`stopMethod` in the state file) saying which. Lines and files from before
this spelling ("runtime released", "session replaced") read as the same reasons. Each supervisor's
state file also has its `deadlineAt` (its start plus `--max-hours`); `keepalive resume` runs it
until then, not for a fresh `--max-hours`. A measurement's supervisor (`experiment` in its state
file) is resumed only while that measurement's own process still runs (its open `measure.start`,
written on this host, by a pid whose start time still matches): otherwise its row is `skipped:
measurement_gone` with a hint to release the runtime with `down`, since nothing would ever release
it and the keep-alive would keep it billing until the experiment's deadline.

`<profile>/activity/<endpoint>` holds the last activity gc_profile saw there
and its source (`2026-12-09T10:00:00Z kernel`; a file from before round 18
holds the time alone, read with no source): `kernel` for an `exec`, `sh` or
exec keep-alive cycle (every `ACTIVITY_BEAT` while a cell runs), `ssh` for
`gc_profile ssh`, `proxy` for the ssh-config ProxyCommand. `up` and `ps` show
it as `lastActivityAt` and `lastActivitySource` (`lastKernelActivityAt` is
the deprecated name, the same value) and count `expectedReclaimAt` from it.
What is measured: a runtime that got only short SSH commands (connect, run,
disconnect, every 20 min) was never reclaimed idle, so a connection through
Colab's proxy counts. What is not: whether an open connection with nothing on
it counts. So an SSH session is noted as it starts and as it ends, not in
between: the bridge is the official CLI's code in a child process (gc_profile
does not see its bytes), and with ssh-config's `ServerAliveInterval 30` bytes
flow every 30 s anyway, so a byte count could not tell idle from busy. A
session that never connected takes its start note back (only if nothing else
noted activity since: the start note ends with a nonce, `... ssh 1f2e3d4c`,
so another session's note in the same second is never taken for it; the
check and the take-back run under `<profile>/activity/.lock`, which every
note is written under too, so a note made in between is never undone) and notes nothing at its end: `colab ssh` exits with
ssh's 255, the bridge (`ssh --proxy-mode`) with 1 (handshake failed) or 2 (no
key or session), or the call was refused before the official CLI ran. A
session ended by a signal (ssh ends its ProxyCommand with SIGHUP: 130 here)
did connect.

- `runtime.assigning` is written before every assign request, so a process killed between the POST
  and its `runtime.create` still leaves the nbh. The assigning process closes it with
  `create_failed` only when nothing can land: the request never reached the POST (`posted: false`),
  its only allocating request was answered with a refusal (a 4xx but 408/409, a throttle, a finished
  public-API operation's error: the API's `assign_refused`, which alone decides). A refusal after an
  earlier POST of unknown outcome under the same nbh (a 502, a network error) settles nothing, since
  that one may still land. A network error, a 5xx or an interruption leaves it open
  (`error.details.assignOutcome: "unknown"`). `ps`, `down --all` and `up NAME` (for that name) ask
  Colab for an open intent once its process is gone (or 30 minutes passed): a runtime that landed is
  recorded as created (managed, released by `down --all`, taken over by a retried `up NAME`); an
  empty one is closed as `create_failed` / `abandoned` only once the intent is 15 minutes old
  (`ASSIGN_GRACE`), since Colab may still complete it.

  Each intent is asked about through the backend that made it. One that cannot be asked about is
  closed as `abandoned` (with `cause`) past `ASSIGN_GRACE` when that backend answers 400/403/404,
  and past 45 minutes (`INTENT_MAX`) whatever the failure, so nothing stays in doubt forever. Sweeps
  fail only over intents whose process has ended (or that are 30 minutes old) and that carry the
  sweep's labels; `pendingAssigns` marks the others `inProgress`.
- `runtime.create` records the `backend` (tunnel when absent: older lines),
  optional `labels` (`up --label`), and `purpose` (`up`, `measure`, `adopt`,
  `colab`, `reconciled`: a session found with no open `runtime.create`, `relisted`: a listed runtime whose
  end the ledger recorded, reopened, ...). Labels are identifiers, stored and shown as given: the
  redaction that scrubs every value under a secret-named key (`token`,
  `password`, ...) does not apply to the keys inside a `labels` map, which
  are the user's names (`--label token=fleet7` stays selectable with
  `down --all --label token=fleet7`). Their values are still scrubbed by
  pattern, and `up` refuses a label value that looks like a credential, so
  what is stored is what was given. The assign budget counts each nbh once from its intent on
  (so an assign of unknown outcome counts), and ignores adoptions, records
  of a runtime found later (`purpose: reconciled` or `relisted`, or `assignedAt: null`)
  and failures that never reached the POST.
- `tailscale.join` records the socket tailscaled listens on (and the key's
  `minter`, `api` or `oauth`, and its `tags`); the leave logs out through that
  socket. `tailscale.leave` is written only when the node logged out, or its
  key was a minted ephemeral one; a node joined with an `--authkey-file` key
  that could not log out stays open (until its runtime ends:
  `runtime_ended_node_unverified`). Its `note` says which, and when it did
  not log out, its `reason` (`tailscaled_gone`, `socket_missing`,
  `logout_failed`, `logout_timeout`, or the exec's own error reason) and
  `attempts` (each one's error or guest result: socket, whether it exists,
  how many tailscaled run, the logout's exit code and output tails,
  redacted) say why. `down` stops the keep-alive and waits until its process
  has exited before the leave runs anything on the kernel, tries the leave
  once more after a failure (interrupting the kernel first if it was busy;
  not after a Ctrl-C, `interrupted`, nor once it found the runtime gone or
  tailscaled missing), and returns the same account in its row (`tailscale`).
  A Ctrl-C during the leave stops the leave only: the release goes ahead
  (billing stops; the safe default), the row says `leaveSkipped:
  "interrupted"`, and `down` exits as the release does. A runtime `down`
  releases without a local session (lost, or a torn file; `down --all` finds
  it through the ledger) gets the same: its supervisor is found by the name
  in its `runtime.create` and stopped if it is bound to this very endpoint
  (never a later runtime's that took the name), and the leave runs through
  the listing's proxy URL and token for that endpoint
  (`kernel.execute_direct`, `"via": "listing"` in the row's `tailscale`).
  `ps` and `up` follow the same rule when they prune a runtime confirmed
  gone: NAME's supervisor is stopped only when it is bound to that endpoint
  (or records none while NAME still names it), so a prune of an old
  runtime never stops the supervisor of the one `up` put under the name
  since (`runtimes.stop_bound_supervisor`). A session Colab no longer lists
  whose endpoint's latest ledger line is a `runtime.release` or
  `runtime.gone` (no later `runtime.create`) is pruned by `ps` without
  asking Colab, live owner or not, and its bound supervisor stopped
  (`runtime_released` / `runtime_gone`): the ledger is the authority for
  "gc_profile released it", and the proxy is not (it can answer for a
  minute or more after an unassign). Such a session is one an older
  process left (a release from before round 14, whose sessions.json
  removal the store never takes).
  `tailscale.join` also records `networking` (`tun` or `userspace`) and,
  after `up --tun`, `tunRequested` and `tunFallback` (why TUN was not used).
- A failed compaction (Windows refusing the replace while a reader holds the
  file, a lock timeout) never fails the `record()` that triggered it: the
  line is written, and the next record tries again - without archiving any
  line twice. The lines to move are first written whole to
  `ledger.archive.pending.jsonl`, then the live file is replaced without
  them, then they are appended to the archive (not those it already ends
  with, all or some of them; a torn last line an append cut short left is
  cut back to the last newline first, so nothing joins it) and the pending
  file is removed. A pending file whose lines are
  still in the live file is from a compaction whose replace failed: the next
  one merges it and moves those lines once; one whose lines are gone from it
  only lacked the append, which comes first. Lines are matched as parsed
  objects, not as text: an older version wrote its pending lines without
  `\uXXXX` escapes.
- Lines are written ASCII-only (`\uXXXX` escapes; every `.jsonl` gc_profile
  appends to) and read from bytes, line by line, each decoded on its own: a
  torn line, even one an older version wrote and a crash cut inside a
  multi-byte character, is skipped, never the history around it. Every
  append (`fsutil.append_jsonl`, under the file's lock) first ends a file
  whose last byte is not a newline with one, so the next record never joins
  a torn line (until round 16 it did, and was lost with it).
- The ledger is per host. Past 4 MiB, closed items older than seven days move
  to `ledger.archive.jsonl` (append-only too); open items and recent lines
  (the budget window) stay. `usage.jsonl` rolls over to
  `usage-<stamp>.jsonl` at the same size. The live ledger is parsed once per
  change of the file, not on every lookup.

## Keep-alive supervisors and job objects

A supervisor is a detached, windowless process (`spawn.spawn_detached`): pythonw.exe with
`CREATE_NO_WINDOW` and a new process group on Windows, a new session elsewhere. On POSIX a new
session (setsid) outlives an SSH logout where systemd-logind keeps a session's processes
(`KillUserProcesses=no`: what distributions set; systemd's own compiled default is `yes`). With
lingering on (`loginctl show-user $USER -p Linger`: the user's manager runs with no session at all)
and `systemd-run` on PATH, the supervisor is a transient service of the user's manager instead
(`systemd-run --user --unit=gc-ka-PROFILE-NAME-TOKEN --collect`, `spawn: systemd_service`): it
outlives every logout, `KillUserProcesses=yes` included. Its output is appended to its log
(`StandardOutput=append:`), it runs in the profile's directory, and its environment, the spawn
allowlist, is passed by name (`--setenv=NAME`, the value from systemd-run's own environment), never
on a command line. Without lingering the user manager stops at the last logout, and a service with
it, so a new session is used; with `KillUserProcesses=yes` and no lingering nothing outlives a
logout, and `doctor` warns on Linux with systemd while lingering is off.

A `systemd-run` that fails started nothing: a new session then (`detached`, with why in its log);
one that does not answer within 30 s may have started it, so nothing is started a second time. On
both paths success is the supervisor's own record (`pidFrom: supervisor`, then `codeLoaded`, waited
for 30 s), not systemd-run's exit or a wall clock: a supervisor that exits first is
`keepalive_start_failed` (exit 1), its record left `stopped` with `stopReason: start_failed`, so one
that still comes up finds it not its own and exits. A new session's exit is seen through its handle,
a service's through `systemctl --user show -p ActiveState,Result,ExecMainStatus,LoadState UNIT`:
`inactive`, `failed` or a unit no longer loaded (`--collect` unloads it once it ends) has exited; a
systemd-run that timed out counts the unit only once it has been seen up. One still silent after 30
s, its unit still `active` or `activating`, is a `still starting` warning, its record left
`starting` with the unit's name (`unit`): a service has no pid of its own to watch, so `status`
reads it live while that unit is active or activating (and `dead` once it is not), a parallel
`start` or `resume` leaves it alone, and `doctor` does not call it dead. `stop` waits for that unit
as for a pid, and when the supervisor does not exit runs `systemctl --user stop --no-block UNIT`
(and keeps waiting for the unit); a `starting` record whose `start` has returned (its `spawn`
written) is closed in the ledger by `stop` itself (`method: dead` or `terminated`), not left to that
start.

`DBUS_SESSION_BUS_ADDRESS` and `XDG_RUNTIME_DIR` pass the spawn allowlist for `systemd-run --user`
and `loginctl`. Verified only against stand-ins (`tests/test_round13.py`: `systemd-run` and
`loginctl` scripts on PATH, linger yes/no/unknown, an early and a late `systemd-run` failure, a
supervisor that exits or stays silent; `tests/test_round17.py`: a `systemd-run` that keeps a state
file per unit and a `systemctl` that answers `show` and `stop` from it, a service that exits before
it records itself, a slow one, and `stop`): the commands, their arguments and the decisions. Not
verified on a real systemd here: that it takes a bare `--setenv=NAME` and `StandardOutput=append:`
(an older systemd that does not fails systemd-run, and the supervisor starts in a new session), what
a real `systemctl --user show` prints for a unit that `--collect` has unloaded (read as ended:
`LoadState=not-found` or `ActiveState=inactive`; `tests/test_round18.py` maps a fixture of that
output, exit 0, `LoadState=not-found`, `ActiveState=inactive`, `Result=success`, `ExecMainStatus=0`,
reconstructed from systemd's documented behaviour and not captured on a live lingering host: still
unverified there), and that a real service's supervisor survives a logout with lingering. On Windows
it must also leave the job object of whatever started it: terminals, agents' sandboxes, CI runners
and Task Scheduler run their processes in jobs, often with kill-on-close.
`CREATE_BREAKAWAY_FROM_JOB` alone is not enough: a job without `JOB_OBJECT_LIMIT_BREAKAWAY_OK`
refuses it, and in nested jobs it fails silently (CreateProcess succeeds, and the child leaves only
the inner jobs that allow breakaway; measured here: a launcher run through a venv's python.exe, a
trampoline, inside a kill-on-close job without breakaway got a child that "broke away" and was still
in that job).

So the child is created suspended with the flag and resumed only when it is then in no job at all
(`detached` when the caller is in none, `breakaway`). Otherwise it is stopped before it ran, and WMI
(`Win32_Process.Create`, through `powershell.exe` with a hidden window) creates it instead (`wmi`):
WMI's provider host starts it, outside every job of the caller (measured: in a job of WMI's with
`BREAKAWAY_OK | SILENT_BREAKAWAY_OK` and no kill-on-close). A WMI-created process gets the user's
default environment, so a bootstrap (`python -P -m gcprofile.spawn FILE LOG`) reads the caller's
argv, environment and log path from a handoff file, deletes it, and starts the supervisor, waiting
for it (the supervisor records its own pid, as it does behind a venv trampoline). The handoff file
lives in `<profile>/spawn/` (never the keep-alive directory, whose `*.json` are the state records),
DPAPI-sealed on Windows (bound to its file name; 0600 elsewhere), and holds only an allowlisted
environment, which every spawn path passes: `GC_PROFILE*`, `COLAB_CLI_*`, `PATH`, the Windows system
and profile variables (`SYSTEMROOT`, `WINDIR`, `TEMP`/`TMP`, `USERPROFILE`/`HOME`,
`APPDATA`/`LOCALAPPDATA`, ...), proxy and certificate variables (`REQUESTS_CA_BUNDLE`,
`SSL_CERT_FILE`/`_DIR`, `CURL_CA_BUNDLE`, `WEBSOCKET_CLIENT_CA_BUNDLE` for the kernel's websocket,
`NIX_SSL_CERT_FILE`), `PYTHONPATH`/`PYTHONHOME`/`PYTHONNOUSERSITE`/
`PYTHONUTF8`/`PYTHONIOENCODING`/`PYTHONSAFEPATH` and `GOOGLE_CLOUD_QUOTA_PROJECT`
(`spawn.ENV_NAMES`): never another tool's token or key. It is the same policy as
`upstream.profile_env`'s: whatever that scrubs (`GOOGLE_APPLICATION_CREDENTIALS`, `CLOUDSDK_CONFIG`,
`PYTHON_KEYRING_BACKEND`, `KEYRING_PROPERTY_*`, `COLAB_CLI_PUBLIC_API`, `GC_PROFILE_DIR`) is never
passed on either (`upstream.scrubbed`); the official CLI gets its profile's own values from
`profile_env`.

`keepalive.start` sweeps handoffs older than five minutes (and the plaintext `.spawn-*.json` earlier
versions left beside the log), and the bootstrap writes its own failure to the log, and before
starting the supervisor a line with its pid, whether it is in a job (`IsProcessInJob`) and that
job's limit flags (`QueryInformationJobObject`: `KILL_ON_JOB_CLOSE`, `BREAKAWAY_OK`, ...).
`keepalive status` reads only `NAME.json` records with a `state` (one that does not parse is listed
as `unknown`, with its error). Only when WMI fails too does it stay in the caller's job (`in_job`,
with a warning on stderr and in the answer's `spawnWarning`). The state file and `keepalive.start`
record which (`spawn`); `keepalive status` shows it (`SPAWN`), `resume.log` logs it with any warning
per supervisor, and `doctor` warns about a live supervisor left `in_job`. Two Windows policies make
the WMI path fail, and so leave a supervisor `in_job` when its starter runs in a job without
breakaway: PowerShell in Constrained Language Mode (WDAC/AppLocker; `New-CimInstance -ClientOnly`
and `Invoke-CimMethod` are refused), and Defender's attack surface reduction rule "Block process
creations originating from PSExec and WMI commands" (d1e49aac-8f56-4280-b9ba-993a6d77406c) in block
mode, which refuses `Win32_Process.Create`.

Either way the warning names the error. Start the supervisor from a process in no job (a plain
terminal, a logon task with "Run only when user is logged on"), or have the policy's owner exempt
it.

`start` checks and claims the record in one step under its lock: a record that is `starting` or
`running` (and alive) is left as it is, so a parallel `start` or `resume` gets it back unchanged
(`changed: false`); otherwise it writes a `starting` record with a fresh spawn token and its own
pid, and lets the lock go for the spawn itself (up to a minute through WMI), so `status` and `stop`
are never held up by it. `status` reads `starting` as live while that `start` (or what it spawned,
or its systemd unit) runs, and as `dead` once it is gone. After the spawn `start` merges the spawned
pid in as `launcherPid` (and as `pid`, state `running`, until the supervisor has recorded itself),
only while the record still carries its token. The supervisor gets the token (`--spawn-token`) and
records itself (`record_self`, `pidFrom: supervisor`, state `running`; `start` waits for that up to
30 s on every path: for a detached, breakaway or in-job child its exit is seen through its handle,
for WMI through its bootstrap, which waits for the supervisor, for a systemd service through its
unit; and then for the supervisor's `codeLoaded: true`, which it writes once `load_cycle_code()` has
run (it records itself with `codeLoaded: false`; a record without the field, from a stand-in or an
older supervisor, is ready at once); one that ends first, or stops its own record because it could
not load its code (`start_failed`, seen while `start` waits), is `keepalive_start_failed`; one still
silent is not (until round 16 it was, and a cold Windows start, compiling under Defender, failed a
supervisor that would have run): `start` answers with a `still starting` warning (`spawnWarning`),
leaves the record `starting` with the spawned pid, which `status` reads as live while that process
runs, and the supervisor turns it `running` when it records itself; it does that first, before it
loads anything heavy: `colab`, `compat` and the official CLI's modules come after, through
`keepalive.load_cycle_code()`, which imports every gc_profile module and `CYCLE_IMPORTS`, every
third-party module a cycle imports inside a function (a test checks that list against the source),
so a running supervisor keeps the code it started with after a pull; one it cannot load stops it,
`stopReason: start_failed`, which is in `FAILED_STOPS` with `too_many_failures`: `ps`
(`keepaliveStopped`), `doctor` and `resume` treat it as one that gave up. The eager import is best
effort: a third-party package may still import a submodule of its own lazily, on first use, from
whatever is installed then, so after a pull and its sync the running supervisors are to be
restarted, `keepalive stop` then `start`; nothing snapshots the venv) under the same lock only when
the record is `starting` or `running`, carries its token, has no stop file waiting, and names no
other live supervisor; otherwise it exits before its first cycle without writing anything.

It checks that again before every cycle (a record stopped, or taken by a later start or supervisor,
ends it silently). `stop` decides under the lock too: a `starting` or `running` record always gets
its stop file, so a supervisor still being spawned finds it (or the `stopped` record `stop` then
writes, `stopMethod: while_starting`; its answer says `exited: null`, `method: "while_starting"`)
and never runs; `start` then closes its own `keepalive.start` in the ledger with that stop. `start`
writes its `keepalive.start` under the record's lock, in the same step as the record's `spawn`: the
supervisor (and `stop`) write the `stopped` record under that lock before their `keepalive.stop`, so
a stop after it comes after it in the ledger, and a record already stopped by then (the supervisor
ran, and ended, before `start` got the lock back) gets a closing `keepalive.stop` from `start` right
after it (at worst a second stop line, never an open start). Until round 18 the line was written
after the lock, and a supervisor that stopped in between left a `keepalive.start` open for good. A
record a later start took is that start's: the earlier start writes nothing (its supervisor never
runs), since a stop line would close the later start's `keepalive.start`, which has the same key.

`stop` re-reads the record while it waits and ends the supervisor's own pid (with its launcher only
while the supervisor has not recorded itself), and says `exited` only once that process is gone. It
ends a process only when the pid still has the recorded start time, checked on the handle that ends
it. One whose start time was not recorded is left running and named in `skipped` (`stopMethod:
skipped`). The `stopped` record makes a supervisor behind it exit by itself. A
record that does not parse is `unknown`: `stop` leaves a stop file for any supervisor that may still
run (`exited: null`), sets the record aside (`NAME.json.damaged-STAMP-ID`, a unique name: two in one
second never overwrite each other; removed after 30 days) for a `stopped` one and records the stop,
so `down` still releases the runtime; `start` refuses (`keepalive_record_unreadable`) until it is
stopped; `ps`/`doctor` and profile `remove`/`rename` count it as possibly live.

`tests/test_round10.py` checks the job-object paths hermetically: a launcher
in a fresh kill-on-close job starts a stand-in (a sleeping pythonw, not a
supervisor) through the real spawn path, the job is closed, and the
stand-in must still run, windowless; the fallback that stayed in the job
dies with it. The launcher refuses WMI as the test process does, so the
case without `BREAKAWAY_OK` (which can only leave through WMI) runs only
with `GC_PROFILE_TEST_WMI=1`: a process WMI creates is outside every job of
the tests. Without it that case is skipped, and so is the `BREAKAWAY_OK`
case when an outer job of the machine refuses breakaway.

A cycle while no copy of the sessions parses (neither `sessions.json` nor
`sessions.gc.json`) still sends the no-op: through the listing's proxy URL and token for the endpoint
the supervisor is bound to (`kernel.execute_direct`, on the kernel the
runtime already runs, kept out of its history). It is a good cycle when that
runs; when the listing cannot give a URL and token, or the no-op fails, the
cycle is unknown (retried after 10 min, not counted towards giving up), as
before. Which kernel: the runtime's Jupyter API (`/api/kernels`) has three
answers, a kernel (used), none (a list that is empty: connecting starts
one, which then is the runtime's kernel, found and reused by the next
call), and unknown (a timeout, an error status, anything but a JSON list):
then nothing runs (`kernel_unknown`), since connecting without a kernel id
starts a new kernel that nothing deletes, one more every cycle. The
tailnet leave of a runtime without a session goes the same way. A session's proxy token whose expiry is unknown (the public
backend's, or a listing that gave none) is refreshed from the listing like
one about to expire, and when that refresh fails it is still tried, as a
token that has not expired yet is; a refreshed token without an expiry
never carries an older or past one forward.

## Security inside a runtime

**Observed** from inside a runtime (and from a QEMU guest on it):

- Colab's Jupyter server answers **without a token** at the container's own
  address: `GET http://172.28.0.12:9000/api/kernels` (and `:8080`) is 200.
  Any process that can open a TCP connection there can start a kernel and
  run code as root. The runtime proxy token only guards the way in from
  outside.
- A nested guest on QEMU user networking (slirp) reaches that address, and
  the runtime's loopback through `10.0.2.2`: Colab's own services (2222,
  8022, 3453) and anything listening on `localhost`, such as tailscaled's
  proxy when `tailscale up --proxy` runs it (it is off by default for this
  reason: it would hand the guest the tailnet as this node).
- Colab's SSH bridge rewrites `/root/.ssh/authorized_keys` when a session
  connects; keys other tools put there are lost (README: Runtimes).

So treat a runtime as one trust domain. To run untrusted code or guests on
it, isolate their network: e.g. slirp4netns with `--disable-host-loopback`
in a network namespace of their own, plus nftables rules there that drop
traffic to the container's address and to private ranges (this is what the
vps-setup consumer does). `probe.py`'s fleet section records whether the
Jupyter API answers unauthenticated (`jupyterUnauthenticated`).

**cgroups:** processes started through the kernel (`exec`, `sh`, and
everything they or tailscaled spawn, Tailscale SSH sessions included) sit
in cgroup `/../../jupyter-children`, outside the container's cgroup
namespace, and cannot be moved into it (`nsdelegate`); processes of Colab's
own sshd (`gc_profile ssh`) sit at `/colab.scope` inside it. Anything that
manages cgroups (Incus, LXC, systemd) should be started from an `ssh`
session.

## Tailscale on a runtime (fleet workers)

tailscaled runs with userspace networking (there is no TUN device) and in-memory state. `tailscale
up --tun` tries a TUN device first: it makes `/dev/net/tun` with `mknod` when missing (the runtime
has `CAP_MKNOD`), starts tailscaled with `--tun=tailscale0`, and when the daemon exits or never
opens its socket, starts it with userspace networking instead and records why (`tunFallback`, with
the daemon's last log line; `networking` says which mode runs, in the answer and in
`tailscale.join`). **Measured on Colab: TUN fails, and it falls back cleanly.** `tailscale up --tun`
on a runtime ends in `CreateTUN("tailscale0"): operation not permitted`: the runtime has no
`CAP_NET_ADMIN` over its network namespace. `mknod c 10 200` works and the device opens, but
`TUNSETIFF` needs `NET_ADMIN`, and `ip link add` in that namespace is `EPERM`. The fallback ran as
designed: `networking: "userspace"`, `tunFallback` holding that error, and the warning line.

A TUN does work one level down, where the caller owns the namespace or the kernel: in a user and
network namespace it creates (`unshare --map-auto --map-root-user -n`, then `ip tuntap add` as that
namespace's root, with `slirp4netns` or `pasta` for its egress), or in a guest kernel (UML, or a
podvm). vps-setup's temporary machines run tailscaled with a real TUN that way. gc_profile has no
command for it: run tailscaled inside such a namespace or guest yourself (with its own `--socket`
and `--statedir`), and leave `up --tun` to the runtime's userspace fallback. Tailnet peers reach the
runtime: Tailscale SSH, and any port something on the runtime listens on. The runtime's own outbound
connections to tailnet addresses, though, do not go through the kernel's network stack, so they need
`tailscale up --proxy` (SOCKS5 and HTTP on `localhost:PORT`, 1055 by default) and a client that uses
that proxy: `ALL_PROXY` / `HTTP_PROXY` for clients that honour them, `curl --proxy socks5h://...`,
or ssh's `ProxyCommand`. A plain socket to a tailnet address fails: the runtime's kernel has no
route there.

Keys are minted per runtime, single-use, ephemeral, pre-authorized and
tagged: with an API access token (`tskey-api-...`, basic auth), or with an
OAuth client secret (`tskey-client-...`), exchanged first at
`https://api.tailscale.com/api/v2/oauth/token` (`client_credentials`, with the
client id embedded in the secret) for a short-lived access token that mints
the key as a bearer token. Keys minted through an OAuth client must carry
tags, so `--tag` is required for minting; `up` also advertises them
(`--advertise-tags`). Neither the secret, the access token nor the key is
logged, recorded or printed, and the key reaches the runtime only as a staged
file that the guest deletes right after `tailscale up`.

A leave (`tailscale down NAME`, or `down` before it releases a joined
runtime) writes one `tailscale.leave` record, the same for both
(`tailscale.settle_leave`): `hostname`, `ok`, `note` (`left (tailscale
down)`, `left (before release)`, or why it did not log out), `attempts`
(each try's cause: an error, with its hint, its exit code when not 1
(`exitCode`: 130 for a Ctrl-C) and its `details` (of the partial output
only its `tail`, the last 300 characters of `stdout` and of `stderr`, never
the up to 256 KiB of each an exec keeps; `interrupted`, and from a
`runtime_gone` the one-time `tailnetWarning`: `tailscale._error_dict`), or
the guest's result; an interrupt of a busy kernel that found the runtime
gone keeps the try's own error, `kernel_busy`, and adds its own as
`interruptError`, the try's `reason` then `runtime_gone`), `socket` and
`daemons` (from the last try's guest result, also on success; the
join's socket when there is none), `reason` (only when it did not log out:
`tailscaled_gone`, `socket_missing`, `logout_failed`, `logout_timeout`,
`no_result`, or an error's reason) and `via: "listing"` (through the
listing's proxy, no local session). It is written when the node left, or
when its key was a minted ephemeral one (the leave stops tailscaled either
way, and the tailnet drops such a node once it is offline); a node with an
`--authkey-file` key that did not log out stays open in `ledger --open`
while its runtime runs. A runtime that ends without a leave (reclaimed, `down
--forget`, or released with no leave run, or a failed one) closes the join
(`ok: false`, `reason: runtime_gone`, or `runtime_released` after a release,
for a minted key; `runtime_ended_node_unverified` for any other, with one
warning, `tailnetWarning` in the JSON (for one a keep-alive or a
pass-through found gone: in the next `ps`'s `tailnetWarnings`), to remove
the node in the admin console if its key was not ephemeral); `ps` closes any such join an older
version left open. A leave whose exec finds the runtime gone (or whose
interrupt of a busy kernel does: `kernel.interrupt` raises `runtime_gone`
rather than swallow it, and is not deferred, as `down` has an answer) found
it through `kernel._forget_gone`, which closed the join then (and recorded
`runtime.gone`: `down` still unassigns and verifies it, for 5 s, but
`release_tracked(..., already_gone=True)` writes no second end record, and
takes that leave's two signals as the proof: `verifiedGone: true`,
`alreadyGone: true`, and a brief check that does not agree, or a failed
unassign, is a `warning`, never `release_unverified`, unless that check
still finds it listed: then the leave's verdict was wrong, and it is
`release_unverified`, reopened in the ledger as `purpose: relisted`): its
warning is in the `runtime_gone` error's `details` that `tailscale down`
answers, and on `down`'s row (`tailnetWarning`, also in its `tailscale`).
`tailscale down` answers a failed leave's error as it was raised: its exit
code (130 for a Ctrl-C) and details, with the last 4 KiB
(`tailscale.LEAVE_ERROR_TAIL`) of stdout and of stderr as `details.tail`
(the try itself, which the ledger and `down`'s JSON keep, keeps 300
characters of each, once: in its `error.details.tail`); before it raises,
the join is settled as for any other failed leave (`settle_leave`: a minted
key's join closes with its `tailscale.leave` record).

Traffic over the tailnet (SSH or otherwise) is not activity (measured): a
worker reached only over the tailnet is reclaimed about 3 h after its last
kernel execution; start it with `up NAME --keepalive` (exec mode).

### Tailnet policy for fleet workers

Before an agent can join runtimes, the tailnet policy file (admin console,
Access controls) needs three things for the tag (here `tag:colab`):

- a `tagOwners` entry: who may apply the tag. A key minted with an API
  access token (`tskey-api-...`) acts as the user who made the token, so that
  user must own the tag (`autogroup:admin` covers admins). An OAuth client
  (`tskey-client-...`) needs the `auth_keys` scope and is given tags when it
  is created; it may mint keys only with tags those tags own, so list the
  client's tag (here `tag:colab-minter`) as an owner, or create the client
  with `tag:colab` itself.
- an `ssh` rule, or Tailscale SSH (`--ssh`, on by default) refuses every
  connection to a tagged node: tagged nodes have no user, so the rule names
  the users who may connect and as which local user (`root` on a runtime).
- an access rule (`grants`, or the older `acls`) that lets those users reach
  the tagged nodes at all; `ssh` rules do not grant network access by
  themselves.

A minimal policy (HuJSON, merge it into yours):

```jsonc
{
  "tagOwners": {
    "tag:colab-minter": ["autogroup:admin"],
    "tag:colab": ["autogroup:admin", "tag:colab-minter"],
    "tag:vps": ["autogroup:admin"]
  },
  "grants": [
    // members' devices may reach the workers on every port (narrow "ip" to e.g. ["tcp:22", "tcp:8080"])
    {"src": ["autogroup:member"], "dst": ["tag:colab"], "ip": ["*"]},
    // a tagged server (a VPS, a CI runner) has no user: it needs a grant of its own
    {"src": ["tag:vps"], "dst": ["tag:colab"], "ip": ["tcp:22"]}
  ],
  "ssh": [
    {"action": "accept", "src": ["autogroup:member"], "dst": ["tag:colab"], "users": ["root"]},
    // and an ssh rule of its own: autogroup:member never matches a tagged node
    {"action": "accept", "src": ["tag:vps"], "dst": ["tag:colab"], "users": ["root"]}
  ]
}
```

A tagged source has no user, so `autogroup:member` (or any user or group)
never matches it: each tagged machine that runs `ssh` to a worker needs its
tag as `src` in both an access rule and an `ssh` rule, as `tag:vps` above
(only `accept`: `check` needs a user to re-authenticate). With `acls`
instead of `grants`, the access rules are
`{"action": "accept", "src": ["autogroup:member"], "dst": ["tag:colab:*"]}`
and `{"action": "accept", "src": ["tag:vps"], "dst": ["tag:colab:22"]}`.
Workers that must reach each other need rules with `tag:colab` as `src`
too. Then: `gc_profile tailscale up NAME --api-key-file FILE --tag tag:colab`.

## Why Python and not PowerShell

`ag_profile` and `cc_profile` are single-file PowerShell, because they launch
desktop apps. Colab's client, its kernel protocol and its SSH bridge are
Python. Reusing them directly gives JSON, keep-alive and measurements without
parsing another CLI's text, and the same code runs on Windows and Linux. The
launchers keep the ToolKit conventions: exit codes 0/1/2, one JSON object with
`--json`, a profiles file next to a `.d` data directory, validation before
every write, and backups.
