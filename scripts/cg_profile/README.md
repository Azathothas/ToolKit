# cg_profile

Manages multiple isolated profiles of the Windows ChatGPT/Codex desktop app (`OpenAI.Codex`), one account per profile, from a single PowerShell script.

⚠ **Windows only, and PowerShell 7.5 or later.** `#Requires -Version 7.5` rejects older PowerShell with exit 1; on Linux or macOS under PowerShell 7.5+ it exits 2.
PowerShell 7.5 introduced `ConvertFrom-Json -DateKind`, preventing date-like strings in notes or configuration values from silently mutating on rewrite.

---

## How profile isolation works

The ChatGPT/Codex desktop app splits its state between an Electron/Owl user-data directory and a Codex home directory (`CODEX_HOME`).
Each non-default profile isolates three boundaries simultaneously:

| boundary | default app | isolated profile |
| --- | --- | --- |
| Electron/Owl state (`Local State`, cookies, web cache, single-instance lock) | MSIX-virtualized `%APPDATA%\Codex` | profile folder passed via `--user-data-dir` and `CODEX_ELECTRON_USER_DATA_PATH` |
| Codex state (`auth.json`, `config.toml`, `.codex-global-state.json`, SQLite databases, sessions, logs) | `~/.codex` | profile `.codex` folder passed via `CODEX_HOME` |
| Process environment | caller shell environment | rebuilt from Windows Machine, session, and User blocks, minus scrubbed Codex, OpenAI, and Electron variables |
| Terminal console attachment | inherits parent console when run directly | detached with `ELECTRON_NO_ATTACH_CONSOLE=1`, zero console, and orphaned parent |

The desktop app's `early-bootstrap` overwrites Electron's `userData` path unless `CODEX_ELECTRON_USER_DATA_PATH` is set.
Its `app-server-host` also preserves `CODEX_HOME` across shell environment reloads only when `CODEX_ELECTRON_USER_DATA_PATH` is present.
Passing all three (`--user-data-dir`, `CODEX_ELECTRON_USER_DATA_PATH`, and `CODEX_HOME`) keeps every instance strictly separated.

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

```powershell
pwsh -NoProfile -File scripts/cg_profile/cg_profile.ps1 install
```

`install` copies `cg_profile.ps1` into `~/bin` and writes a companion `cg_profile.cmd` wrapper for `cmd.exe` and the Run dialog.
It never modifies your `PATH` automatically, and tells you whether `~/bin` is already on `PATH`.
Pass `-Destination DIR` to install elsewhere.
Existing shortcuts owned by this configuration are updated to point at the installed path.

Running `install -AddToProfile` writes a `cgp` alias and tab completion block into your PowerShell profile inside `# >>> cg_profile >>>` markers.
Repeated runs update that block in place after backing up the previous profile file.
If the resulting profile fails to parse, `cg_profile` aborts the write without modifying your shell startup file.

## Usage

```powershell
cg_profile set default -Email PRIMARY-EMAIL -Alias primary
cg_profile add work -Email WORK-EMAIL -Alias w
cg_profile w
```

| command | summary |
| --- | --- |
| `cg_profile` or `cg_profile list [-Json]` | show every profile, active PID, Codex home, app data path, and last launch |
| `cg_profile NAME` | launch a profile by name, alias, or email (shorthand for `launch NAME`) |
| `launch NAME -DryRun` | display the resolved executable, arguments, and environment diff without starting the app |
| `launch NAME -Restart -Force` | stop a running instance and its `codex.exe` workers, then start fresh |
| `launch NAME -AllowElevated` | permit launching from an elevated administrator shell |
| `stop NAME [-Force]` | close a profile window cleanly, or terminate its full process tree with `-Force` |
| `add [NAME] -Email E -Alias A` | register a new profile (omitting `NAME` derives one from `-Email`) |
| `set NAME ...` | edit `-Email`, `-Alias`, `-RemoveAlias`, `-SetEnv NAME=VALUE`, `-UnsetEnv`, `-Notes`, `-ProfileArgs`, or folders |
| `alias NAME A1,A2` / `unalias A1` | attach or remove shorthand aliases |
| `rename OLD NEW` | rename a profile entry and migrate its shortcuts |
| `remove NAME [-PurgeData]` | remove a profile entry; `-PurgeData` moves its folders into `.cg-trash` |
| `seed NAME [-SeedFrom default]` | copy safe Codex settings into an isolated profile without copying credentials |
| `discover [-Register]` | locate unregistered profile folders or running instances and optionally add them |
| `show NAME`, `status`, `path NAME` | inspect account status, running processes, console state, and folder paths (`-Json` supported) |
| `shortcut NAME` or `shortcut -All` | create or update Desktop and Start Menu shortcuts for isolated profiles |
| `doctor`, `validate` | run full diagnostics across app, profiles, consoles, and shortcuts, or check config syntax |
| `edit`, `backup`, `restore [N]` | edit a validated copy, take a manual snapshot, or roll back to a backup |
| `help`, `version` | print CLI reference or script version |

