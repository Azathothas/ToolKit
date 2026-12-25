# `gc_profile`

Google Colab from the command line as isolated profiles, one per Google
account: sign-in, compute units, CPU, GPU and TPU runtimes, shell/SSH,
keep-alive, and a measurement harness. It is built for humans and AI agents:
every command can print exactly one JSON object.

⚠ Built for development runtimes on a consumer Colab subscription (Pro). A GPU
or TPU (`up NAME --gpu T4`, `--tpu V5E1`) costs 2 to 4 CU an hour against a CPU
runtime's 0.08: see [GPU and TPU runtimes](#gpu-and-tpu-runtimes).

---

## Why

The official [`colab` CLI](https://github.com/googlecolab/google-colab-cli) keeps
**one** OAuth token in **one** global keyring slot and one `~/.config/colab-cli`.
Signing in a second Google account overwrites the first, and their sessions mix.
It prints text only, has no compute-unit history and no keep-alive, and says it
does not support Windows.

`gc_profile` wraps it, pinned to `google-colab-cli==0.8.1`:

| per profile | where |
| --- | --- |
| Google grant (refresh token), sealed with DPAPI on Windows, mode 0600 elsewhere | `~/.gc_profiles.d/profiles/NAME/secrets/` |
| the official CLI's whole `~` (sessions, settings, history, log) | `~/.gc_profiles.d/profiles/NAME/home/` |
| SSH key (ed25519, made on first use) and known hosts | `.../home/.ssh/` |
| keep-alive supervisors and their logs | `.../keepalive/` |

| shared | where |
| --- | --- |
| profiles file (names, aliases, emails) | `~/.gc_profiles.json` (`GC_PROFILES_CONFIG` overrides) |
| ledger of everything created and released (per host; see [Ledger](#the-ledger-is-per-host)) | `~/.gc_profiles.d/ledger.jsonl` |
| compute-unit readings | `~/.gc_profiles.d/usage.jsonl` |
| measurement runs | `~/.gc_profiles.d/measurements/` |

⭐ **The real `~/.config/colab-cli` and the Windows Credential Manager are never
touched.** The official CLI runs with `USERPROFILE`/`HOME` pointed at the
profile's home and `PYTHON_KEYRING_BACKEND` pointed at the profile's sealed
secrets.

---

## Install

Needs [uv](https://docs.astral.sh/uv/). Everything else (CPython 3.13, the
official CLI and its dependencies) comes from `uv.lock`, frozen.

```powershell
git clone https://github.com/Azathothas/ToolKit
cd ToolKit/scripts/gc_profile
.\gc_profile.ps1 version     # PowerShell; first run builds .venv
```

```bash
./gc_profile version          # Linux, macOS, WSL, Git Bash
```

`gc_profile.cmd` does the same for cmd.exe. Under Git Bash the launcher turns
MSYS's path conversion off, so runtime paths (`sh dev -- ls /content/x`) arrive
as typed; gc_profile converts its own local-path arguments instead (`put`/`get`
LOCAL, `exec -f`, `--config`, `--source`, `--out`, `--markdown`,
`--authkey-file`, `--api-key-file`, `measure summarize` directories) from MSYS
form (`/c/Users/user/x`, `/tmp/x`, a `~` the shell expanded) to Windows form.

To put it on `PATH`, link to the launcher (the default: it keeps running this
checkout, as locked in `uv.lock`, and follows a `git pull`):

```bash
ln -s ~/src/ToolKit/scripts/gc_profile/gc_profile ~/.local/bin/gc_profile   # the sh launcher follows the link to the checkout
```

```powershell
# PowerShell: in your $PROFILE, the .ps1 launcher itself (pipeline input, UTF-8, arguments as typed)
Set-Alias gc_profile C:\path\to\ToolKit\scripts\gc_profile\gc_profile.ps1
# cmd.exe: a shim in any directory on PATH (no `call`: it would double every ^ inside quotes)
Set-Content -Encoding ascii $HOME\bin\gc_profile.cmd '@"C:\path\to\ToolKit\scripts\gc_profile\gc_profile.cmd" %*'
```

PowerShell finds a `.cmd` shim too, but runs it through cmd.exe, which
splits an argument at `&` or `|` outside its quotes, drops `"`, expands
`%VAR%` and eats `^`: in PowerShell use the alias (or a function,
`function gc_profile { & C:\path\to\ToolKit\scripts\gc_profile\gc_profile.ps1 @args }`).
The same holds for `gc_profile.cmd` itself, wherever it is called from: it
is a batch file, so cmd.exe's rules apply to its arguments (quote an
argument holding `&`, `|`, `<`, `>` or `^`, and write `%` as `%%` in a batch
file); code with such characters is easiest as a file (`exec dev -f x.py`).
The cmd.exe shim on PATH above is one more batch file in front of it, so it
adds one more cmd.exe parse: an `&` or `|` escaped with `^` at the prompt
reaches the shim's own line unescaped and splits it there. Through the shim,
quote such an argument (`"a&b"`) or use `-f FILE`.

`uv tool install` makes an installed copy instead, but resolves the
dependencies afresh and ignores `uv.lock`. To install exactly the locked
versions, export them as constraints first (checked against uv 0.12; `--from`
is accepted though `uv tool install --help` no longer lists it):

```powershell
uv export --frozen --no-hashes --no-emit-project --no-dev --project C:\path\to\ToolKit\scripts\gc_profile -o $env:TEMP\gc_profile-lock.txt
uv tool install --python 3.13 --from C:\path\to\ToolKit\scripts\gc_profile gc-profile -c $env:TEMP\gc_profile-lock.txt
```

```bash
uv export --frozen --no-hashes --no-emit-project --no-dev --project ~/src/ToolKit/scripts/gc_profile -o /tmp/gc_profile-lock.txt
uv tool install --python 3.13 --from ~/src/ToolKit/scripts/gc_profile gc-profile -c /tmp/gc_profile-lock.txt
```

An installed copy does not follow later changes to the checkout: repeat both
steps with `--force` after a pull.

A checkout shared between Windows and WSL keeps a separate environment per OS
(`.venv` and `.venv-linux`).

---

## Quick start

```bash
gc_profile import-ag acct1-pro --default       # name/email/aliases from ag_profile
gc_profile login                             # browser sign-in (loopback)
gc_profile usage --all                       # balance, CU/h, runtimes, hours left
gc_profile up dev --keepalive 20             # CPU runtime + keep-alive every 20 min
gc_profile sh dev -- 'nproc; free -g'        # shell command through the kernel
gc_profile ssh dev                           # interactive shell (official Colab SSH)
gc_profile ps                                # what is running, how old
gc_profile down dev                          # release it (verified gone)
gc_profile ledger --open                     # anything created and never released
```

Add `--json` to any command for machine output, `-p NAME` to pick a profile
(name, alias or email), `-q` to silence progress on stderr. Global options
work before or after the command.

⚠ **PowerShell removes a bare `--`** before a script sees it. Quote it, `.\gc_profile.ps1 sh dev
'--' ls -la`, or put the whole command in one quoted argument: `.\gc_profile.ps1 sh dev '--' 'ls -la
/content'`. Everything after `--` goes to the runtime untouched, including words like `--json` or
`-p`. `gc_profile.ps1` sets the console and pipe encodings to UTF-8 for the call (and restores
them), passes pipeline input on (`'print(1)' | .\gc_profile.ps1 exec dev -f -`), and `--json` output
is ASCII, so `| ConvertFrom-Json` keeps every character. Run with `-File`, it hands its own
redirected stdin on untouched (`pwsh -File gc_profile.ps1 exec dev --file=- < x.py`).

Arguments reach gc_profile as typed, embedded double quotes and empty ones included
(`.\gc_profile.ps1 exec dev '--' 'print("hi")'`), also under Windows PowerShell 5.1 and pwsh's
Legacy argument passing, which would otherwise drop them, and so does an unquoted comma list (`up
--profiles a,b`), which PowerShell itself turns into an array: the launcher joins it back with
commas (so `a, b`, with a space, arrives as `a,b`). It runs `uv.exe`, never a `uv.cmd`/`uv.bat` shim
when uv.exe is anywhere on `PATH`; with only a shim it refuses an argument holding `"`, `%`, `&`,
`|`, `<`, `>`, `^` or `!`, which cmd.exe would split or rewrite, and so it does when the checkout's
own path holds one (`C:\A&B\`: it reaches the shim as `--project`); see
[internals](docs/internals.md#windows-launcher-note). `gc_profile.cmd` is itself run by cmd.exe and
has the same limits (see the PATH shim above); it runs `uv.exe` alone (from `PATH`, else where uv's
installer puts it) and refuses a `uv.cmd`/`uv.bat` shim (exit 2): run by cmd.exe, a shim would parse
every argument a second time, and an `&` escaped for the first parse (`^^^&`) would split the
command line there and run what follows. Every launcher runs `python -P -m gcprofile`: a module in
the current directory (a planted `filelock.py`) is never imported.

⚠ **Ctrl-C through `gc_profile.cmd` leaves cmd.exe asking `Terminate batch job (Y/N)?`.** gc_profile
itself stops cleanly (exit 130, its JSON says `interrupted`), but the batch file's cmd.exe then waits for
an answer on the console, so a script that cancels with Ctrl-C hangs there. That is cmd.exe's own
behaviour for any batch file. A script that may cancel a call uses `gc_profile.ps1` or the sh launcher,
which return 130.

⚠ **Windows PowerShell 5.1 `-File` rejects a lone `-`** argument before the
script runs (`powershell.exe -File gc_profile.ps1 exec dev -f -` fails with
"value of argument "name" is not valid"). Spell it `--file=-` (or `-f=-`),
which every launcher accepts, or use pwsh, `-Command`, or `gc_profile.cmd`.

---

## Commands

| command | what it does |
| --- | --- |
| `list`, `show [NAME]`, `path [NAME]` | profiles, their accounts and sign-in state, directories |
| `add NAME [--email E] [--alias A,B]` | add a profile; the first becomes the default |
| `set NAME [--email] [--alias] [--remove-alias] [--notes] [--quota-project] [--backend tunnel\|public\|auto] [--max-runtimes N]` | change one; `--max-runtimes` is the runtime cap `up` checks locally (default 3; 0: no local check) |
| `rename OLD NEW`, `remove NAME [--purge] [--revoke]`, `use NAME` | rename (re-seals secrets), remove (purge deletes its data), set default; both refuse while runtimes or keep-alives are live |
| `import-ag [NAMES...] [--from cc] [--default] [--dry-run]` | copy name/email/aliases from `~/.ag_profiles.json` or `~/.cc_profiles.json`; nothing else |
| `login [--paste \| --print-url \| --code CODE] [--no-browser] [--adopt-email]` | sign in; refuses a different account than the profile's email |
| `logout [--revoke]`, `whoami [--all]` | forget (and revoke) the grant; verify it online |
| `usage [--all] [--history] [--raw]` | compute-unit balance and burn rate; each reading is appended to `usage.jsonl` |
| `up [NAME \| --name NAME] [--shape standard\|highmem] [--gpu T4,L4,... \| --tpu V5E1,...] [--keepalive [MIN] [--max-hours H] [--release-at-end]] [--drive-token] [--wait] [--cpu REGEX [--max-tries N]] [--profiles a,b] [--label K=V] [--force]` | assign a runtime (CPU; with `--gpu`/`--tpu` a GPU or TPU one: [GPU and TPU runtimes](#gpu-and-tpu-runtimes)); repeating with the same name returns the live one, in whichever `--profiles` account holds it (an explicit `--shape` or `--cpu` it does not match is refused). `--cpu EPYC` re-rolls until the CPU matches, at most `--max-tries` (default 5) and never past the account's remaining assign budget; once re-rolling has begun, a budget refusal ends it (`cpu_not_matched`, `budgetLimited: true`) and any other error ends it as itself (with `details.attempts`), never failing over. Retrying `up NAME` after an `up NAME` that was killed or lost its reply takes over the runtime the first one got (`recovered: true`); while that assign's outcome is still unknown (up to 15 min; 45 while Colab cannot be asked about it) it asks Colab for a few seconds more, then refuses with `assign_in_doubt` (`retryAfterSeconds`) instead of assigning a second (`--force` assigns anyway). `--profiles` fails over to the next account when one is throttled, over budget or at its cap (never over an assign whose outcome is unknown, a 5xx or a lost reply, which may still land: that ends in `assign_in_doubt`), and leaves out one it cannot check for an earlier NAME (`skippedProfiles`, `reason: "recovery_failed"`) unless an assign of NAME there is in doubt. A token endpoint that answers 5xx or 429 (`auth_unavailable`) is transient: it fails over too, and never asks for a new sign-in. While a candidate's sessions cannot be read (gc_profile's own copy does not parse; before its one-time import, `sessions.json`), `up` refuses (`sessions_unreadable`; `ps --repair` rebuilds them) before any lock or request: the runtime's session could not be saved. `--label` tags it in the ledger (labels are kept as given, `token=fleet7` included; a value that looks like a credential is refused); `--force` skips the local budget, cooldown, cap and in-doubt checks. A NAME that differs only in case from one the profile has is refused (`session_exists`), and so is a Windows device name (`con`, `nul`, `com1`, `lpt1.txt`, ...): their files would clash on Windows and macOS |
| `ps [--all] [--repair \| --no-prune]` | runtimes on the server with local names, age, labels and keep-alive state (`keepaliveDead` when its supervisor died, `keepaliveStopped` when it gave up after repeated failures, or failed to start (`start_failed`), while the runtime is still up, `keepaliveIneffective` while it only pings or runs less often than every 80 min); prunes a vanished one only when two signals agree (and stops its keep-alive only when that supervisor is bound to that very runtime, never one of a later runtime under the name), and never one a live owner watches (a running keep-alive, an unfinished measurement on this host): that owner records the end itself; a session whose runtime the ledger records as released or gone, and that Colab does not list, is pruned without asking Colab's proxy (and its bound keep-alive stopped): the ledger is the authority there (a later `runtime.create` for it, such as an `adopt`, overrules that), and Colab's proxy was seen answering for 1-2 min after a release; a runtime Colab lists whose end the ledger records (a wrong verdict) is reopened at once, `runtime.create` with `purpose: relisted` and `assignedAt: null` (never counted against the assign budget), with a warning and a `relisted` item in the JSON (`end`, `endAt`, `reopened`: false under `--no-prune`, which writes nothing); a vanished runtime whose own proxy still answers is kept, whatever the meter says; a listed session the ledger has no open `runtime.create` for (a pass-through's, recorded while the ledger could not be written) gets one, `purpose: reconciled` with `assignedAt: null`, except while the profile's assign lock is held (a `colab new` running then records its own session as it ends); lists assigns whose outcome is still unknown as `pendingAssigns` (`inProgress: true` while another gc_profile is still making one); flags a listed runtime the ledger knows by a name that has no local session (`sessionMissing`, and a warning naming `--repair`), and sessions that do not parse; `--repair` first repairs the local file, before Colab is asked anything (when `sessions.gc.json` does not parse, it is set aside as `sessions.gc.json.damaged-STAMP-ID`, kept 30 days, and the sessions start again from `sessions.json`), then rebuilds lost local sessions from the listing and the ledger: a listed runtime that has no session and was not released gets the name this profile's latest ledger record gives it (never a second session for a runtime, never a name already taken); when Colab cannot be listed, the local repair stands and the answer is ok, with a warning that the restore was skipped, `listingFailed: true` (false otherwise) and that warning in `warnings` (its `runtimes` are then not what the account holds); `--no-prune` is read-only (no pruning, no ledger writes, no settling of assigns; cleanup is `down`'s job either way); with `--json`, a known runtime the listing lacks is never just absent: it is in `unconfirmed` or `gone` (see [Exit codes and JSON](#exit-codes-and-json)) |
| `adopt ENDPOINT --name NAME`, `adopt --all-unnamed` | give a runtime gc_profile did not start (a browser notebook, another machine's) a local name; an ENDPOINT that already has a session under another name is refused (`session_exists`: use that name, or `down` it). The ledger records the backend an earlier record gives the runtime (a pass-through's), else the profile's |
| `down [NAME\|ENDPOINT] [--all\|--all-profiles [--include-foreign] [--label K=V]] [--forget]` | unassign, stop keep-alive (and wait until its process has exited), leave the tailnet if it joined one (`tailscale` in its row: `left`, and if not, `reason`, `message` and each attempt's cause; one retry, after interrupting a busy kernel; none after a Ctrl-C, which skips the leave but not the release: billing stops, and the row says `leaveSkipped: "interrupted"`), verify it is gone (through the backend that created it; when the leave found it gone already, which recorded its `runtime.gone`, it is still unassigned and verified, for 5 s, with no second ledger record: that leave's two signals are the proof, so a brief check that does not agree, or a failed unassign, is a `warning` with `verifiedGone: true` and `alreadyGone: true`; a runtime whose end the ledger records already is not reported unreleased while that check cannot decide; one Colab still lists at the end of it is `release_unverified`, whatever the ledger or the leave said: its session and tailnet join are kept, and the stale end is reopened in the ledger, `runtime.create` with `purpose: relisted` and `assignedAt: null`, so `ledger --open` shows it); `--all` releases what gc_profile created, `--all-profiles` does that for every signed-in profile, `--label` only what `up --label` tagged, `--include-foreign` also browser/GPU runtimes. A runtime with no local session (lost, or a torn `sessions.json`) still gets its keep-alive stopped (found by the ledger's name, only when it is bound to that very runtime) and its tailnet leave (through the listing's proxy URL and token, `"via": "listing"`). A sweep fails (`assign_in_doubt`, or `partial_failure`) while an assign it reconciled (one with its `--label`s whose process has ended) is still of unknown outcome (`pendingAssigns`): one may land after it and bill. One another gc_profile is still making is listed (`inProgress: true`), not failed over. `down NAME --forget` is the escape hatch for a runtime Colab no longer lists that nothing can confirm gone (on the public backend there may be no second signal at all, and `up NAME` then refuses with `meter_unavailable` and `ps` warns each time): after a warning it drops the session, stops its keep-alive and records `runtime.gone` with `verified: false`, `forgotten: true` (its row: `forgotten: true`, `verifiedGone: null`; when its proxy answered 404/410, which is proof, no warning, `verified: true` and `verifiedGone: true`), and closes its tailnet join as a reclaim does (below); refused while Colab lists it (`still_listed`: by endpoint, the session's URL or the recorded runtime ID), while its proxy still answers (`still_answers`), and for an endpoint with neither a session nor a `runtime.create` in the profile (`session_not_found`). ⚠ If it still runs, it bills untracked until Colab reclaims it |
| `exec [NAME] [-f FILE\|-f -\|--file=-] [--timeout S] [-- CODE]` | run Python on the kernel (`-f FILE` and `-f -` or `--file=-`, stdin, are read as UTF-8, a leading BOM dropped; stdin is never read otherwise); the exit code is the remote `SystemExit` code; on `--timeout` or Ctrl-C the cell is interrupted on the kernel. Streamed output keeps the remote bytes (no CRLF on Windows), so `> file` works as with `ssh` from cmd.exe or a POSIX shell. ⚠ PowerShell re-encodes whatever it captures or redirects (CRLF line ends; UTF-16 in 5.1): for a byte-exact copy there, use `get` |
| `sh [NAME] [--timeout S] -- COMMAND` | run a bash command through the kernel (no SSH needed); it returns when the command exits and all it printed has arrived. Background jobs it leaves (`server &`) keep running; what they print once the output has been quiet for a second (at most 10 s after the exit) is dropped (redirect it to a file to keep it). On `--timeout` or Ctrl-C while the command still runs, the cell is interrupted and the command's whole process group killed |
| `ssh [NAME] [--force] [-- COMMAND]` | Colab's own SSH (WebSocket), interactive or one command |
| `ssh-config [NAME] [--write]` | an OpenSSH `Host` block for VS Code Remote-SSH / plain `ssh` |
| `put NAME LOCAL [REMOTE] [--streams N]`, `get NAME REMOTE [LOCAL] [--streams N]` | file transfer through Colab's proxy. `put` sends a file larger than 4 MiB as parts in parallel (default 8 streams), which the runtime joins and checks against this file's SHA-256 before it replaces REMOTE; `--streams 1` is the old single stream. `get` streams from the runtime's `/files/` route (any size); `--streams N` fetches byte ranges in parallel. Relative REMOTE paths are under `/content`, where `exec`/`sh` run; default destinations `/content/NAME` and the current directory. Both report `seconds` and `mbPerSecond` |
| `fetch NAME URL [REMOTE] [--sha256 HEX] [--timeout S]` | the runtime downloads URL itself, at its own internet speed (82.6 MB/s measured), atomically; with `--sha256` a file that does not match is deleted (`checksum_mismatch`). Nothing passes through this machine or the tailnet; a credential in the URL stays out of the kernel's history and the output |
| `token [--scope drive.file] [--out FILE \| --raw]` | a one-hour access token with one narrow scope, minted from the profile's own sign-in (no OAuth client of its own, no click). The JSON never carries it: `--out` writes it to a file (mode 0600, with `quota_project`), `--raw` prints only the token, for a pipe |
| `drive setup [--project ID \| --create]` | per profile: the GCP project Drive's API counts `drive.file` tokens against (the sign-in's client has none for Drive: without it Drive answers `SERVICE_DISABLED`). Picks the only project, else creates `gc-profile-drive-XXXXXX`, enables Drive's API there, saves it as `driveProject` and proves it with a real token |
| `drive token NAME`, `drive status NAME`, `drive mount NAME [--path P] [--wait S] [--open]`, `drive unmount NAME` | `token` writes a fresh `drive.file` token into the runtime (`/dev/shm/gc_profile/drive-token.json`, root only). `mount` is Colab's own DriveFS mount: it checks the consent first, without the kernel, and fails with `drive_consent_required` and the URL in `error.details.url`, or with `--wait S` prints that URL (a `drive_consent_required` event line on stderr with `--json`) and waits for the click; only `--open` opens a browser. The consent is per runtime: a new runtime asks again |
| `install [--destination DIR] [--no-sync]` | a frozen copy of this checkout in `~/bin/gc_profile.d` (launchers, `pyproject.toml`, `uv.lock`, `src/`), its environment built from `uv.lock`, with `gc_profile.cmd`, `gc_profile.ps1` and an sh `gc_profile` beside it, as cc_profile and ag_profile install. An edit or a pull in the checkout reaches the installed command only at the next `install`; the copy it replaces is kept as `gc_profile.d.previous`. Refused (`install_in_use`) while a keep-alive started from the installed copy runs from it. PATH is never edited |
| `cost [--all] [--since DATE\|all] [--label K=V] [--open]` | compute units per runtime from this host's ledger (by default the last 7 days, and every runtime still open): assignment to release (to when it was seen gone, an upper bound, `endEstimated`) at the shape's measured rate. An estimate; `usage` is the meter |
| `shapes [--all]` | the CPU shapes `up` offers with measured vCPU, memory and CU/h, the accelerators `up --gpu/--tpu` can ask for (`accelerators`: kind, `highMemOnly`, measured CU/h or null), and each account's live balance, burn rate and eligible accelerators |
| `keepalive start\|stop\|status\|resume [NAME] [--interval MIN] [--mode ping\|exec\|both] [--max-hours H] [--release-at-end] [--drive-token]`, `keepalive resume --all-profiles` | `status` with no NAME lists the live supervisors and the ones that gave up (`--history`: every record). `--release-at-end` releases the runtime when `--max-hours` ends (it would bill, idle, until Colab's reclaim about 3 h later; `resume` releases one whose supervisor died past its deadline); `--drive-token` keeps a fresh `drive.file` token on the runtime (interval at most 30 min). detached supervisor that runs a no-op on the runtime's kernel every N minutes (`--mode exec`, the default; 1-80 min), so Colab does not reclaim it as idle; `ping` (the keep-alive route, tunnel backend only) alone does **not** prevent that (measured), and a running or resumed supervisor that only pings, or runs less often than every 80 min (started before that cap), is warned about (`start`, `resume`, `ps`, `doctor`); `start` on a running one (or one still `starting`: a parallel `start` or `resume` never spawns a second) leaves it as it is and reports its actual mode and interval; `status` is `starting` (being spawned; live), `running`, `stopped`, `dead` or `unknown` (a record that does not parse: listed with its `error`; `stop` leaves a stop file for any supervisor still running and sets the record aside as `NAME.json.damaged-STAMP-ID`, kept 30 days, `down` still releases, `start` refuses until then); `stop` while one is still `starting` leaves it nothing to run (its answer says `exited: null`, `method: "while_starting"`: nothing of it ran yet); `stop` never ends a process whose start time was not recorded (it may be another program by now): it leaves it running and lists it in `skipped`; a supervisor keeps the one runtime it was started for, so one left from an earlier runtime of that NAME stops (`session_replaced`) and `start` replaces it; `resume` restarts the ones a reboot killed, the ones that gave up after repeated failures and the ones that failed to start (`start_failed`), each until the deadline its first start was given (one past it is recorded as stopped, `max_hours`), reports every supervisor (`resumed`, or its `error`) and keeps going past one that fails; a measurement's supervisor is resumed only while that measurement still runs (otherwise `skipped: "measurement_gone"`, with a hint to `down` the runtime it would keep billing); `--all-profiles` does it for every signed-in profile (for a logon or boot task, see [Runtimes](#runtimes-ssh-and-keep-alive)) |
| `measure run\|summarize\|lifetime\|concurrency` | probe and benchmark runtimes, record CU cost; see [Measurements](#measurements) |
| `tailscale up\|down\|status [NAME] [--proxy [PORT]] [--tag tag:X] [--tun] [--release-on-failure]` | every failure of `up` names the runtime that still bills (`error.details`: `profile`, `name`, `endpoint`, `assigned: true`, `release`, the command that releases it); `--release-on-failure` releases it instead and says so (`released`, `verifiedGone`). A first kernel connection that fails at the websocket before any HTTP status is retried twice. join a runtime to a tailnet (userspace, ephemeral key) when Colab SSH is unavailable; the tailnet policy needs a `tagOwners` entry, an `ssh` rule and an access grant for the tag first (see [docs/internals.md](docs/internals.md#tailnet-policy-for-fleet-workers)). `--api-key-file` takes an API access token (`tskey-api-...`) or an OAuth client secret (`tskey-client-...`, exchanged for an access token first): either mints a single-use, ephemeral, pre-authorized key with the `--tag`s (required then, and advertised by `tailscale up`); `--authkey-file` sends an existing `tskey-auth-...` key. Userspace networking: tailnet peers reach the runtime, but the runtime's own connections to tailnet addresses need `--proxy` and a client that uses it (`ALL_PROXY=socks5h://localhost:1055`, `curl --proxy`, ssh's `ProxyCommand nc -X 5 ...`). tailscaled listens on its default socket and `tailscale` is linked into `/usr/local/bin`, so a plain `tailscale status` works on the runtime (`/run/gc_tailscaled.sock`, the old path, links to it; runtimes joined by older versions keep theirs). Its SOCKS5/HTTP proxy runs only with `up --proxy` (on `localhost:PORT`, default 1055): every process on the runtime, and a nested guest that reaches its loopback, could use the tailnet as this node through it. `up` and `status` report the running daemon's port as `proxy` (null: none; versions before `--proxy` always ran it on 1055). `up --tun` tries a TUN device first (making `/dev/net/tun` with `mknod` if missing) and falls back to userspace, saying why (`tunFallback` in the answer and the ledger's `tailscale.join`, `networking` says what runs; "tun" only once the `tailscale0` interface exists and the daemon's backend is past `NoState`, not for a daemon about to exit): **measured on Colab: TUN fails, `CreateTUN("tailscale0"): operation not permitted`, and it falls back to userspace cleanly** - the runtime has `CAP_SYS_ADMIN` and `CAP_MKNOD` but no `CAP_NET_ADMIN` over its network namespace (the device opens, `TUNSETIFF` is refused). A real TUN needs a namespace or kernel of your own: a user+net namespace (`unshare --map-auto --map-root-user -n`, `ip tuntap add`, `slirp4netns` or `pasta` for egress) or a guest kernel (UML, podvm); see [docs/internals.md](docs/internals.md#tailscale-on-a-runtime-fleet-workers). Traffic over the tailnet (SSH or otherwise) is not activity (measured): a worker reached only over the tailnet is reclaimed about 3 h after its last kernel execution; start it with `up NAME --keepalive` (exec mode). A runtime that is gone or released without a leave closes its join by itself (`ps` too closes one an older version left open): a minted key's quietly (the tailnet drops an ephemeral node), any other with one warning, in the JSON too (see [Exit codes and JSON](#exit-codes-and-json): `tailnetWarning`), to remove the node in the admin console if its key was not ephemeral (`reason: runtime_ended_node_unverified`: nothing can reach the node once its runtime is gone) |
| `colab -- ARGS...` | any official `colab` command, inside the profile. Its words are read with the official CLI's own parser, so the command is found past global options and aliases (`start` is `new`); `--config`, `-c`/`--client-oauth-config` and `--public-api`/`--no-public-api` are refused (`usage`), help words or not: the profile decides the sessions file, the OAuth client (`GC_PROFILE_OAUTH_CLIENT` names your own) and the backend. Help and version words, as that parser reads them (`-h`/`--help`, `help`, `version`, `readme`, `skill`, or no command at all; `run version` is a script named `version`), run without the steps below: they touch no session. `new` and `run` with a `-s NAME` the profile already has (in any case) are refused (`session_exists`) before anything runs: the official CLI would create a second runtime. Before it runs, gc_profile writes the `sessions.json` it reads from its own copy (`sessions.gc.json`; a damaged file is written back: the official CLI reads a damaged file as empty). Afterwards it takes back only what the official CLI added: a session for a runtime gc_profile has no session for (under a name of its own if gc_profile uses that name for another runtime, said in an `info:` line; while the ledger cannot be read, none: it stays in `sessions.json`, carried through every write, and is taken once the ledger reads), and fresher tokens (a later expiry that is still ahead: on a tie gc_profile's own stays) and a kernel id for the runtimes it has (matched by endpoint, never by name). It never takes a removal, and never brings back a runtime the ledger has released or gone (a token refresh or a prune that read the session before a `down`). A session the official CLI dropped is checked with Colab afterwards. One a `colab stop` stopped itself (its history log says `user_requested`; with no log to read, and only when the official CLI exited 0, the session `-s` names, in any form its parser takes, `-sdev` too, or with neither `-s` nor `--all` the only one it was handed) is a release as soon as Colab no longer lists it (`runtime.release`, `verifiedGone: true`, waiting up to 10 s): its proxy, which answers for minutes after an unassign, is not asked. One Colab still lists after 10 s is kept, with a `runtime.stop_requested` record, and recorded as released (`runtime.release`) by the `ps` (or `down`) that later finds it gone. Any other, a prune after one listing missed the runtime (`--all` and a stop with no `-s` list first, so a reclaim they prune is not a release), is dropped once two signals agree the runtime is gone (`runtime.gone`), kept otherwise (with an `info:` line), so a keep-alive never loses its session to one listing. A torn file afterwards (its write cut short) adds nothing, except that after `colab stop` a session it named is checked the same way, and after `new`, `run`, `ssh` or `exec` a listed runtime that no session names, nobody was handed and the ledger does not know is recorded (`runtime.create`, `purpose: passthrough`, unnamed and `unconfirmed`, with a warning: name it with `adopt`, which makes it gc_profile's, or `down` it; `down --all` leaves it alone, as a browser's runtime looks the same); see [internals](docs/internals.md#isolation-of-the-official-cli). The same happens around `ssh` and the `proxy` ssh-config uses. `new`, `run`, `ssh` and `exec` (and `gc_profile ssh`/`proxy`) are refused (`sessions_unreadable`) while no copy parses; a failure to read the sessions afterwards is a warning, never in place of the official CLI's exit code; a runtime it creates (`new`, `run`, or `ssh` without a session, `proxy` too) is put in the ledger afterwards (one that could not be recorded then, the ledger locked or unreadable, is recorded by the next pass-through or `ps`, `purpose: reconciled`). Its output reaches the caller's stdout/stderr also from a process with no console (a background job, Task Scheduler, an agent): without a console it gets them explicitly, and a windowless one. `new` runs under the account's assign lock, after the budget, cooldown and runtime-cap checks (as `up`), with the official CLI's own POST retries off; a failed `new` counts against the budget and, when it reports HTTP 503/429, starts the cooldown; with `--gpu`/`--tpu` a 503 is a capacity refusal instead (`runtime.create_failed`, `reason: accelerator_unavailable`: that accelerator backs off for 5 min in the profile, the account does not cool down), the official CLI waits up to 600 s for the allocation (`COLAB_CLI_REQUEST_TIMEOUT`, unless set), and one that ends timed out, 502/504 or with its connection lost is an assign in doubt that `ps`, `down --all` and `up` watch for 30 min and name `-s NAME` when it lands (see [GPU and TPU runtimes](#gpu-and-tpu-runtimes)). ⚠ A `new` killed mid-assign is found only through the session the official CLI writes (it uses its own nbh, which gc_profile cannot reconcile) |
| `ledger [--open]`, `doctor [--offline] [--probe-keepalive]`, `version` | audit trail (this host's; with `-p NAME` or `GC_PROFILE`, that profile's records alone, and the JSON says which in `profile`), per-capability health check (listing, meter, public API, upstream contract, upstream notices; each profile's session store: where its sessions come from (`gc`, `plain` before the one-time import, `empty`), whether they parse (else `ps --repair`), a torn `sessions.json`, and what is left beside them: an older version's `sessions.json.bak` or pass-through journals, a `sessions.gc.json.damaged-STAMP-ID` that `ps --repair` set aside (removed after 30 days); uv as every launcher finds it (on Windows uv.exe: a `uv.cmd` shim alone is a warning, as `gc_profile.cmd` refuses it); on Linux with systemd, whether supervisors outlive a logout), versions |

---

## Signing in

`gc_profile login` opens Google's consent page in a browser and catches the
redirect on `http://127.0.0.1:PORT`. It uses the official CLI's OAuth client
and scopes, so `gc_profile colab -- ...` uses the same grant.

| situation | use |
| --- | --- |
| desktop with a browser | `gc_profile login` |
| SSH session, no local browser | `gc_profile login --paste` (Google shows a code to paste back) |
| an agent that cannot hold a prompt | `gc_profile login --print-url --json`, then `gc_profile login --code CODE` |

⛔ **A profile with an email refuses a grant for any other account** and saves
nothing; `--adopt-email` rebinds it on purpose. A stored grant whose account no
longer matches the profile's email is refused at use, too. With `--json`, the
loopback URL is announced as one JSON line on stderr so an agent can relay it
while waiting.

⚠ The OAuth client is the one the official CLI ships, shared with `gcloud`.
`logout` forgets the grant locally; `logout --revoke` also revokes it at
Google, which can sign that account out of `gcloud` and the official CLI too.
Nothing revokes implicitly.

---

## GPU and TPU runtimes

`up NAME --gpu T4` (or `L4`, `A100`, `G4`, `H100`) and `up NAME --tpu V5E1` (or
`V6E1`) assign an accelerator runtime with everything a CPU one has: the JSON
answer, `--wait`, `--label`, `--keepalive`, `--max-hours`, `--release-at-end`,
`--drive-token`, `--profiles`, the ledger, the assign lock, budget and cap.

- **A list is tried in order**: `--gpu L4,T4` asks for L4, then T4, in the
  first profile, then both in the next one of `--profiles`. The answer's
  `acceleratorAttempts` lists every try (`profile`, `accelerator`, `reason`,
  `retryAfterSeconds`). An account-wide refusal (throttled, over budget, at its
  cap) moves on to the next profile; an assign of unknown outcome stops
  everything (`assign_in_doubt`).
- **No capacity is not a throttle.** Colab answers an accelerator it has no
  room for with HTTP 503 while the account can still assign (measured: an L4
  refused a minute after a T4 was assigned in 12 s on the same account). That
  is `accelerator_unavailable`: it counts against the assign budget as any POST
  does, starts **no** account cooldown (CPU `up` keeps working), and backs that
  accelerator off for 5 min in the profile (refused locally, `details.local:
  true`, with `retryAfterSeconds`). A 429 is still the account's throttle.
- **Eligibility** comes from the account's meter (`shapes --all`,
  `eligibleGpus`, `ineligibleGpus`, `eligibleTpus`): an accelerator it lists as
  not eligible is refused before any request (`accelerator_ineligible`).
- **Slow allocations.** A TPU allocation outlasts 120 s (a v5e-1 landed minutes
  after its request timed out). An accelerator POST waits up to 600 s, is never
  repeated, and one whose reply is lost (a timeout, a 502/504) stays an assign
  in doubt for 30 min (a CPU one: 15): `up NAME` answers `assign_in_doubt`, and
  `ps`, `down --all` and a retried `up NAME` ask Colab about that assign with
  the same accelerator and record what landed (`recovered: true`), under NAME.
  The same holds for `colab -- new --gpu/--tpu` (see `colab` above), whose
  assign is found by the listing: the one runtime of that accelerator nothing
  accounts for; two or more are left to `adopt`.
- **What it costs**: `cuPerHour` in `up`, `ps` and `cost` is the runtime's own
  rate, measured as the account meter's burn rate after the assign less before
  (`cuPerHourSource: "meter"`, kept in the ledger as `runtime.rate`), else the
  table in `shapes` (`"table"`: T4 1.32, T4 `--high-mem` 2.17, L4 2.73, V5E1
  3.43 CU/h, measured for `TOOL-44`), else null.
- `--high-mem` is ignored for L4, V5E1 and V6E1, which have one shape (the
  answer's `shape` says `standard`); `--cpu` does not go with an accelerator.
- An accelerator runtime has no `/dev/net/tun` either: `tailscale up` is
  userspace, as on a CPU runtime. Bound one with `--keepalive --max-hours H
  --release-at-end`: left idle it bills until Colab reclaims it.

## Runtimes, SSH and keep-alive

- `up` writes the runtime into the profile's copy of the official CLI's
  `sessions.json`, so `gc_profile colab -- exec -s dev`, `upload`, `log` and the
  rest work on it unchanged.
- `exec` and `sh` drive the kernel in-process and do **not** write the
  official CLI's history log. Measurement uploads and Tailscale keys therefore
  never land in a plain-text file.
- `ssh` is Colab's native SSH-over-WebSocket. On Windows it works with the
  OpenSSH client from Git for Windows or Windows' own (`doctor` shows which).
  `ssh-config --write` writes `~/.gc_profiles.d/ssh_config`. Put
  `Include ~/.gc_profiles.d/ssh_config` once at the top of `~/.ssh/config` and
  VS Code can connect to `gc-PROFILE-NAME`. The ProxyCommand refuses to
  connect when that session was released or replaced (it never creates a
  runtime behind your back); rerun `ssh-config --write` after a new `up`.
- ⚠ **Colab's SSH bridge rewrites `/root/.ssh/authorized_keys`** on the
  runtime when an `ssh` session connects (observed: the file was left empty).
  gc_profile never writes it. Keys your own tools add there are lost: keep
  them in a file of their own and point sshd at it with an `sshd_config`
  drop-in (`AuthorizedKeysFile .ssh/authorized_keys /etc/ssh/authorized_keys.d/%u`,
  or `~/.ssh/authorized_keys2`).
- ⚠ **Inside a runtime, Colab's Jupyter API answers without a token** at the
  container's address (ports 9000 and 8080): anything that can open a TCP
  connection there can start a kernel and run code as root. Do not run
  untrusted workloads (or nested guests) on a runtime without isolating their
  network; see [docs/internals.md](docs/internals.md#security-inside-a-runtime).
- ⚠ **Colab reclaims a runtime about 3 h after its kernel last ran
  something** (measured, see [measurements/](measurements/README.md)):
  with no keep-alive two runs were gone between minute 176 and 186, and
  with the keep-alive route pinged every 20 min (HTTP 200 each time) between
  minute 181 and 186; one whose kernel ran a no-op every 20 min was never
  reclaimed up to its 8 h cap (longer is not measured). Pings do
  not count; `exec`, `sh` and an exec keep-alive do, and so does SSH through
  Colab's proxy (`gc_profile ssh`, and the ssh-config `ProxyCommand`,
  `gc_profile proxy`): measured, a runtime that got only an SSH command every
  20 min after its warm-up, no kernel execution, was never reclaimed idle up
  to its 6 h cap. SSH over a runtime's tailnet node (`tailscale`), which never
  passes Colab's proxy, does **not** count (measured: a runtime that got only
  tailnet SSH every 20 min was reclaimed like an idle one, and so was a
  tailnet-joined control with no SSH), so a worker reached only over the
  tailnet needs an exec keep-alive. Whether an open Colab SSH connection with
  nothing on it counts is not measured. `up` and `ps` therefore report
  `expectedReclaimAt`: the last activity gc_profile knows of (its own
  `exec`/`sh`/keep-alive, and its `ssh`/`proxy` sessions, noted as each
  starts and as it ends, not in between; one that never connected, ssh's
  exit 255 or the bridge's 1 or 2, notes nothing; not a browser's), or the
  assignment, plus 175 min (just before the earliest reclaim measured, at
  minute 176.3). A long, idle SSH session can therefore be reclaimed before
  its end note; a busy one reads as idle since its start.
- `keepalive` (and `up --keepalive`) runs a no-op on the kernel every N minutes (`--mode exec`, the
  default; at most 80). A failed cycle (network blip, grant refresh) is retried after 10 min, so one
  failed cycle leaves at most about 90 min without kernel activity, and even 5 in a row about 130,
  well before the ~3 h mark. `--mode ping` only pings the keep-alive route, which does not keep a
  runtime alive, and `both` does both; there only the no-op counts, so a cycle whose ping succeeds
  but whose no-op fails is a failed cycle (retried, and counted towards giving up). A long
  `exec`/`sh` keeps the kernel busy, which counts too: it is recorded as activity while it runs, and
  so is a keep-alive cycle that finds the kernel busy. It keeps the runtime it was started for: it
  stops by itself when that runtime is gone, when NAME's session is removed or names a new runtime
  (`up NAME` after a reclaim, even between its check and its no-op), after 6 failed cycles in a row
  (about an hour), or after `--max-hours` (default 24, a cap for the supervisor, not a promise that
  Colab keeps the runtime that long).

  On the public backend there is no keep-alive route, so it runs on kernel activity alone. Only a
  positive answer from Colab's listing acts: a listing that cannot be read (an expired grant or a
  failed OAuth refresh, a changed schema, a network error) leaves the cycle's no-op to run anyway,
  on the stored proxy token (good for up to an hour) if it cannot be refreshed, and only a failed
  no-op is a failed cycle. A proxy token without a known expiry (the public backend's) is used the
  same way when it cannot be refreshed. A `sessions.json` that is torn, empty, or `{}` with nothing
  to explain it is never taken for NAME's removal: gc_profile keeps its own copy of the sessions
  (`sessions.gc.json`, written atomically), and takes no removal from `sessions.json` at all (one
  the official CLI makes in a pass-through counts only once Colab confirms the runtime gone); while
  no copy parses, the supervisor still sends its no-op, through the listing's proxy URL and token
  for its runtime (on the kernel the runtime runs: a kernel listing that cannot be read makes the
  cycle unknown rather than start a new kernel), and a cycle that cannot is retried without counting
  towards giving up.
- ⚠ A keep-alive supervisor is a process on this machine and nothing
  restarts it: a reboot, a Windows logoff, sleep or hibernation,
  `wsl --shutdown` (or WSL's idle shutdown), or a Linux logout without
  lingering where logind kills a session's processes (`KillUserProcesses=yes`)
  ends it. `ps` shows such a runtime as `keepaliveDead`, `doctor`
  warns, and `gc_profile -p NAME keepalive resume` restarts a profile's. The same goes for
  a supervisor that gave up after 6 failed cycles (an outage, an expired
  grant) while its runtime is still up, and for one that did not start
  (`start_failed`: it exited first, or could not load its code): `keepaliveStopped` with
  `keepaliveStopReason`, a `doctor` warning, and `resume`. A resumed
  supervisor runs until the deadline it was first given, not for a fresh
  `--max-hours`. To resume after every logon or boot:

  ```powershell
  # Windows: Task Scheduler, at logon (the supervisors run in your session, windowless). The checkout's own
  # pythonw.exe runs it without a console window (gc_profile.cmd would flash one). -P: nothing is imported
  # from the task's working directory.
  $run = New-ScheduledTaskAction -Execute 'C:\path\to\ToolKit\scripts\gc_profile\.venv\Scripts\pythonw.exe' -Argument '-P -m gcprofile -q keepalive resume --all-profiles'
  # On battery too, and no 72-hour limit: Task Scheduler ends a task's processes when it stops it.
  $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0
  Register-ScheduledTask -TaskName 'gc_profile keepalive resume' -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME) -Action $run -Settings $settings
  ```

  The task runs the checkout's interpreter directly, so nothing syncs it (a sync cannot run from it:
  uv would replace files of the very interpreter that runs it, and the launchers are console
  programs, a window at every logon). After a `git pull`, run any launcher once: each one syncs. A
  supervisor that is already running keeps the code it started with, as far as it can (it loads
  every module its cycles use when it starts, right after it records itself; one it cannot load
  stops it, `stopReason: start_failed`, with why in its log). That is best effort: a third-party
  package may still import a part of itself lazily, on first use, from whatever is installed by
  then. So after a pull and its sync, restart the running supervisors (`resume` restarts only dead
  or given-up ones): to have one run the new code, `gc_profile -p PROFILE keepalive stop NAME`, then
  `keepalive start NAME` with its interval, mode and `--max-hours` (the deadline starts again; the
  gap is far shorter than Colab's idle window).

  A measurement's supervisor is best left to its run, which starts and stops its own. `keepalive
  resume` compares the installed packages with `uv.lock` itself: a difference is a warning (and
  `environment` in its JSON), and `doctor` reports it (`packages`). Every resume appends what it did
  to `resume.log` in the data directory (`~/.gc_profiles.d`); run windowless, its output goes there
  too, and so does a failure to start at all (an import that fails after a pull without a sync).

  Supervisors leave the job object of whatever starts them (Task Scheduler,
  a terminal, an agent's sandbox), so they outlive it: through
  `CREATE_BREAKAWAY_FROM_JOB` when that frees them of every job, otherwise
  through WMI (`Win32_Process.Create`); only if both fail do they stay in it,
  with a warning. A keep-alive's state file says which (`spawn`:
  `detached`, `breakaway`, `wmi` or `in_job`; on Linux `systemd_service`, below),
  and so do `keepalive status` (`SPAWN`), `resume.log`, and `doctor` (a
  warning for a live one left `in_job`). PowerShell's Constrained Language
  Mode and Defender's ASR rule "Block process creations originating from
  PSExec and WMI commands" both make the WMI way fail; see
  [internals](docs/internals.md#keep-alive-supervisors-and-job-objects).

  ```bash
  # Linux, systemd: a user unit, and lingering so it runs without a login
  mkdir -p ~/.config/systemd/user
  cat > ~/.config/systemd/user/gc-profile-resume.service <<'EOF'
  [Unit]
  Description=gc_profile keepalive resume

  [Service]
  Type=oneshot
  # A unit's PATH has no ~/.local/bin (the launcher looks there for uv too).
  Environment=PATH=%h/.local/bin:%h/.cargo/bin:/usr/local/bin:/usr/bin:/bin
  ExecStart=%h/src/ToolKit/scripts/gc_profile/gc_profile -q keepalive resume --all-profiles
  KillMode=process

  [Install]
  WantedBy=default.target
  EOF
  systemctl --user enable gc-profile-resume.service && loginctl enable-linger "$USER"
  # or, without systemd: crontab -e, then
  # PATH=/home/user/.local/bin:/home/user/.cargo/bin:/usr/local/bin:/usr/bin:/bin
  # @reboot sleep 60; $HOME/src/ToolKit/scripts/gc_profile/gc_profile -q keepalive resume --all-profiles
  ```

  `KillMode=process`: the unit's own process ends at once, and the supervisors it started must
  outlive it. Every launcher finds uv on PATH, else in `$XDG_BIN_HOME`, `~/.local/bin` or
  `~/.cargo/bin` (where uv's installer puts it; `%USERPROFILE%` is `~` for `gc_profile.ps1` and
  `gc_profile.cmd`, which take only `uv.exe` there), so a unit's, cron's or logon task's minimal
  PATH still works; the `PATH` lines above make that explicit. None looks in the current directory
  (cmd.exe would, before PATH: `gc_profile.cmd` sets `NoDefaultCurrentDirectoryInExePath=1` and
  takes uv from PATH alone), so a `uv.exe` planted where you run it never runs. Nor does gc_profile
  itself: on Windows it sets `NoDefaultCurrentDirectoryInExePath=1` for its own process and for the
  official CLI it runs (whose `ssh` and `ssh-keygen` are bare names), and it finds `ssh`,
  `ssh-keygen`, `tailscale`, `cygpath` and `uv` in `PATH`'s absolute directories alone and runs them
  by full path, so a planted `ssh.exe` or `cygpath.exe` never runs either. On Windows that is only
  an `.exe` (or `.com`), never a `.cmd` or `.bat` that `PATHEXT` would take as well: cmd.exe would
  run it and parse its arguments again.

  With lingering on (`loginctl enable-linger`, as above) and `systemd-run` present, a supervisor
  starts as a transient service of your user manager (`systemd-run --user
  --unit=gc-ka-PROFILE-NAME-ID`, `spawn: systemd_service`), which nothing short of a reboot ends.
  Otherwise it starts in a new session (setsid), which outlives an SSH logout where logind keeps a
  session's processes (`KillUserProcesses=no`: what distributions set; systemd's own compiled
  default is `yes`, and with it nothing outlives a logout without lingering). `doctor` warns on
  Linux while lingering is off. On every path, Windows included, a start waits up to 30 s for the
  supervisor to record itself, which it does before anything else, and then to load its code; one
  that exits first, or cannot load its code, is `keepalive_start_failed`, its record left stopped. A
  service's exit is seen through `systemctl --user show` (its unit inactive, failed or no longer
  loaded).

  One still silent then (a cold start: the first after a pull, compiling under a virus scan) is not
  a failure: the start succeeds with a `still starting` warning (on stderr, and in `spawnWarning`),
  its record stays `starting`, which `status`, `ps` and `doctor` read as live while its process runs
  (a service, which has no pid there yet: while its unit is active or activating, the unit's name in
  the record's `unit`), so a parallel `start` or `resume` never spawns a second one, and it turns
  `running` once the supervisor records itself. `keepalive stop` stops the unit (`systemctl --user
  stop`) of a service that does not exit by itself. `resume` only starts processes here; a
  supervisor whose first cycles find no network retries them.
- `exec`/`sh` with `--timeout` (idle seconds) or Ctrl-C interrupt the cell
  on the kernel, so later commands do not queue behind it; JSON errors carry
  the output received so far. A command that finds the kernel busy with
  another cell fails with `kernel_busy` (its own cell stays queued).

---

## Drive, tokens and moving data

Measured on standard runtimes, from a PC with a ~46 Mbit/s uplink and ~90 Mbit/s
downlink, about 260 ms from the runtime.

- ⭐ **A runtime reaches Drive with no click** through `drive token` (or `up --drive-token`, kept
  fresh by `keepalive --drive-token`): 64 MiB up at 37.6 MB/s and down at 48.8 MB/s through
  Drive's REST API on the runtime, MD5 checked. Send the token file's `quota_project` as
  `X-Goog-User-Project` with each request. ⚠ `drive.file` sees only the files this client
  made, so a store written through Colab's mount is not visible to it.
- `drive mount` is Colab's own mount, and it asks for consent per runtime: the approval belongs to
  the URL it printed, so approve the URL the waiting command printed, not an older one. Mounted
  26.6 s after the click; a remount on the same runtime took 16.4 s with no click.
- **Into a runtime over its tailnet node is slow: about 2 MB/s, and no tailscale build raises it.**
  Colab holds inbound UDP to the VM at about 16 to 17 Mbit/s for every flow together. From a fleet
  host (880 Mbit/s uplink, direct path, RTT 62 ms) 128 MiB arrived at 2.0 MB/s with no drop at the
  socket or in netstack; two flows from two nodes at once got 0.80 + 0.90 MB/s. tailscaled also logs
  `failed to force-set UDP read buffer size`: the runtime has no `CAP_NET_ADMIN`, its socket stays at
  416 KiB, and a sender on a shorter or faster path loses bursts there (660 drops in one 32 MiB
  transfer from this PC). The receive-path patches for that socket are
  [PodUtils/static-pkgs#45](https://github.com/PodUtils/static-pkgs/pull/45) (from
  [#43](https://github.com/PodUtils/static-pkgs/issues/43)): on Colab they equal upstream, as the cap
  is the network's. Move bulk data with `put` (8 streams reached 4.9 to 6.0 MB/s, this PC's uplink;
  one stream 0.75 to 1.7 MB/s), `fetch` (82.6 MB/s from the internet), or Drive with a token.
- Colab's front end forwards only Jupyter's routes: another port, or the node server's own
  `/_proxy/PORT/` route, answers 404 from outside.

## Measurements

`gc_profile measure run --shape all --repeats 3 --only probe,bench,podutils`
allocates fresh runtimes, uploads the guest scripts, and runs:

- `probe.py`: OS and kernel, CPU model, flags and vulnerabilities,
  cgroup limits, memory, disks, network and egress region, GCE metadata,
  virtualization and container detection, `/dev/kvm` with a real
  `KVM_GET_API_VERSION` ioctl, capabilities and namespaces, `perf_event_open`,
  toolchain versions, processes and limits.
- `bench.py`: openssl sha256/aes-gcm on one core and on all cores, Python
  single- and multi-process scaling, compile throughput, `microbench.c`
  (syscall, fork, exec, page-fault, pipe, memcpy, memory latency), disk
  sequential and fsync latency, network download. Every test is repeated, and
  CPU steal is measured over the run.
- `podutils.py`: [PodUtils](https://github.com/PodUtils) `podvm` (pinned,
  SHA-256 verified) probe, doctor and a container run.

Each run directory has `manifest.json` with the meter before, while up and
after. `measure summarize` tabulates runs. `measure lifetime` holds a runtime
with a given keep-alive and records when Colab reclaims it: gone as
`confirm_gone` decides (its own proxy first), and only once a check at least
3 min after the first that found it gone still does (`firstMissAt` in
`polls.jsonl`; `survivedMinutes` is that first miss), so one glitch of the
listing never ends a run while the runtime bills on.
`measure concurrency` finds how many CPU runtimes one account may hold.

Every allocation is an assign under the account's budget (default 5 per 20
min): `measure run --shape all --count 2` is four, and a larger lottery
needs `-p` per account, time, or `GC_PROFILE_ASSIGN_BUDGET`. ⚠ `measure
concurrency` deliberately bypasses the budget, the cooldown and the cap check
(as `up --force` does): it exists to hit the cap, in one burst of up to `--max` assigns,
so run it on an account that has not assigned recently.
Results from this repository's own runs are in
[measurements/](measurements/README.md).

---

## Limits gc_profile works around

| Colab behaviour (observed) | what gc_profile does |
| --- | --- |
| 3 CPU runtimes per account at once (HTTP 412) | `too_many_assignments`; `up --profiles a,b` uses the next account. `up` skips the request at the cap (an account's own: `set NAME --max-runtimes N`, or `GC_PROFILE_MAX_RUNTIMES`; 0 turns the local check off), and Colab's 412 decides either way |
| a burst of 6-10 assigns in about 20 min gets that account HTTP 503 for 9-27 min | refuses locally before calling Google (`assign_budget_exhausted`, default 5 per 20 min, `GC_PROFILE_ASSIGN_BUDGET` / `GC_PROFILE_ASSIGN_WINDOW_MIN`), one assign at a time per account (so parallel `up`s cannot burst), skips the request at the runtime cap, honours a per-account cooldown (30 min, then 60) after a `throttled` reply (503, or 429 should Google move it, whatever ErrorInfo it carries: `RATE_LIMIT_EXCEEDED` stays in `details.errorInfo`; on the public backend, a create operation failing `RESOURCE_EXHAUSTED`), never repeats a throttled POST |
| a runtime with no activity for about 3 h is reclaimed; kernel executions are activity, and so is SSH through Colab's proxy (measured); keep-alive pings are not, and neither is SSH over a tailnet node or tailscaled's own traffic (measured) | `keepalive` runs a no-op on the kernel (`--mode exec`, the default); `up` and `ps` report `expectedReclaimAt`, counting gc_profile's own `ssh` and `proxy` sessions |
| the tunnel API is announced to go away (google-colab-cli#289) | a public-API backend: `gc_profile set NAME --quota-project P --backend public` (or `auto`); `doctor` probes both. ⚠ **Unverified**: no account here has reached it yet, its replies are read from the announcement, and it has no meter and no keep-alive route. It is the one fallback, so it is a single point of failure; `doctor` warns for every profile that uses it |

Every assignment is announced in the ledger before it is requested and recorded the moment it lands.
It is closed as failed only when nothing can land any more (Colab refused it and nothing is there,
or the request never went out); an assign whose outcome is unknown (a network error, a 5xx, a killed
process) stays open, counts against the budget, and is reconciled by its ID, through the backend
that made it: `ps` and `down --all` record a runtime that landed (and `down --all` releases it), a
retried `up NAME` takes it over, and an intent with nothing behind it is closed only after 15
minutes. One Colab cannot be asked about is closed after 15 minutes when the backend refuses the
account outright (HTTP 400/403/404, e.g. `SERVICE_DISABLED`), and after 45 whatever the failure; a
runtime it got after all shows in `ps` as `(foreign)`. Until then it is in doubt: `ps` and `down
--all` list it as `pendingAssigns` (and `down --all` fails), and a retried `up NAME` refuses
(`assign_in_doubt`) rather than assign a second runtime under the name. A release goes through the
backend that created the runtime and closes its ledger entry only when the listing **and** a second
signal (a successful unassign, the runtime's own proxy answering 404/410, or the meter, on the
tunnel, whose meter it is) agree it is gone; when the unassign call itself failed (a network error,
a 5xx), a proxy that still answers 200 outweighs the meter, as everywhere else.

Anywhere else (`ps`, a keep-alive cycle, the official CLI's prune), a runtime missing from the
listing whose own proxy still answers is alive: the listing and the meter come from the same Colab
service, and one glitch can fool both. The proxy lingers after an unassign (200 for a minute or
more, 404 from about 2.3 min, measured), so a runtime released elsewhere is seen gone a few minutes
later; one gc_profile released (or a `colab stop` through it stopped) is the ledger's to settle. The
meter stands in only when the proxy cannot be asked, and on the public backend (whose runtimes the
tunnel's meter does not count) not at all. To keep the proxy askable, every listing that names a
session (`ps`, each keep-alive cycle, `up NAME`, a lifetime measurement's poll) stores the runtime's
fresh proxy token with it, so an SSH-only session or a `--mode ping` keep-alive does not go stale
after an hour; on the public backend the proxy is asked even with an expired token (a 404/410 still
says gone). Only the proxy's 404/410 (or gc_profile's own release, by the ledger) ends a runtime at
once.

When the meter is the second signal (a ledger runtime with no session, so no proxy to ask, or a
session whose proxy cannot be asked), one check is not enough: `ps`, `exec`/`sh`, `up NAME`, a
keep-alive cycle and a session the official CLI pruned (not one it stopped: that is a release) take
it for gone only when the listing missed it, the meter agreeing, at a check at least 3 min earlier
too (and less than 30 min earlier). Until then it is "missing (unconfirmed)": `ps` warns and prunes
nothing, and `up NAME`, `exec` and `sh` refuse with `gone_unconfirmed` (`exec`/`sh` go on with a
stored token that has not expired yet). A runtime gone this way (or forgotten with `down --forget`,
or released with no leave run, a `colab stop` through the pass-through included, which the ledger
records as a `runtime.release` with `verifiedGone: true`) closes its `tailscale.join` with a
`tailscale.leave` (`ok: false`; `reason: runtime_gone`, or `runtime_released` after a release) when
its key was a minted ephemeral one, which the tailnet drops by itself; a node joined with an
`--authkey-file` key is closed too (`reason: runtime_ended_node_unverified`), with one warning
(`tailnetWarning`) to remove it in the admin console if that key was not ephemeral. An empty listing
is believed only when the meter agrees. When the signals disagree nothing is pruned and the command
says so.

### The ledger is per host

The ledger lives in this machine's `~/.gc_profiles.d`: runtimes another
machine (or another checkout with its own `GC_PROFILES_CONFIG`) started show
as `(foreign)` here, and `down --all` leaves them alone. To take them over,
`gc_profile adopt --all-unnamed` names every unnamed runtime of a profile and
records it here; `down --all-profiles --include-foreign` releases everything
the signed-in accounts hold. Closed items older than seven days move to
`ledger.archive.jsonl` once the ledger passes 4 MiB, and `usage.jsonl` rolls
over to `usage-<stamp>.jsonl` (`usage --history` reads those too).

## Environment variables

| variable | effect |
| --- | --- |
| `GC_PROFILES_CONFIG` | profiles file (data dir is beside it, `.d`) |
| `GC_PROFILE` | default profile for this shell |
| `GC_PROFILE_JSON=1` | `--json` everywhere (except the `ssh-config` ProxyCommand, whose stdout is the SSH stream: its errors are always text on stderr) |
| `GC_PROFILE_DEBUG=1` | print the traceback of an `internal` error |
| `GC_PROFILE_BACKEND` | `tunnel` (default), `public`, `auto` |
| `GC_PROFILE_ASSIGN_BUDGET`, `GC_PROFILE_ASSIGN_WINDOW_MIN` | the per-account assign budget (default 5 per 20 min) |
| `GC_PROFILE_MAX_RUNTIMES` | the runtime cap `up` checks locally (default 3, observed on Pro; 0: no local check); a profile's `maxRuntimes` (`set --max-runtimes`) wins |
| `GC_PROFILE_OAUTH_CLIENT` | path to your own Desktop OAuth client JSON (loopback sign-in only), in case Google ever blocks the official CLI's |
| `GC_PROFILE_TAILSCALE_VERSION`, `GC_PROFILE_TAILSCALE_SHA256_AMD64`/`_ARM64`, `GC_PROFILE_TAILSCALE_BASE_URL` | move or mirror the tailscale pin |
| `GC_PROFILE_TAILSCALE_URL_AMD64`/`_ARM64` | one tarball per architecture, named any way (a static-pkgs `tailscale-ws` release), used only with its `_SHA256_` pin; its members ending in `/tailscale` and `/tailscaled` are installed |
| `GC_PROFILE_PODVM_URL`, `GC_PROFILE_PODVM_SHA256`, `GC_PROFILE_PODVM_IMAGE` | move or mirror the podvm pin used by `measure --only podutils` |
| `TS_API_KEY_FILE`, `TS_AUTH_KEY_FILE` | defaults for `tailscale up --api-key-file` (an API access token or an OAuth client secret) / `--authkey-file` |
| `COLAB_CLI_REQUEST_TIMEOUT` | the official CLI's request timeout, honoured too (a GPU/TPU assign waits at least 600 s whatever it says) |
| `GC_PROFILE_ACCELERATOR_TIMEOUT` | seconds a GPU/TPU assign's POST waits for its reply (default 600, 5-3600); one that runs out is an assign in doubt, reconciled by `ps` |

## Exit codes and JSON

| code | meaning |
| --- | --- |
| 0 | done |
| 1 | refused or failed (not signed in, Colab error, account mismatch, ...) |
| 2 | could not run (bad usage, missing dependency) |
| 130 | interrupted |

`exec`, `sh` and `ssh` exit with the **remote** command's code (as `ssh` does);
their JSON carries it as `remoteExitCode` next to `"ok": true`, which means the
command reached the runtime.

With `--json`, stdout carries exactly one object: `{"ok": true, ...}` with exit code 0, or `{"ok":
false, "exitCode": N, "error": {"reason": "slug", "message": ..., "hint": ...}, ...}` with exit code
N. `ok` and the exit code come from the same place, so they never disagree (exec/sh above are the
one documented exception). A failed command may still carry its data next to the error. An `up` that
assigned a runtime and then failed (`--wait` could not reach its kernel, `--keepalive` could not
start its supervisor: `keepalive_start_failed`, its session could not be saved:
`sessions_write_failed`) names it in `error.details`: `profile`, `name`, `endpoint` and `assigned:
true`, next to whatever details the error has of its own. That part of the contract is stable: a
script can release what it holds (`gc_profile -p PROFILE down ENDPOINT`) whatever the reason.

`ps --all`, `down --all`, `usage --all`, `whoami --all` and `measure` list every row and use
`reason: "partial_failure"` when some rows failed (each row has its own `error`; a single-item
command reports that item's error itself). The sweeps over every profile (`ps --all`, `down
--all-profiles`, `usage --all`, `whoami --all`) list the profiles they skipped as `skippedProfiles`
(`reason: "not_signed_in"`, with `openRuntimes` / `openAssigns` when the ledger still has some open
there) and fail with `no_signed_in_profiles` when no profile is signed in, so a cleanup run with the
wrong `GC_PROFILES_CONFIG` or `HOME` never reports success. `ps --all` and `down --all-profiles`
also fail while a skipped profile has open runtimes or assigns: they may bill, and the sweep could
not look. `ps --json`'s `runtimes` holds only what Colab lists now; never read a runtime's absence
there as "reclaimed". Each runtime gc_profile knows (a local session, or an open `runtime.create` in
the ledger) that the listing lacks is in one of two top-level lists, each item `{profile, name,
endpoint, ...}` (`name` null for an unnamed one): `gone` (this check found it ended: `how` is
`released` or `gone`, `at` when, `pruned` true when it pruned it, false under `--no-prune` for a
session the ledger already has as released or gone) or `unconfirmed` (kept: it may still run;
`reason` is `meter_once`, missing once with the meter agreeing, confirmed gone by a check 3-30 min
after `firstMissAt`; `no_second_signal`; `meter_disagrees`; `still_answers`; `owner`, a live
keep-alive or measurement that records its end, named in `owner`; or `not_checked` under
`--no-prune`).

One gone before this check (pruned by an earlier `ps`, a keep-alive, `exec`) is in neither: the
ledger has its `runtime.release` or `runtime.gone`. The other way round, a runtime Colab lists whose
end the ledger records (a wrong verdict) is in `relisted` (`{profile, name, endpoint, end, endAt,
reopened}`), once: `ps` reopens it in the ledger (`runtime.create`, `purpose: relisted`), so it is
open again and in `runtimes` as any other; `reopened` is false under `--no-prune`.

`tailnetWarning`: the one time gc_profile says that a tailnet node joined
with a key it did not mint (`tailscale up --authkey-file`) may still be in
the tailnet, when it closes that join because the runtime ended (remove the
node in the admin console if the key was not ephemeral; the warning goes to
stderr too, and is not repeated). It is on `down`'s row (released, already
gone, `--forget`, or a leave before the release that found the runtime gone,
also in its `tailscale`), on a `ps` `gone` item, in a `runtime_gone` error's
`details` from `exec`/`sh` and `tailscale down`, and, for a join `ps` closed whose runtime ended
before that check, in `ps`'s top-level `tailnetWarnings` (`{profile, name,
endpoint, tailnetWarning}`). `up NAME` that finds an earlier runtime of
NAME gone carries it in `tailnetWarnings` (`{name, endpoint,
tailnetWarning}`; in an error's `details` if `up` then fails), and
`measure lifetime` that sees its runtime reclaimed in `tailnetWarning` (its
answer and `manifest.json`). A keep-alive that finds its runtime gone (at
its listing check or at its exec) and a `colab --` pass-through, which have
no JSON answer anyone reads, leave such a join open: the next `ps` closes it
and says it (so does a `down` of that same runtime). Branch on `error.reason`, not on the text; an
unexpected failure is `reason: "internal"` (set `GC_PROFILE_DEBUG=1` for the
traceback). `colab` and `ssh` hand the terminal to the official CLI and
return its exit code, so they print no JSON of their own.

Nothing that grants access reaches the answer: the whole JSON object (and
the human output) is scrubbed of runtime proxy tokens, OAuth and Tailscale
credentials, and credentials in URL query strings, as are the ledger, the
keep-alive logs and the measurement files. When the scrubbing changed
anything, the JSON object says so with `"redacted": true` (next to `ok`): an
`exec`/`sh` `stdout` is then not byte for byte what the command printed
(`get` a file for that). Labels (`up --label`) are identifiers, kept as
given.

`down NAME` (or `down ENDPOINT`) of a runtime that is already gone succeeds
with `released: false`, `verifiedGone: true` and `alreadyGone: true`: one
Colab reclaimed or that was released elsewhere (the unassign route answers
404 and two signals agree it is gone), and one `ps`, `exec`/`sh` or its
keep-alive already found gone and pruned, or released before. A name
gc_profile never knew is `session_not_found`.

`up` and `ps` carry `createdAt` (when gc_profile recorded the assignment; a
repeated `up NAME` returns the original time), `ageMinutes`,
`lastActivityAt` (the last `exec`, `sh` or exec keep-alive cycle
gc_profile ran there, or the start or end of a `gc_profile ssh` or `proxy`
session that connected, which goes through Colab's proxy and counts as
activity too (measured); null if none since the assignment),
`lastActivitySource` (`kernel`, `ssh` or `proxy`; null when unknown),
`lastKernelActivityAt` (deprecated: the same value as `lastActivityAt`,
under its name from before SSH counted) and
`expectedReclaimAt`: the later of the two plus 175 min, just before the
earliest reclaim measured after that much kernel idleness (see [Runtimes](#runtimes-ssh-and-keep-alive)).
It is an estimate for planning, not a promise: kernel activity from
elsewhere (a browser, another machine) is not seen; for an adopted
runtime `createdAt` is the adoption; and for a `reconciled` one (a session
whose ledger record was lost, recorded when `ps` or a pass-through found it,
`assignedAt: null` in the ledger) `createdAt` and `ageMinutes` are null, and
so is `expectedReclaimAt` unless gc_profile has seen activity there (then it
counts from that).

### Error reasons

Every `error.reason` gc_profile emits, by where it comes from. A test
(`tests/test_misc.py`) checks this table against the code, both ways.

| where | `error.reason` |
| --- | --- |
| any command | `usage` (exit 2), `internal`, `interrupted`, `config_invalid`, `config_newer`, `config_changed`, `config_write_failed`, `corrupt_file`, `lock_timeout`, `sessions_unreadable`, `sessions_write_failed` (`sessions.gc.json` could not be replaced for 10 s: a scanner or sync client holds it, or the disk is full; after an up that assigned, the answer still names the runtime, which is in the ledger: ps --repair restores its session), `no_profiles`, `profile_not_found`, `profile_ambiguous`, `secret_unreadable`, `secret_unwritable` |
| any command that uses a profile's grant | `auth_required`, `token_revoked`, `token_corrupt`, `account_mismatch`, `oauth_client_blocked`, `network`, `auth_unavailable` (Google's token endpoint answered 5xx or 429: transient, the grant is intact; `up --profiles` fails over), `identity_unavailable` |
| any command that calls Colab | by HTTP status: `unauthorized` (401), `forbidden` (403), `not_found` (404), `conflict` (409), `gone_route` (410), `too_many_assignments` (412), `rate_limited` (429), `unavailable` (502-504), `throttled` (503 HTML or 429 on assign), `accelerator_unavailable` (503 on a GPU/TPU assign: no capacity for that accelerator; the account is not throttled), `provider_error` (any other), `auth_redirect`, `redirected`; by Google's ErrorInfo: `public_api_disabled`, `quota_project_denied`, `scope_insufficient`; by reply: `schema_changed`, `meter_schema_changed`, `unexpected_reply`, `bad_backend` |
| `up` (and `measure`, which assigns too) | `assign_budget_exhausted`, `throttled`, `too_many_assignments`, `assign_in_doubt`, `assign_unexpected`, `assign_timeout`, `bad_shape`, `capacity_or_unavailable`, `invalid_argument`, `session_exists` (a name that differs only in case from one the profile has), `session_exists_different_shape`, `session_exists_different_cpu`, `session_exists_different_accelerator`, `accelerator_unavailable` (no capacity, or backing off locally for 5 min after one: `details.local`), `accelerator_ineligible` (the meter lists it as not eligible for the account; nothing was sent), `cpu_not_matched`, `reroll_release_failed`, `kernel_not_ready`, `listing_inconsistent`, `meter_unavailable`, `gone_unconfirmed`, `bad_keepalive` |
| `ps`, `down` | `listing_unverified`, `listing_inconsistent`, `meter_unavailable`, `assign_in_doubt`, `partial_failure`, `no_signed_in_profiles`, `no_session`, `session_not_found`, `still_listed` (`down --forget` of a listed runtime), `still_answers` (`down --forget` of a runtime whose proxy answers); in a down row: `release_unverified`, `backend_mismatch` |
| `exec`, `sh`, `put`, `get`, `keepalive`, `ssh-config` | `no_session`, `session_not_found`, `session_unnamed`, `runtime_gone`, `gone_unconfirmed`, `kernel_busy`, `kernel_unreachable`, `kernel_lost`, `exec_idle_timeout`, `bad_keepalive`; keepalive start: `keepalive_record_unreadable` (its record does not parse: `keepalive stop NAME` first), `keepalive_start_failed` (exit 1, on every platform: the supervisor exited before it recorded itself, or could not load its code; its log says why, and its record is left stopped, which ps, doctor and keepalive resume treat as one that gave up; one still silent after 30 s is no failure, only a `still starting` warning); keepalive resume: `partial_failure` (each supervisor's row has its own error), and with `--all-profiles` `no_signed_in_profiles`; put and get: `upload_failed`, `upload_source_changed`, `download_failed`, `remote_not_found`, `local_write_failed` |
| `ssh`, its ProxyCommand | `ssh_missing`, `ssh_keygen_failed`, `session_replaced`, `session_not_found`, `sessions_unreadable` |
| `adopt` | `session_exists`, `runtime_not_found`, `not_adoptable` |
| `install` | `uv_missing` (exit 2), `install_failed`, `install_in_use` |
| `token`, `drive` | `scope_missing`, `no_refresh_token`, `token_revoked`, `auth_unavailable`, `network`, `token_mint_failed`; drive setup: `setup_failed`, `drive_unverified`; drive mount, status: `bad_backend`, `drive_consent_required` (its details carry the consent URL and perRuntime true), `drive_consent_timeout` (after `--wait`), `drive_propagation_failed`, `drive_mount_failed`; drive unmount: `drive_unmount_failed`; drive token, up --drive-token: `drive_token_failed` |
| `fetch` | `fetch_failed`, `checksum_mismatch` (the runtime's copy did not match `--sha256`; nothing was replaced) |
| `tailscale` | `tailscale_key_unreadable`, `tailscale_key_invalid`, `tailscale_oauth_failed`, `tailscale_mint_failed`, `unsupported_arch`, `pin_missing`, `pin_unavailable`, `pin_mismatch`, `tailscale_install_failed`, `upload_failed`, `tailscale_join_failed`, `tailscale_leave_failed`, `tailscale_not_running`; from tailscale down (and as tailscale.reason in a gc_profile down row): `tailscaled_gone`, `socket_missing`, `logout_failed`, `logout_timeout`, `kernel_unknown` (a runtime with no local session whose kernel listing could not be read: nothing was run, rather than start a kernel beside the one it may run) |
| `login`, `logout`, `whoami` | `not_interactive`, `email_in_use`, `oauth_client_unreadable`, `oauth_exchange_failed`, `oauth_denied`, `oauth_timeout`, `port_unavailable`, `scope_missing`, `no_refresh_token`, `remote_flow_unsupported`, `no_pending_login`, `pending_login_expired`, `partial_failure`, `no_signed_in_profiles` |
| `add`, `set`, `rename`, `remove`, `import-ag` | `profile_exists`, `profile_dir_exists`, `profile_busy`, `profile_dir_busy`, `rename_failed`, `purge_failed`, `import_source_missing`, `import_source_invalid`, `import_not_found`, `import_ambiguous` |
| `measure` | `run_dir_exists`, `guest_upload_failed`, `session_not_found`, `partial_failure` |
| `usage` | `partial_failure`, `no_signed_in_profiles` |
| `doctor` | `checks_failed` |
| `colab` | `blocked_command` (exit 2), `usage` (an option that changes the sessions file, the OAuth client or the backend), `sessions_unreadable` (new, run, ssh and exec, while the sessions do not parse: `ps --repair`), `session_exists` (new or run with a `-s NAME` the profile has) |
| `skippedProfiles[].reason` (not an error) | `not_signed_in`, `recovery_failed`, and `up --profiles`' failover reasons |

The launchers report a failed environment sync on stderr even with `-q`
(a plain `gc_profile: warning: ...` line, from every launcher, whatever the
arguments), and gc_profile adds it to a `--json` answer's `warnings`
(`env_sync_failed: ...`, first; the launcher hands it over as
`GC_PROFILE_ENV_SYNC_FAILED=1`), but only when the installed packages then
differ from `uv.lock` (`uv sync --check --no-install-project`): the
installed version runs, and new source on old packages fails at import with
nothing else saying why. A sync that failed only because a running gc_profile holds the
project's own (editable) files changes nothing that runs, and is not reported.

---

## Tests

```bash
uv run --frozen --no-sync pytest  # unit tests, offline, never touch ~ or Google
```

Offline means every Python the tests start, too: `tests/offline/` is put
first on `PYTHONPATH`, and its `sitecustomize.py` refuses name lookups and
connections to anything but loopback in launcher children, stand-ins and the
`colab` pass-through, as the pytest process itself does. A test that leaves
a process running (one whose command line names pytest's temporary
directory) fails the session, and the process is ended. The one test that
creates a real process through WMI runs only with `GC_PROFILE_TEST_WMI=1`.

Live checks (sign-in, allocation, SSH, keep-alive, measurements) are recorded
in [measurements/](measurements/README.md). How the pieces fit is in
[docs/internals.md](docs/internals.md).

---

## Files

| path | what |
| --- | --- |
| `gc_profile`, `gc_profile.ps1`, `gc_profile.cmd` | launchers (uv, frozen) |
| `src/gcprofile/` | the CLI |
| `src/gcprofile/guest/` | scripts that run inside a runtime (stdlib only) |
| `tests/` | unit tests |
| `measurements/` | the summary of the recorded live runs |
| [internals](docs/internals.md) | Colab endpoints, auth, isolation, design notes |

It lived in a repository of its own and moved here with its history. The
raw measurement runs and the first build's research stayed behind: they name accounts.

SPDX-License-Identifier: 0BSD
