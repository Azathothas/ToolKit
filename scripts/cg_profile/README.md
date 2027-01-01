# cg_profile

<!-- bridge-docs:begin index -->
Skip these skills for ordinary local work.
Use dot-bridge for worker_spawn. Choose dot-bridge-operator for gateways. Choose dot-bridge-compute for leases, configurations and the tailnet. Use dot-bridge-remote for remote setup. Choose cg-profile for Windows profiles.

Before delegation, check tools/list and bridge_capabilities if available. Verify profile, credits and file roots. Check the confirmed route, fallback, model and effort. Run operator commands on the gateway host. A Dot worker with a container uses its shell.
<!-- bridge-docs:end index -->

One PowerShell script manages isolated Windows ChatGPT Desktop profiles (`OpenAI.Codex`). Each profile has one sign-in. Members of one workspace can use separate profiles.

⚠ **Use PowerShell 7.5 or later on Windows.** Older versions exit with code 1. On Linux or macOS, supported versions exit with code 2.
PowerShell 7.5 introduced `ConvertFrom-Json -DateKind`, preventing date-like strings in notes or configuration values from silently mutating on rewrite.

---

## How profile isolation works

ChatGPT Desktop splits its state between an Electron/Owl user-data directory and a profile home directory (`CODEX_HOME`).
By default, a new profile has its own app data and profile home.

| boundary | default app | isolated profile |
| --- | --- | --- |
| Electron/Owl state (`Local State`, cookies, web cache, single-instance lock) | MSIX-virtualized `%APPDATA%\Codex` | profile folder passed via `--user-data-dir` and `CODEX_ELECTRON_USER_DATA_PATH` |
| Codex state (`auth.json`, `config.toml`, `.codex-global-state.json`, SQLite databases, sessions, logs) | `~/.codex` | profile `.codex` folder passed via `CODEX_HOME` |
| Process environment | caller shell environment | rebuilt from Windows Machine, session, and User blocks, minus scrubbed Codex, OpenAI, and Electron variables |
| Terminal console attachment | inherits parent console when run directly | detached with `ELECTRON_NO_ATTACH_CONSOLE=1`, zero console, and orphaned parent |

The desktop app's `early-bootstrap` overwrites Electron's `userData` path unless `CODEX_ELECTRON_USER_DATA_PATH` is set.
Its `app-server-host` also preserves `CODEX_HOME` across shell environment reloads only when `CODEX_ELECTRON_USER_DATA_PATH` is present.
The launcher passes all three settings for an isolated profile. `-ShareCodexHome` opts into the default Codex state.

Launching through the MSIX execution alias (`chatgpt-desktop.exe`) keeps package identity intact so the primary runtime framework loads cleanly and startup stays fast.

## What remains shared across profiles

These belong to the Windows MSIX package or host services and cannot be separated by per-profile flags.
`cg_profile doctor` reports the same summary.

- `codex://` protocol links and `https://chatgpt.com` App URI links route to the default profile.
- Browser OAuth sign-in returns over `http://localhost:1455/auth/callback` (fallback `1457`) straight to the active profile's `codex.exe`. Sign in one profile at a time so port 1455 does not collide.
- Chrome native messaging (`codex-chrome-native-host.exe`) pairs with one desktop instance at a time.
- Windows sandboxing uses one LocalSystem service (`CodexSandboxService.OpenAI.Codex`) across all profiles.
- Global user skills (`~/.agents/skills`) and runtime caches (`~/.cache/codex-runtimes`, `%LOCALAPPDATA%\OpenAI\Codex`) stay shared; non-default workspaces are automatically scoped under `workspaces\instances\<hash>` by `CODEX_HOME`.
- Windows startup entries and pinned taskbar icons open the default profile. Create dedicated launchers with `cg_profile shortcut NAME`.

---

## Install

Install uv and Git. Use PowerShell 7.5 or later (`winget install --id Microsoft.PowerShell`).

<!-- bridge-docs:begin installation -->
Install the release with `uv tool install --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.2.5#subdirectory=scripts/dot_bridge"`. Preview the upgrade and repairs with `dot_bridge update --dry-run`. Run `dot_bridge update` to upgrade and repair managed profiles. This includes Codex and Claude profiles. Forwarding PATH wrappers identify their launcher with `version --json`.

On Windows, open PowerShell in the folder containing the verified installer. Run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Ref dot-bridge-v0.2.5`.

For Windows release archives and upgrades from 0.2.2, see the [dot_bridge installation guide](../dot_bridge/README.md#install).

A Windows user folder can have non-ASCII letters. Then use the installer from 0.2.1 or later. For a checkout, start at the ToolKit root. Run `uv tool install --python 3.13 ./scripts/dot_bridge`.

0.2.0 changes the `env_*` tools over HTTP. Each call needs an initialized MCP session. Sessionless calls get `session_not_found`. Call `initialize` first. Then send its Mcp-Session-Id header. Stdio is unchanged.

On Windows, `install.ps1` prepares the new version alongside the old one. It leaves open programs running. Restart clients to load the new version. 

Routine cleanup waits at least 24 hours. Explicit uninstall removes idle versions immediately. Close the listed programs. Then run the installer again to retry cleanup.

When install.ps1 reports `publication_deferred`, a launcher is in use. An update waiting for launcher replacement exits with 13. `dot_bridge update --json` reports `finished: true` after a successful update. Previews report `false`. An update that 0.2.4 or an earlier version starts has no such field. It is complete with the new version in `path_version`, `profile_errors: 0` and no `status` of `publication_deferred`.

Preview waiting launchers and their holders with `dot_bridge update --dry-run`. Use `dot_bridge update` while clients and gateways stay running. To roll back, use `dot_bridge update --to TAG`. Launchers forward immediately and finish replacement automatically when free. `dot_bridge version --json` reports any mixed launchers during rollback.

If the 0.2.2 guard refuses, get the verified installer. Use version 0.2.5 or newer. From its folder, run `.\install.ps1 -Ref dot-bridge-v0.2.5`.

An update can replace the first installation in the background. On Linux and macOS, a second update waits for it. Windows updates and rollbacks continue while a launcher is busy. During preparation, retry the printed command after a minute. During rollback, follow the printed recovery instructions.

For running Windows leases, prefer `dot_bridge update` or `install.ps1`. Before a forced uv reinstall, close clients and stop gateways. Stop each home's timer for this installation. Replace PATH_TO_HOME with its full profile directory. `dot_bridge --codex-home "PATH_TO_HOME" compute autostart stop`. On `lease_busy`, inspect the timer before retrying.

A broken launcher may report `ModuleNotFoundError` or `Connection closed`. List the timers in PowerShell. `Get-CimInstance Win32_Process | Where-Object CommandLine -Match 'dot_bridge[.]compute_maintenance' | Format-List ProcessId, CommandLine`. Find the damaged installation's executable. Match its final argument to the full profile directory.

Enter that row's process ID. `$timerProcessId = [int](Read-Host 'Timer process ID')`. Run `Stop-Process -Id $timerProcessId -Confirm`. Repeat for each affected home.

Reinstall with `uv tool install --force --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.2.5#subdirectory=scripts/dot_bridge"`. Restart each affected home's timer. `dot_bridge --codex-home "PATH_TO_HOME" compute autostart check`.
<!-- bridge-docs:end installation -->