### Default profile

`default` represents the stock ChatGPT/Codex desktop installation using MSIX default app data and `~/.codex`.
For standard launches, `cg_profile` activates the MSIX package by its AppUserModelID (`<PackageFamily>!<AppId>`), matching the Windows Start Menu.
That activation keeps the `web\Codex` user-data path and shares the same Dots device identity as Start Menu launches.
When `default` scrubs registry variables, sets custom environment variables, uses `inherit` mode, or launches elevated with `-AllowElevated`, `cg_profile` starts `chatgpt-desktop.exe` with `ChatGPT.exe` in `argv[0]`.
That preserves MSIX package identity and lets Owl read `resources\owl-app.ini` so `default` still opens `web\Codex` instead of `web\chatgpt-desktop`.
Assign an email or alias to it with `cg_profile set default -Email PRIMARY-EMAIL -Alias main`.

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

Credentials, databases, locks, memories, and session histories are blocked at every directory depth, even when passed to `-Include`.
The refusal list covers `auth.json`, `auth.*`, `.auth*`, `.env*`, `*credential*`, `*oauth*`, `*token*`, `*.key`, `*.pem`, `*.sqlite*`, and `*.db*`.
It also blocks `*.lock`, `*.guard`, `.codex-global-state*`, `sessions`, `logs`, `archived_sessions`, `history.jsonl`, `memories`, `sqlite`, `tmp`, `.sandbox`, `worktrees`, `shell_snapshots`, `vendor_imports`, and `models_cache.json`.
Trailing dots, trailing spaces, and path separators are refused, and disk lookup uses long names only so short 8.3 aliases never match blocked files.

### Shortcuts

Each shortcut embeds `-ConfigPath` and `-FromShortcut` so multiple configuration files never collide.
`cg_profile` modifies or removes only shortcuts belonging to the active configuration file and refuses to overwrite foreign shortcuts.
Creating shortcuts from a temporary script path under `%TEMP%` is refused unless `-Force` is passed.

---

## Configuration file

Profiles are stored in `~/.cg_profiles.json` (override with `CG_PROFILES_CONFIG` or `-ConfigPath`).
Sidecar data moves alongside the configuration path as `<configuration>.d`.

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

## Launch mechanics and verification

**App discovery.** Each launch finds the app again. It tries `-AppExe` or `app.exePath` first, then the MSIX execution alias (`chatgpt-desktop.exe`) paired with `OpenAI.Codex` package metadata.
If absent, it falls back to direct MSIX manifest executables, HKCU AppModel registry entries, per-user or machine installs, and running processes.
Clean `default` launches activate the discovered MSIX AppUserModelID through `IApplicationActivationManager`, while isolated profiles launch through `chatgpt-desktop.exe`.

**Detached process tree.** `Start-DetachedProcess` compiles a small P/Invoke helper using `CreateProcessW`:

- **No console:** sets `ELECTRON_NO_ATTACH_CONSOLE=1` and creates the process without a terminal console. Closing the launching terminal neither prints Electron logs into the shell nor sends `CTRL_CLOSE_EVENT` to the desktop app.
- **Orphaned parent:** `launch.via = "cmd"` runs a hidden `cmd.exe /d /v:off /s /c "start ..."` wrapper that exits immediately, breaking the parent-child link against `taskkill /T`. Arguments holding `%`, quotes, or newlines skip `cmd` and launch directly.
- **Job breakaway:** requests `CREATE_BREAKAWAY_FROM_JOB` and falls back cleanly (recording the restriction in `launch.log`) when an enclosing job forbids breakaway.

**Post-launch read-back.** After starting a new instance, `Confirm-Isolation` verifies from the live system that:

1. A main `ChatGPT.exe` process carrying the profile's `--user-data-dir` is running.
2. Fresh files were written inside the profile's `UserDataDir`.
3. Fresh files were written inside the profile's `CodexHomeDir` (unless `default` or `shareCodexHome`).
4. A separate read-only child probe confirms the running PID has no attached console (`State = none`).

**Account detection.** `show` and `doctor` decode non-secret `email`, `chatgpt_plan_type`, `chatgpt_subscription_active_until`, `chatgpt_account_id`, and `chatgpt_user_id` claims from `<codexHomeDir>/auth.json`.
Both commands report `plan_active_until` and warn when a subscription expires within 7 days.
In `doctor`, email mismatches and duplicate `chatgpt_account_id` bindings across isolated profiles trigger warnings without printing raw UUIDs or tokens.

**Process tree cleanup.** `Get-ChatGptInstances` walks descendants of each main `ChatGPT.exe` PID, tracking Chromium utilities, `codex.exe` servers, `codex-code-mode-host.exe`, and `codex-computer-use-swift.exe`.
`stop NAME -Force` stops only that profile's tree without touching other profiles or `CodexSandboxService.OpenAI.Codex`.

---

## Limitations

- `cg_profile` cannot detach a ChatGPT/Codex process started outside the tool; `status`, `doctor`, and focus commands report it so you can restart it detached with `-Restart -Force`.
- Job objects that forbid `BREAKAWAY_OK` prevent breaking out of the caller's job; `cg_profile` logs that fact in `launch.log`.
- `clean` environment mode drops variables set only in the current shell session. Put intentional overrides in `env`.
- Calling through `pwsh -File` or `cg_profile.cmd` delivers comma-separated lists as a single string; `-Alias`, `-RemoveAlias`, `-UnsetEnv`, `-Include`, `alias`, and `unalias` split on commas, while `-AppArgs` and `-ProfileArgs` preserve commas.
- `cg_profile.cmd` invokes the resolved `pwsh` path inside `setlocal DisableDelayedExpansion`; for untrusted programmatic arguments containing batch metacharacters, invoke `pwsh -NoProfile -File cg_profile.ps1` directly.
- Console inspection spawns a brief child `pwsh` process per check to call `AttachConsole` and `GetConsoleProcessList` without detaching your own terminal.

## Sidecar files

| path | contents |
| --- | --- |
| `~/.cg_profiles.json` | profile definitions and launcher settings |
| `~/.cg_profiles.d/backups/` | latest 30 config snapshots, seed backups, and pre-edit PowerShell profile copies |
| `~/.cg_profiles.d/state.json` | disposable last-launched metadata per profile |
| `~/.cg_profiles.d/launch.log` | launch history, job breakaway notes, and verification warnings |
| `~/.cg_profiles.d/icons/chatgpt.ico` | stable shortcut icon copied out of the versioned MSIX package folder |

## Exit codes

- `0` command succeeded
- `1` command refused, validation failed, or `doctor` found problems
- `2` unsupported host or environment precondition missing

Read exit codes unpiped from the process.

---

## Tests

```powershell
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1
```

Offline cases (68 offline, 73 total with `-Live`) run `cg_profile.ps1` in isolated subprocesses against temporary configurations under `.tmp/cg_profile-tests`, never touching `~/.cg_profiles.json`.
Unit cases dot-source the script in a child process and stub native app discovery/launch helpers so every guard runs offline.

```powershell
pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1 -Live -Mutate
```

⚠ **`-Live` starts the real ChatGPT/Codex desktop app with throwaway profiles** on a hidden Win32 desktop (`CreateDesktopW`).
Test windows stay in the background and never steal focus; pass `-ShowWindows` to watch them on the active desktop.
Live cases verify `UserDataDir` and `CODEX_HOME` writes, post-launch read-back, `taskkill /T` survival, and job breakaway.
They also test ConPTY terminal close (`cmd` and `direct`) and clean teardown of all `codex.exe` workers.

`-Mutate` injects single-guard defects into temporary copies of `cg_profile.ps1` and verifies each target case turns red for the expected reason.
The final output line reports fixed machine-readable counters (`cases`, `passed`, `failed`, `skipped`, `mutations`, `proved`, `theatre`, `misfired`, `broken`, `unrun`).