Put the uv tool directory first on PATH. Check `dot_bridge version`. Sign in before profile setup.
Before replacing or removing the bridge, finish open work, run `dot_bridge gateway stop` and quit Codex and Claude Code.
If `install.ps1` exits with code 12, close the processes it lists and retry.

After installation or an upgrade, review the preview before running the second command.

```powershell
& (Join-Path (uv tool dir --bin) 'cg_profile.exe') install -DryRun
& (Join-Path (uv tool dir --bin) 'cg_profile.exe') install
```

The [bridge install guide](../dot_bridge/README.md#install) covers bootstraps, single-home MCP setup and removal. The packaged manager points profiles at the installed bridge.

For development, run the checkout directly and keep it in place:

```powershell
pwsh -NoProfile -File scripts/cg_profile/cg_profile.ps1 install -DryRun
pwsh -NoProfile -File scripts/cg_profile/cg_profile.ps1 install
```

The installer checks for uv and ChatGPT Desktop or CLI. It installs the bridge launchers and runs [profile setup](#profile-setup) for each home with `auth.json`.
The stock home is `~/.codex`. With an alternate registry, include `default` explicitly to manage that home. Otherwise launch skips automatic setup there and explicit setup and backend changes refuse. Backend status and previews stay available.

Review the first command's per-profile plan before running the second. `-WhatIf` gives the same preview. To limit both runs, append `-Profile NAME` or `-Profile NAME,OTHER` to each command. Use `default` for a shared home.

**Switching installations.** Install updates the shared launchers and repoints every selected signed-in home's MCP command and any managed provider command to the selected installation. By default that includes all signed-in homes. The preview and install show the count and paths for each move. An MCP `cwd` matching the old launcher folder moves with it. Setup preserves custom working directories.

Running clients keep the old path until restarted. Restart them before removing the old checkout, and keep any checkout still used by other profiles. Identical files report `no change`.

**Claude Code requires one extra step.** For the packaged tool, run `dot_bridge install-mcp --target claude-code --profile NAME`. For checkout shims, use `& "$HOME/bin/dot_bridge.ps1"` in place of `dot_bridge`. Repeat after switching checkouts. Install leaves Claude Code settings alone. Claude Code wiring includes skills and a `CLAUDE.md` hint. Reconnect after updates.

Without a `gateway` object, setup adds MCP workers and keeps your chat provider. Setup stops an unused managed gateway only if its owner still matches. It warns if the active provider uses the gateway or another gateway took over. To use Dot credits for chats, [add a gateway](#loopback-gateway) first.

`install` copies `cg_profile.ps1` into `~/bin` and writes a companion `cg_profile.cmd` wrapper for `cmd.exe` and the Run dialog.
It never modifies your `PATH` automatically, and tells you whether `~/bin` is already on `PATH`.
If necessary, run `& "$HOME/bin/cg_profile.ps1" help` by path. Pass `-Destination DIR` to install both tools elsewhere.

Install updates this configuration's shortcuts for the selected profiles. Packaged shortcuts launch the matching `cg_profile.exe` in the uv tool bin. Checkout shortcuts use PowerShell and the installed script.

Running `install -AddToProfile` writes a `cgp` alias and tab completion block into your PowerShell profile inside `# >>> cg_profile >>>` markers.
Repeated runs update that block in place after backing up the previous profile file.
The write stops if the number of parse errors increases. Existing errors can remain.

## Usage

```powershell
cg_profile add NAME
cg_profile launch NAME
```

Sign in once in the new window. Run `cg_profile setup NAME` after sign-in. Use `cg_profile help` for all options. For programs in a terminal, see [Without the desktop app](#without-the-desktop-app).

| command | summary |
| --- | --- |
| `cg_profile` or `cg_profile list [-Json]` | show every profile, active PID, Codex home, app data path, and last launch |
| `cg_profile NAME` | launch a profile by name, alias, or email (shorthand for `launch NAME`) |
| `launch NAME -NoSetup` | Skip automatic bridge setup for this launch. Set `"setup": "off"` in `profiles.NAME` to skip it on every launch, including shortcuts. The default is `"auto"`. Explicit setup, installation and a configured gateway operate independently. |
| `launch NAME -DryRun` | display the executable, argument count and changed environment names. Both preview and `show` hide argument and environment values |
| `launch NAME -Restart -Force` | stop a running instance and its ChatGPT Desktop app-server processes, then start fresh |
| `launch NAME -AllowElevated` | permit launching from an elevated administrator shell |
| `login NAME [-DeviceAuth]` | sign in without the app, in a browser window with a data folder of its own. The old sign-in stays until the new one is complete |
| `check [NAME...] [-Json]` | ask the service whether each sign-in is valid, with an exit code for each state |
| `run NAME -- COMMAND` | run a program with the home and the variables of the profile, and return its exit code. Without a command it starts the app, as `launch` does |
| `env NAME [-Json]` | print the line that selects the profile home in this PowerShell |
| `stop NAME [-Force]` | close a profile window cleanly, or terminate its full process tree with `-Force` |
| `add [NAME] -Email E -Alias A` | register a new profile (omitting `NAME` derives one from `-Email`) |
| `set NAME ...` | edit `-Email`, `-Alias`, `-RemoveAlias`, `-SetEnv NAME=VALUE`, `-UnsetEnv`, `-Notes`, `-ProfileArgs`, or folders |
| `alias NAME A1,A2` / `unalias A1` | attach or remove shorthand aliases |
| `rename OLD NEW` | rename a profile entry and migrate its shortcuts |
| `remove NAME [-PurgeData]` | remove a profile entry; `-PurgeData` moves its folders into `.cg-trash` |
| `seed NAME [-SeedFrom default]` | copy safe Codex settings into an isolated profile without copying credentials |
| `discover [-Register]` | locate unregistered profile folders or running instances and optionally add them |
| `show NAME`, `status`, `path NAME` | inspect account status, running processes, console state, and folder paths (`-Json` supported) |
| `backend NAME dots\|codex\|status` | switch the profile between Dot credits (its `dot_bridge` gateway) and Codex credits, then restart a running app (see Switching backends) |
| `setup NAME [-DryRun] [-Json]` | update the bridge configuration for one profile without starting the app or its gateway |
| `shortcut NAME` or `shortcut -All` | create or update Desktop and Start Menu shortcuts for isolated profiles |
| `doctor`, `validate` | run full diagnostics across app, profiles, consoles, and shortcuts, or check config syntax |
| `edit`, `backup`, `restore [N]` | edit a validated copy, take a manual snapshot, or roll back to a backup |
| `help`, `version` | print CLI reference or script version |

### Closing and reopening a profile window

Minimize the window when you want to keep a profile on the taskbar. If you close it, run `cg_profile list` to check its PID. Use `cg_profile launch NAME` or the profile's shortcut to reopen it. A running profile keeps its process. If it exited, the launcher starts it again.

The production Windows app in MSIX 26.1215.5372.0 requests the same notification-area icon ID for every profile. The icon count alone cannot tell you which profiles are running. To quit a specific profile, use `cg_profile stop NAME`. If it stays in the background, `cg_profile stop NAME -Force` ends its process tree.

### Without the desktop app

A profile also serves programs in a terminal, such as Codex CLI and `dot_bridge`. The app does not have to be installed. `doctor` reports a missing app as a problem only if a profile has used it.

```powershell
cg_profile add demo -Email demo@example.org
cg_profile login demo
cg_profile run demo -- codex --version
cg_profile env demo
```

`login` starts Codex CLI with a temporary home and opens the sign-in page in Edge, Chrome or Brave. The window has its own data folder, `.login-browser` in the profile home. Only this profile uses it, and it keeps the sign-in of its member. After a refused member the next `login` empties it.

`-Browser EXE` names another browser of that family. `-DeviceAuth` opens no browser and shows an address and a code. `--device-auth` works too.

Until the new sign-in is complete, all programs of the profile keep the old one. Then `login` compares the member and the workspace, and replaces `auth.json` in one step. The rights of the old file stay. It keeps the old file and exits with 1 in these cases:

- The address is not the one of the profile. Change the profile first with `set NAME -Email ADDRESS`.
- Another profile already has this user in this workspace.
- The user or the workspace is not the one from before. `-Force` accepts the change.

`run` removes the variables of another setup (`CODEX_*`, `OPENAI_*` and others) and adds the ones of the profile. `env` prints the line that selects the profile home. Pipe it to `Invoke-Expression` to use it in this window. It does not print the other variables of the profile, because their values can be secret. Behind `pwsh -File` PowerShell refuses `--`. Use the command `cg_profile` there.

`check` reads the quota of each profile that has signed in, through `dot_bridge`. For a schedule, use its exit code:

| Exit code | State | Meaning |
| --- | --- | --- |
| 0 | `ok` | Every sign-in is valid |
| 3 | `sign_in_again` | The service named a key as revoked, or an expired key cannot be renewed although the network works. Run the command in the message. |
| 3 | `never_signed_in` | Only for a profile that you name |
| 1 | `unknown` | The answer does not tell. The message has the reason. |
| 5 | `no_network` | The service did not answer. Nothing is known about the sign-in. |
| 4 | `limit_reached` | The sign-in is valid and the limit for Codex credits is reached |

After one profile without an answer, `check` does not ask for the others. With several profiles, the first line that applies decides, from top to bottom after `ok`.

### Two seats of one workspace

Two users report the same fault. Two members of one workspace were signed in on one PC. One of them lost the sign-in, and each call got HTTP 401. In one case the other member had signed in some hours before. In the other case the sign-ins of both members stayed valid after that.

The cause is not known. Nobody has shown that separate browser windows prevent it.

This order makes a mix-up of the two members visible:

1. Give each profile the address of its member with `set NAME -Email ADDRESS`.
2. Sign in one profile with `login`. Wait for its end, because both use port 1455.
3. Run `check`. It asks the service about both.
4. Sign in the other profile and run `check` again.
5. Let a schedule run `check`. Exit code 3 names the profile that has to sign in again.

`doctor` and `login` repeat the warning when two profiles use one workspace.

### Default profile

`default` represents the stock ChatGPT Desktop installation using MSIX default app data and `~/.codex`.
For standard launches, `cg_profile` activates the MSIX package by its AppUserModelID (`<PackageFamily>!<AppId>`), matching the Windows Start Menu.
That activation keeps the `web\Codex` user-data path and shares the same Dots device identity as Start Menu launches.
When `default` scrubs registry variables, sets custom environment variables, uses `inherit` mode, or launches elevated with `-AllowElevated`, `cg_profile` starts `chatgpt-desktop.exe` with `ChatGPT.exe` in `argv[0]`.
That preserves MSIX package identity and lets Owl read `resources\owl-app.ini` so `default` still opens `web\Codex` instead of `web\chatgpt-desktop`.
Assign an email or alias to it with `cg_profile set default -Email demo@example.org -Alias main`.

Custom folder flags (`-UserDataDir`, `-CodexHomeDir`, `-ShareCodexHome`) are refused on `default`.

### Dots devices and multiple profiles

Each Windows profile stores its Dots local executor UUID in `<userDataDir>\.codex-tpp-local-executor-installation-id`.
Because `default` shares Start Menu activation (`web\Codex`), both entry points reuse one Dots device registration.
Each isolated profile has its own `userDataDir` and registers a separate device named after your computer hostname on first sign-in.
New devices start with `No access` until you grant permission.
Open **Dots -> Devices** in that profile, rename the new device to match the profile, and select **Allow access** for each Dot.

### Removing and purging data

`remove NAME` deletes only the configuration entry and owned shortcuts; profile folders remain on disk so re-adding adopts them.
Adding `-PurgeData` moves the profile folders into a sibling `.cg-trash` directory on the same drive instead of permanently deleting files.
Before moving anything, `cg_profile` confirms the instance is stopped, verifies no protected or shared folder overlaps, and checks that the updated configuration can save.

### Seeding Codex settings

`seed NAME` copies `AGENTS.md`, `skills`, `rules`, and `prompts` from `~/.codex` (or another profile/folder via `-SeedFrom`).
Pass `-Include config.toml` to copy `config.toml` explicitly (it warns because `config.toml` can embed absolute source paths or MCP secrets).
Symlinks and junctions inside the source are never followed during seeding.
Passing `-Force` overwrites existing destination items after saving a backup copy under `~/.cg_profiles.d/backups/seed/`.

The filter checks file names at every depth, including `-Include`. Check custom files for secrets before you copy them.
It blocks `.npmrc`, `.netrc`, `_netrc`, `.pypirc`, `.ssh`, SSH key names such as `id_ed25519` and `id_rsa`, and `config.toml.dot_bridge-backup-*`.
The refusal list covers `auth.json`, `auth.*`, `.auth*`, `.env*`, `*credential*`, `*oauth*`, `*token*`, `*.key`, `*.pem`, `*.sqlite*`, and `*.db*`.
It also blocks `.dot_bridge`, `agents`, `supervise`, `*.lock`, `*.guard`, `.codex-global-state*`, `sessions`, `logs`, `archived_sessions`, `history.jsonl`, `memories`, `sqlite`, `tmp`, `.sandbox`, `worktrees`, `shell_snapshots`, `vendor_imports`, and `models_cache.json`.
Trailing dots, trailing spaces, and path separators are refused, and disk lookup uses long names only so short 8.3 aliases never match blocked files.

### Shortcuts

Each shortcut embeds `-ConfigPath` and `-FromShortcut` so multiple configuration files never collide.
`cg_profile` modifies or removes only shortcuts belonging to the active configuration file and refuses to overwrite foreign shortcuts.
Creating shortcuts from a temporary script path under `%TEMP%` is refused unless `-Force` is passed.

---

## Configuration file

Profiles are stored in `~/.cg_profiles.json` (override with `CG_PROFILES_CONFIG` or `-ConfigPath`).
The sidecar replaces the extension. For example, `work.json` uses `work.d`.

```json
{
  "version": 1,
  "root": "~/cg-profiles",
  "envMode": "clean",
  "scrubEnv": [
    "CODEX_*",
    "OPENAI_*",
    "CHATGPT_*",
    "OWL_*",
    "ELECTRON_*",
    "NODE_OPTIONS",
    "NODE_TLS_REJECT_UNAUTHORIZED",
    "NODE_EXTRA_CA_CERTS",
    "NODE_PATH",
    "SSLKEYLOGFILE"
  ],
  "env": {},
  "app": {
    "exePath": null,
    "extraArgs": []
  },
  "launch": {
    "verifySeconds": 25,
    "via": "cmd"
  },
  "profiles": {
    "default": {
      "email": "PRIMARY-EMAIL",
      "aliases": ["main"]
    },
    "work": {
      "email": "WORK-EMAIL",
      "aliases": ["w"],
      "userDataDir": "~/cg-profiles/work",
      "codexHomeDir": "~/cg-profiles/work/.codex",
      "env": {},
      "args": []
    }
  }
}
```

| field | purpose |
| --- | --- |
| `root` | base directory where `add` creates profile subdirectories |
| `envMode` | `clean` rebuilds Machine, session, and User variables from the registry; `inherit` starts from the caller's shell |
| `scrubEnv` | extra wildcard patterns stripped before launch (built-in Codex, OpenAI, ChatGPT, Electron, and `NODE_OPTIONS` rules always apply) |
| `env` / `profiles.<name>.env` | global or per-profile variables (`null` unsets a variable) |
| `app.exePath` | explicit app executable override when skipping automatic discovery |
| `launch.verifySeconds` | how long post-launch verification waits for process, folder writes, and console checks (`0` disables) |
| `launch.via` | `cmd` starts orphaned through `cmd.exe /c start`; `direct` spawns directly via `CreateProcessW` |
| `profiles.<name>.codexHomeDir` | custom `CODEX_HOME` directory (defaults to `<userDataDir>/.codex`) |
| `profiles.<name>.shareCodexHome` | set `true` to opt into sharing `~/.codex` with the default profile |
| `profiles.<name>.gateway` | the managed `dot_bridge` gateway, described under Loopback gateway |
| `profiles.<name>.delegateEffort` | Dot workers default to `xhigh`. Choose `low`, `medium`, `high`, `xhigh` or `max`. |
| `profiles.<name>.notes` | free text |

### Validation and atomic writes

Every save passes through `Test-Config` and `Save-ConfigText` under a per-configuration cross-process named mutex (`Local\cg_profile-<hash>`):

- Names and aliases accept `[A-Za-z0-9._-]`, must start with an alphanumeric character, cannot end with `.`, and cannot collide with reserved command names.
- Profile names, aliases, and email addresses are globally unique across profiles.
- Profile folders cannot overlap each other, drive roots, network paths, `%APPDATA%`, `%LOCALAPPDATA%`, `~/.codex`, `~/.agents`, `%SystemRoot%`, `WindowsApps`, or `~/.cg_profiles.d`.
- Case-mismatched keys (such as `Root`) and case-colliding environment variable names are refused.
- Launch-managed variables (`CODEX_HOME`, `CODEX_ELECTRON_USER_DATA_PATH`, `CODEX_SQLITE_HOME`, `ELECTRON_NO_ATTACH_CONSOLE`, `ELECTRON_RUN_AS_NODE`) cannot be set in configuration.
- Each write checks the SHA-256 hash on disk before replacing it atomically with `WriteThrough`. It backs up the previous copy (keeping 30) and verifies the written bytes.
- Configurations holding comments or trailing commas are read cleanly, and writes refuse to strip them unless `-Force` is passed.
- Unknown JSON keys are preserved verbatim with ordinal case sensitivity, and newer schema versions stay read-only.

---

## Profile setup

Run `cg_profile setup NAME -DryRun` to preview local changes. Use `cg_profile setup NAME -Json` to apply them and read the result.

Setup pins the Codex MCP entry to the profile home. It refreshes owned client skills and the managed `AGENTS.md` hint. Review warnings for changed guidance or shared folders.
Run `cg_profile doctor` to compare installed content. Reconnect after repairs.

Entries without a tool selection use the default tool set, `workers`. Setup keeps an explicit selection.
Use `dot_bridge --profile NAME install-mcp --tool-set full` to enable the room, project, quota and environment tools.
The full set hides personal account and contact fields by default. For a single call, set `include_personal` to `true` on a tool that offers it.

A new MCP entry requires startup. Setup respects an explicit opt-out. For a shared home, run `cg_profile setup default`.

The profile key `delegateEffort` defaults to `xhigh` for MCP workers. A request can override it.
The gateway key `defaultEffort` applies to provider requests that omit an effort.

| Profile state | What setup does |
| --- | --- |
| No gateway | Keeps the current provider and catalog. Updates an active bridge provider's managed command when the installation changes. |
| Gateway and no provider selection | Selects Dots in own-token mode. Sets up a local catalog with eligible Max entries. |
| Explicit OpenAI or another provider | Keeps that selection. Use [backend](#switching-backends) to switch. |
| Existing bridge provider with a gateway | Keeps its authentication mode and any user catalog. Custom credentials can block automatic setup. |

`launch` runs the local checks before it starts the app. After sign-in, setup can fetch missing catalog rows and prepare online and offline configurations in the background.
Workers can retry missing prerequisites and seed a fork source on first use. Check `bridge_capabilities` for readiness.
See the [bridge guide](../dot_bridge/README.md#operator-diagnostics) for `watch-codex`, `logs review`, `mcp-probe` and `remote-mcp`.

### Provider names in another home

If the CLI reports an empty provider name, run `dot_bridge doctor` with the affected home selected.
Routine launch setup preserves existing provider settings and can show a repair notice.
Run `dot_bridge post-install` for that home to repair a missing or blank name. Updates also repair it.

For a home without that table, remove unused provider overrides from the command.
If you need partial overrides, include `-c model_providers.dot_bridge.name="Dot_Bridge"` as well.
A parent folder's configuration may not supply the name. Selecting a different provider still leaves the overrides in place.

## Loopback gateway

Run `cg_profile edit`. Add this field inside `profiles.NAME`, including `profiles.default` for the stock home. Save the file and run `cg_profile validate`. Then use `cg_profile backend NAME dots` to select the bridge. A missing or null `gateway` selects MCP-only setup.

`cg_profile backend NAME dots` runs `dot_bridge use dots` for the profile's home and port. See [Switching backends](#switching-backends) for the alternatives.
Use a separate loopback port per profile. A profile with `shareCodexHome` cannot have a gateway, and a secondary profile needs its own Codex home.
Review the [room history rules](../dot_bridge/README.md#security) before you select a room route.

```json
{"gateway":{"mode":"worker","port":18426,"fallback":"none"}}
```

### Modes

The gateway defaults to Dot credits. A Codex-credit route requires explicit permission. A fallback never selects it.

| `mode` | route |
| --- | --- |
| `worker` | a forked Dot worker per conversation, with the requested model, effort and context window, on Dot credits. The default when `mode` is omitted |
| `room` | the persistent Dot room, on Dot credits; the model, effort and window are not sent. `dots-only` is a deprecated alias that validation warns about |
| `subagent` | an `aeon_child` thread on Codex credits. Refused unless `allowCodexCredits` is `true` |

### Keys

Validation rejects unknown keys. Each gateway requires a port.

| key | accepted | meaning |
| --- | --- | --- |
| `mode` | `worker`, `room`, `subagent` | the route above |
| `port` | integer <!--fact:gateway.port_min-->1024<!--/fact--> to <!--fact:gateway.port_max-->65535<!--/fact-->, required | loopback port |
| `fallback` | `none`, `room`; must differ from `mode` | plane used when the first one refuses; default `none`. `subagent` is refused: a fallback never spends Codex credits |
| `allowCodexCredits` | `true`, `false` | the explicit opt-in for `mode: subagent`, passed to the gateway as `--allow-codex-credits`; default `false`. It also lets the gateway honour `x-dot-bridge-plane: subagent` and the Codex-credit `/mcp` tools |
| `maxBodyMiB` | integer 1 to <!--fact:gateway.max_body_mib_max-->256<!--/fact--> | request body cap |
| `rateLimitPerMinute` | integer 1 to <!--fact:gateway.rate_limit_max-->6000<!--/fact--> | requests per minute |
| `defaultModel` | model slug: letters, digits, `.` `_` `:` `/` `-`, up to 128 characters | model for requests that name none |
| `defaultEffort` | `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, `persistent` | effort for requests that name none |
| `defaultContextWindow` | integer of at least <!--fact:agents.server_context_window_min-->32000<!--/fact--> | override the advertised and default window. Otherwise each model uses its catalog maximum, falling back to <!--fact:agents.context_window_fallback-->872000<!--/fact--> |
| `workerStrategy` | one of `prewarm_orbit`, `fork`, `fork_full`, `direct_source`, `worker_tool_create`, or a list tried in order, with no repeats | Both fork strategies require empty history or one verified seed turn, even in an explicit list. |
| `workerMax` | integer 1 to <!--fact:gateway.worker_max_max-->64<!--/fact--> | worker turns running at once |
| `workerSpares` | integer 0 to <!--fact:gateway.worker_spares_max-->4<!--/fact--> | warm spare workers |
| `workerSubagents` | `client`, `worker` | where Codex sub-agents run: in the client, or natively in the worker |
| `workerEnvironment` | `none`, `managed` | For read-only PC access run `dot_bridge serve --worker-environment pc_readonly --worker-pc-root PATH` separately. |
| `exposeCloudModels` | `true`, `false` | adds `<slug>-cloud` catalog entries |
| `exposeMaxModels` | `true` (default), `false` | shows Max entries for models that offer `max` |
| `usagePassthrough` | `true`, `false` | experimental, off by default even with `-SignedIn` |

### Lifecycle

- `launch` checks the provider wiring, then starts the gateway before the app. An explicit OpenAI selection skips the gateway. The stock profile can also request a token from the Start menu or taskbar. Use a profile shortcut for an isolated home.
- The launcher restarts a gateway with old settings when the profile is idle. For a running profile, `launch NAME -Restart` stops the instance, applies the new gateway settings and starts the app.
- The managed provider calls the absolute launcher with `--codex-home HOME gateway token`. It reads the saved settings under a lock and verifies gateway health. It can start a stopped gateway or replace an unhealthy managed child. The only stdout is the bearer. Codex reads the new token after rotation. No `DOT_BRIDGE_HTTP_TOKEN` export is needed.
- The owner-only token lives in `<home>/.dot_bridge/managed-token.txt`. Stop the gateway before `gateway start --rotate-token`. Update any client using a static bearer.
- A healthy gateway continues serving active requests. A pending update takes effect after five idle seconds with no requests in flight.
- `status` prints `MODE (fallback F) port P` and `healthy`, `UNHEALTHY` or `stopped`. `status -Json` returns the same object.
  - An active opt-in adds `, Codex credits enabled`.
  - Changed profile keys add `, settings changed: restart to apply`.
- `doctor` fails when the provider is not wired, or the gateway is unhealthy while an instance runs. It warns when the settings changed. `validate` warns that `dots-only` is deprecated.
- `stop NAME` stops the app, then the gateway. The gateway stop is skipped under `-WhatIf`. The gateway also stops when the app has already exited.
- The gateway keeps its state, lease, token and request log (`gateway-access.jsonl`) under `.dot_bridge` in the profile's Codex home.

To remove the gateway, stop the profile first, set `gateway` to `null`, then run `dot_bridge --codex-home HOME install-provider --uninstall`.

### Switching backends

Check the current selection and preview a switch before you apply it.

```powershell
cg_profile backend NAME status
cg_profile backend NAME dots -DryRun
```

Choose one target for `cg_profile backend NAME status`. A switch can restart a running app.

| backend | what the app uses | Send in the app |
| --- | --- | --- |
| `dots` or `dots -OwnToken` | the gateway's own token, `usage_url` and eligible `-max` picker entries | follows Dot quota |
| `dots -SignedIn` | the profile's ChatGPT login | follows the Codex account by default |
| `codex` | the built-in provider on Codex credits. The `dot_bridge` provider table is kept, so `backend NAME dots` switches back. Choosing it is the explicit choice of Codex credits | follows the Codex account |

- A backend switch writes a timestamped backup beside `config.toml` before each change. Repeating the same switch leaves the file in place.
- `dots` requires a gateway. With the app closed, the switch starts the gateway. A provider or gateway settings change restarts a running app by default.
- `-NoRestart` saves the change without starting the gateway or restarting the app. Use `cg_profile launch NAME -Restart` to apply it to a running app.
- `codex` restarts a running app the same way. A launch of a profile on the `codex` backend does not start its gateway.
- `-DryRun` shows the switch without changing anything. `status` (also the default when no backend is named) prints the current backend.
- `status` shows a `Backend` column, and `doctor` names each gateway profile's backend.
- Own-token mode turns off Remote Control and other account-linked features. Use `cg_profile backend NAME codex` to return to the built-in provider.
- ⚠ Keep `gateway.usagePassthrough` off. This experimental signed-in relay can break workspace loading and block Send. `TOOL-58` records the live failure.
- Only a healthy, matching gateway gets `CODEX_API_BASE_URL=http://127.0.0.1:PORT/backend-api` in the app environment. Both authentication modes require a healthy provider with matching billing settings. If only the optional usage relay is unavailable, signed-in launch warns and uses the normal backend-api endpoint. The [bridge guide](../dot_bridge/README.md#chatgpt-desktop-acceptance) covers Max entries, WebSockets and remote control.

## Launch mechanics and verification

**App discovery.** Each launch finds the app again. It tries `-AppExe` or `app.exePath` first, then the MSIX execution alias (`chatgpt-desktop.exe`) paired with `OpenAI.Codex` package metadata.
If absent, it falls back to direct MSIX manifest executables, HKCU AppModel registry entries, per-user or machine installs, and running processes.
Clean `default` launches activate the discovered MSIX AppUserModelID through `IApplicationActivationManager`, while isolated profiles launch through `chatgpt-desktop.exe`.

**Detached process tree.** `Start-DetachedProcess` compiles a small P/Invoke helper using `CreateProcessW`:

- **No console:** sets `ELECTRON_NO_ATTACH_CONSOLE=1` and creates the process without a terminal console. Closing the launching terminal neither prints Electron logs into the shell nor sends `CTRL_CLOSE_EVENT` to the desktop app.
- With `launch.via = "cmd"`, a hidden `cmd.exe /d /v:off /s /c "start ..."` wrapper exits immediately. This breaks the parent link for `taskkill /T`. Arguments containing percent signs, quotes or newlines bypass the wrapper.
- **Job breakaway:** requests `CREATE_BREAKAWAY_FROM_JOB` and falls back cleanly (recording the restriction in `launch.log`) when an enclosing job forbids breakaway.

**Post-launch read-back.** After starting a new instance, `Confirm-Isolation` verifies from the live system that:

1. Match the main process by `--user-data-dir`. The default process can omit that override.
2. Check recent writes in `UserDataDir` for nondefault profiles.
3. Fresh files were written inside the profile's `CodexHomeDir` (unless `default` or `shareCodexHome`).
4. A separate read-only child probe confirms the running PID has no attached console (`State = none`).

`-NoVerify` skips this check. Some failures produce warnings. Read the launch log.

**Account detection.** `show` and `doctor` decode non-secret `email`, `chatgpt_plan_type`, `chatgpt_subscription_active_until`, `chatgpt_account_id`, and `chatgpt_user_id` claims from `<codexHomeDir>/auth.json`.
Both commands report `plan_active_until` and warn when a subscription expires within 7 days.
In `doctor`, email mismatches and duplicate `chatgpt_account_id` bindings across isolated profiles trigger warnings without printing raw UUIDs or tokens.

**Process tree cleanup.** `Get-ChatGptInstances` walks descendants of each main `ChatGPT.exe` PID, tracking Chromium utilities, `codex.exe` servers, `codex-code-mode-host.exe`, and `codex-computer-use-swift.exe`.
`stop NAME -Force` stops only that profile's tree without touching other profiles or `CodexSandboxService.OpenAI.Codex`.

---

## Limitations

- `cg_profile` cannot detach a ChatGPT/Codex process started outside the tool; `status` and `doctor` report it so you can restart it detached with `-Restart -Force`.
- Job objects that forbid `BREAKAWAY_OK` prevent breaking out of the caller's job; `cg_profile` logs that fact in `launch.log`.
- `clean` environment mode drops variables set only in the current shell session. Put intentional overrides in `env`.
- `pwsh -File cg_profile.ps1 run NAME -- COMMAND` fails, because PowerShell refuses `--` there. The commands `cg_profile` and `cg_profile.cmd` pass it on.
- `pwsh -File` and `cg_profile.cmd` pass comma-separated lists as one string.
  - `-Alias`, `-RemoveAlias`, `-UnsetEnv`, `-Include`, `alias` and `unalias` split on commas.
  - `-AppArgs` and `-ProfileArgs` preserve commas.
- `cg_profile.cmd` invokes the resolved `pwsh` path inside `setlocal DisableDelayedExpansion`; for untrusted programmatic arguments containing batch metacharacters, invoke `pwsh -NoProfile -File cg_profile.ps1` directly.
- Console inspection spawns a brief child `pwsh` process per check to call `AttachConsole` and `GetConsoleProcessList` without detaching your own terminal.

## Sidecar files

| path | contents |
| --- | --- |
| `~/.cg_profiles.json` | profile definitions and launcher settings |
| `~/.cg_profiles.d/backups/` | latest 30 config snapshots, seed backups, and pre-edit PowerShell profile copies |
| `~/.cg_profiles.d/state.json` | disposable last-launched metadata per profile |
| `~/.cg_profiles.d/launch.log` | launch history, job breakaway notes, and verification warnings |
| `.login-browser/` in the profile home | browser data of `login`. You can delete it when that browser is closed. |
| `.login-home-*/` in the profile home | a sign-in that is not complete. `login` removes it at its end. After a crash the next `login` does. |
| `~/.cg_profiles.d/icons/chatgpt.ico` | stable shortcut icon copied out of the versioned MSIX package folder |

## Exit codes

- `0` command succeeded
- `1` PowerShell below 7.5, command refused, validation failed, or `doctor` found problems
- `2` unsupported host or environment precondition missing
- `3`, `4`, `5` states of `check` (see Without the desktop app)
- `run` returns the exit code of the command

Read exit codes unpiped from the process.

---

## Tests

```powershell
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1
```

`tests/SignIn.Tests.ps1` covers `login`, `check`, `run` and `env` with stand-ins for Codex CLI, the browser and `dot_bridge`. No test signs in.

The offline suite skips cases that require `-Live`. See `TOOL-57` for the measured results.
The harness runs `cg_profile.ps1` in isolated subprocesses with temporary configurations under `.tmp/cg_profile-tests`.
Unit cases dot-source the script in a child process and stub native app discovery/launch helpers so every guard runs offline.

```powershell
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1 -Live -Mutate
```

⚠ **`-Live` starts the real ChatGPT Desktop with throwaway profiles** on a hidden Win32 desktop (`CreateDesktopW`).
Test windows stay in the background and never steal focus; pass `-ShowWindows` to watch them on the active desktop.
Live cases verify `UserDataDir` and `CODEX_HOME` writes, post-launch read-back, survival of a verified terminal tree kill, and job breakaway.
They also test ConPTY terminal close (`cmd` and `direct`) and clean teardown of all `codex.exe` workers.

`-Mutate` injects single-guard defects into temporary copies of `cg_profile.ps1` and verifies each target case turns red for the expected reason.
The final output line reports fixed machine-readable counters (`cases`, `passed`, `failed`, `skipped`, `mutations`, `proved`, `theatre`, `misfired`, `broken`, `unrun`).

<!-- bridge-docs:begin profile -->
## Profile reference

PowerShell binds the parameters first. The table shows the options each handler consumes. An unknown command selects launch by name, alias or email.

Use `-ConfigPath` for a separate registry. Use `-AppExe` to select the executable. Only install accepts `-Profile`.

### Profile add

Register a profile. `add [NAME] [-Email E] [-Alias A] [-UserDataDir DIR] [-CodexHomeDir DIR \| -ShareCodexHome] [-SetEnv K=V] [-ProfileArgs ARGS] [-Notes TEXT] [-SeedFrom SRC]`. Aliases include `create, new`.

```powershell
cg_profile add demo -Email demo@example.org -WhatIf
```

### Profile alias

Add shorthand names. `alias PROFILE ALIAS... or -Alias A`.

```powershell
cg_profile alias demo blue -WhatIf
```

### Profile backend

Show or switch ChatGPT Desktop's model provider: dots (profile gateway; Dot credits by default) or codex (its own OpenAI model provider; your plan's Codex quota). A switch can restart the app. `backend PROFILE [status (default)\|dots\|codex] [-OwnToken \| -SignedIn] [-NoRestart] [-DryRun] [-Json]`.

```powershell
cg_profile backend demo status -Json
```

### Profile backup

Save a profiles file backup. `backup`.

```powershell
cg_profile backup -WhatIf
```

### Profile check

Ask the service whether each sign-in is valid. Exit codes: 3 sign in, 4 limit, 5 no network. `check [PROFILE...] [-Json]`.

```powershell
cg_profile check demo -Json
```

### Profile discover

Find existing profile folders (adopt is the same command). `discover [-Register]`. Aliases include `adopt`.

```powershell
cg_profile discover
```

### Profile doctor

Check isolation, bridge wiring, skills and the instruction block, profile gateway health, model provider, sign-in and plan expiry. `doctor`.

```powershell
cg_profile doctor
```

### Profile edit

Validate edits before saving. `edit`.

```powershell
cg_profile edit -WhatIf
```

### Profile env

Print the line that selects the profile home in PowerShell. `env PROFILE [-Json]`.

```powershell
cg_profile env demo -Json
```

### Profile help

Show command help. `help`. Aliases include `?`.

```powershell
cg_profile help
```

### Profile install

Install launchers and update MCP for selected signed-in profiles. Update the model provider only for profiles using the Dot gateway. `install [-Profile NAMES] [-Destination DIR] [-AddToProfile [-FunctionName NAME]] [-DryRun]`.

```powershell
cg_profile install -Profile demo -DryRun
```

### Profile launch

Start the profile's instance: run setup if due, start the configured gateway when the profile selects dots, then the app. `launch PROFILE [-Restart [-Force]] [-DryRun] [-NoVerify] [-NoSetup] [-AppArgs ARGS] [-AllowElevated] [-FromShortcut]`. Aliases include `open, start`.

```powershell
cg_profile launch demo -DryRun
```

### Profile list

Show profiles and running instances. `list [-Json]`. Aliases include `ls`.

```powershell
cg_profile list -Json
```

### Profile login

Sign in without the app, in a separate browser window. The old sign-in stays until the new one is complete. `login PROFILE [-DeviceAuth \| -Browser EXE] [-CodexExe EXE] [-Force]`.

```powershell
cg_profile login demo -WhatIf
```

### Profile path

Show profile folders. `path PROFILE [-Json]`.

```powershell
cg_profile path demo
```

### Profile remove

Unregister a profile. `remove PROFILE [-PurgeData [-Force]]`. Aliases include `delete, rm`.

```powershell
cg_profile remove trial -WhatIf
```

### Profile rename

Rename the profile and update shortcuts. `rename OLD NEW`. Aliases include `mv`.

```powershell
cg_profile rename demo trial -WhatIf
```

### Profile restore

List profiles file backups, or restore one. `restore [N \| FILE] (list if omitted)`.

```powershell
cg_profile restore
```

### Profile run

Run a program with the profile's home and variables. Returns its exit code. Without a command it starts the app. `run PROFILE -- COMMAND [ARGS]`.

```powershell
cg_profile run demo -- codex --version
```

### Profile seed

Copy selected safe settings. `seed PROFILE [-SeedFrom SRC] [-Include ITEMS] [-Force]`.

```powershell
cg_profile seed demo -WhatIf
```

### Profile set

Change profile settings. `set PROFILE [-Email E] [-Alias A] [-RemoveAlias A] [-SetEnv K=V] [-UnsetEnv K] [-ProfileArgs ARGS] [-Notes TEXT] [-UserDataDir DIR -Force] [-CodexHomeDir DIR \| -ShareCodexHome \| -IsolateCodexHome]`. Aliases include `update`.

```powershell
cg_profile set demo -Notes review -WhatIf
```

### Profile setup

Update this profile's bridge wiring and profile gateway settings without starting the app or its gateway. `setup PROFILE [-DryRun] [-Json]`.

```powershell
cg_profile setup demo -DryRun
```

### Profile shortcut

Manage launch shortcuts. `shortcut PROFILE \| -All [-Location Desktop\|StartMenu\|Both] [-Remove] [-Force]`.

```powershell
cg_profile shortcut demo -WhatIf
```

### Profile show

Show the profile's folders, signed-in email, plan and plan expiry. `show PROFILE [-Json]`. Aliases include `info`.

```powershell
cg_profile show demo -Json
```

### Profile status

List running instances with their profile gateway and model provider. `status [-Json]`. Aliases include `ps`.

```powershell
cg_profile status -Json
```

### Profile stop

Close a running instance and stop its profile gateway (other clients using that gateway lose it). `stop PROFILE [-Force]`.

```powershell
cg_profile stop demo -WhatIf
```

### Profile unalias

Remove aliases across all profiles. `unalias ALIAS... (search all profiles)`.

```powershell
cg_profile unalias blue -WhatIf
```

### Profile validate

Check configuration. `validate`.

```powershell
cg_profile validate
```

### Profile version

Show version and schema. `version`.

```powershell
cg_profile version
```

| Parameter | Declaration |
| --- | --- |
| `-Command` | `[Parameter(Position = 0)][string]$Command` |
| `-Target` | `[Parameter(Position = 1)][string]$Target` |
| `-Rest` | `[Parameter(Position = 2, ValueFromRemainingArguments)][string[]]$Rest` |
| `-Email` | `[string]$Email` |
| `-Alias` | `[string[]]$Alias` |
| `-RemoveAlias` | `[string[]]$RemoveAlias` |
| `-UserDataDir` | `[string]$UserDataDir` |
| `-CodexHomeDir` | `[string]$CodexHomeDir` |
| `-ShareCodexHome` | `[switch]$ShareCodexHome` |
| `-IsolateCodexHome` | `[switch]$IsolateCodexHome` |
| `-SetEnv` | `[object[]]$SetEnv` |
| `-UnsetEnv` | `[string[]]$UnsetEnv` |
| `-ProfileArgs` | `[string[]]$ProfileArgs` |
| `-Notes` | `[string]$Notes` |
| `-SeedFrom` | `[string]$SeedFrom` |
| `-Include` | `[string[]]$Include` |
| `-AppArgs` | `[string[]]$AppArgs` |
| `-Location` | `[ValidateSet('Desktop', 'StartMenu', 'Both')][string]$Location = 'Both'` |
| `-Destination` | `[string]$Destination` |
| `-InstallProfile` | `[Alias('Profile')][string[]]$InstallProfile` |
| `-FunctionName` | `[string]$FunctionName = 'cgp'` |
| `-AppExe` | `[string]$AppExe` |
| `-CodexExe` | `[string]$CodexExe` |
| `-Browser` | `[string]$Browser` |
| `-ConfigPath` | `[string]$ConfigPath` |
| `-Restart` | `[switch]$Restart` |
| `-Force` | `[switch]$Force` |
| `-DryRun` | `[switch]$DryRun` |
| `-NoVerify` | `[switch]$NoVerify` |
| `-NoSetup` | `[switch]$NoSetup` |
| `-Json` | `[switch]$Json` |
| `-PurgeData` | `[switch]$PurgeData` |
| `-Remove` | `[switch]$Remove` |
| `-AddToProfile` | `[switch]$AddToProfile` |
| `-All` | `[switch]$All` |
| `-Register` | `[switch]$Register` |
| `-AllowElevated` | `[switch]$AllowElevated` |
| `-SignedIn` | `[switch]$SignedIn` |
| `-OwnToken` | `[switch]$OwnToken` |
| `-NoRestart` | `[switch]$NoRestart` |
| `-DeviceAuth` | `[switch]$DeviceAuth` |
| `-FromShortcut` | `[switch]$FromShortcut` |

Common parameters include `-Verbose, -Debug, -ErrorAction, -WarningAction, -InformationAction, -ProgressAction, -ErrorVariable, -WarningVariable, -InformationVariable, -OutVariable, -OutBuffer, -PipelineVariable, -WhatIf, -Confirm`.

| Configuration | Keys or accepted values |
| --- | --- |
| `TopKeys` | `version, root, envMode, scrubEnv, env, app, launch, profiles` |
| `AppKeys` | `exePath, extraArgs` |
| `LaunchKeys` | `verifySeconds, via` |
| `ProfileKeys` | `email, aliases, userDataDir, codexHomeDir, shareCodexHome, env, args, gateway, delegateEffort, setup, notes` |
| `GatewayKeys` | `mode, port, fallback, maxBodyMiB, rateLimitPerMinute, defaultModel, defaultEffort, defaultContextWindow, workerStrategy, workerMax, workerSpares, workerSubagents, workerEnvironment, exposeCloudModels, allowCodexCredits, usagePassthrough, exposeMaxModels` |
| `GatewayModes` | `worker, room, subagent` |
| `GatewayFallbacks` | `none, room` |
| `GatewayStrategies` | `prewarm_orbit, fork, fork_full, direct_source, worker_tool_create` |
| `GatewaySubagents` | `client, worker` |
| `GatewayEnvironments` | `none, managed` |
| `GatewayEfforts` | `low, medium, high, xhigh, max, ultra, persistent` |

| Gateway setting | Forwarded flag |
| --- | --- |
| `defaultContextWindow` | `--default-context-window` |
| `defaultEffort` | `--default-effort` |
| `defaultModel` | `--default-model` |
| `fallback` | `--fallback` |
| `maxBodyMiB` | `--max-body-mib` |
| `rateLimitPerMinute` | `--rate-limit-per-minute` |
| `workerEnvironment` | `--worker-environment` |
| `workerMax` | `--worker-max` |
| `workerSpares` | `--worker-spares` |
| `workerSubagents` | `--worker-subagents` |

All forwarded bridge options include `--allow-codex-credits, --codex-home, --default-context-window, --default-effort, --default-model, --dest, --docs-only, --dry-run, --expected-owner, --expose-cloud-models, --fallback, --if-unused, --json, --max-body-mib, --mode, --network, --no-max-models, --no-usage-passthrough, --owner-only, --port, --rate-limit-per-minute, --setup-plan, --signed-in, --usage-passthrough, --worker-environment, --worker-max, --worker-spares, --worker-strategy, --worker-subagents`.
<!-- bridge-docs:end profile -->
