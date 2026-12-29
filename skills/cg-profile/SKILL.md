---
name: cg-profile
description: "Create and isolate Windows ChatGPT profiles, select a backend, set up MCP, install launchers, recover settings and verify shortcuts."
---
<!-- bridge-sha256: PinnedSha256=59f19a46501884d49b53996471c974a9971e07078d6d92ee7bfb88ad85f81f2b -->

# cg-profile

Skip these skills for ordinary local work.
Use dot-bridge for worker_spawn. Choose dot-bridge-operator for gateways. Choose dot-bridge-compute for leases, configurations and the tailnet. Use dot-bridge-remote for remote setup. Choose cg-profile for Windows profiles.

Before delegation, check tools/list and bridge_capabilities if available. Verify profile, credits and file roots. Check the confirmed route, fallback, model and effort. Run operator commands on the gateway host. A Dot worker with a container uses its shell.

Install the release with `uv tool install --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.2.1#subdirectory=scripts/dot_bridge"`. Preview the upgrade and repairs with `dot_bridge update --dry-run`. Run `dot_bridge update` to upgrade and repair managed profiles. This includes Codex and Claude profiles. Forwarding PATH wrappers identify their launcher with `version --json`.

On Windows, take the current installer. Select a release with `install.ps1 -Ref dot-bridge-v0.2.1`. A Windows user folder can have non-ASCII letters. Then use the installer from 0.2.1 or later. For a checkout, start at the ToolKit root. Run `uv tool install --python 3.13 ./scripts/dot_bridge`.

0.2.0 changes the `env_*` tools over HTTP. Each call needs an initialized MCP session. Sessionless calls get `session_not_found`. Call `initialize` first. Then send its Mcp-Session-Id header. Stdio is unchanged.

On Windows, `install.ps1` prepares the new version alongside the old one. It leaves open programs running. Restart clients to load the new version. 

Cleanup waits at least 24 hours. It can leave files in use. Close the listed programs. Then run the installer again to retry cleanup.

When install.ps1 reports `publication_deferred`, a launcher is in use. Close the programs listed and rerun the installer or `dot_bridge update`. `dot_bridge version --json` reports any mixed launchers during rollback.

An update can replace the first installation in the background. On Linux and macOS, a second update waits for it. On Windows, the second update changes nothing. Repeat the printed command after a minute. Close any programs that it names.

For running Windows leases, prefer `dot_bridge update` or `install.ps1`. Before a forced uv reinstall, close clients and stop gateways. Stop each home's timer for this installation. Replace PATH_TO_HOME with its full profile directory. `dot_bridge --codex-home "PATH_TO_HOME" compute autostart stop`. On `lease_busy`, inspect the timer before retrying.

A broken launcher may report `ModuleNotFoundError` or `Connection closed`. List the timers in PowerShell. `Get-CimInstance Win32_Process | Where-Object CommandLine -Match 'dot_bridge[.]compute_maintenance' | Format-List ProcessId, CommandLine`. Find the damaged installation's executable. Match its final argument to the full profile directory.

Enter that row's process ID. `$timerProcessId = [int](Read-Host 'Timer process ID')`. Run `Stop-Process -Id $timerProcessId -Confirm`. Repeat for each affected home.

Reinstall with `uv tool install --force --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.2.1#subdirectory=scripts/dot_bridge"`. Restart each affected home's timer. `dot_bridge --codex-home "PATH_TO_HOME" compute autostart check`.

Put the directory from `uv tool dir --bin` first on PATH. Check `dot_bridge version`. Run `dot_bridge post-install --dry-run` for each CLI home. Review the plan. Run `dot_bridge post-install`. Restart running gateways and affected clients.

Use `dot_bridge --help` or `cg_profile help`.

dot_bridge needs Codex CLI 0.177.4 or newer. Check with `codex --version`. Package managers such as winget can lag behind. `dot_bridge post-install` checks the available versions.

- `DOT_BRIDGE_CODEX_BIN` or `DOT_RECORDER_CODEX` pins the binary. An outdated pin stops setup. Update that binary or unset the pin. Run `dot_bridge post-install` again.
- Without a pin, setup reuses the newest compatible binary it finds.
- If no binary exists, setup downloads a private copy without asking.
- If all unpinned copies are old, setup asks before downloading. Use `--yes` to accept. Declining stops setup with `Upgrade declined.` and exit 1.

Setup downloads Codex CLI 0.177.4 from GitHub (`openai/codex`). It verifies the SHA-256 digest. Windows uses `%LOCALAPPDATA%/DotBridge/tools/codex.exe`. Unix uses `~/.local/share/dot-bridge/tools/codex` by default. If you set `XDG_DATA_HOME`, Unix uses `$XDG_DATA_HOME/dot-bridge/tools/codex`.

The default provider display name is "Dot Bridge". Monthly estimates use the API list price for the same tokens. Each measured prompt is priced at its context tier. `DOT_BRIDGE_PRICING_BASIS=base` restores the original ChatGPT Desktop rate basis. This estimate is for display only. Dot credits pay for Dot work. The estimate gives no remaining balance.

## Windows and PowerShell 7.5 or later

Before an upgrade or removal, finish open work, run `dot_bridge gateway stop` and quit Codex and Claude Code.
If `install.ps1` exits with code 12, close the listed processes and retry.

Run `cg_profile list -Json`. Use the name, email or alias as launch shorthand.
Create an isolated profile with `cg_profile add demo`. Preview `cg_profile launch demo -DryRun`.

The preview masks argument and environment values. Launch, sign in and run `cg_profile setup demo`.
Verify paths and running instances. Shared homes share account state.

Without the desktop app, sign in with `cg_profile login demo`.
Start programs with `cg_profile run demo -- codex --version`.
Run `cg_profile check` on a schedule. After exit code 3, run the command in the message.

Check `cg_profile backend demo status` before a switch. Dot mode uses the managed gateway.
The codex selection uses Codex credits. A switch can restart the desktop app.
Use `cg_profile validate` before changes and `cg_profile doctor` after setup.

Save a backup before editing. Use `cg_profile restore` to list recovery points.

See the [profile command reference](https://github.com/Azathothas/ToolKit/blob/main/scripts/cg_profile/README.md#profile-reference) for command descriptions.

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

`doctor`.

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

`launch PROFILE [-Restart [-Force]] [-DryRun] [-NoVerify] [-NoSetup] [-AppArgs ARGS] [-AllowElevated] [-FromShortcut]`. Aliases include `open, start`.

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

`setup PROFILE [-DryRun] [-Json]`.

```powershell
cg_profile setup demo -DryRun
```

### Profile shortcut

Manage launch shortcuts. `shortcut PROFILE \| -All [-Location Desktop\|StartMenu\|Both] [-Remove] [-Force]`.

```powershell
cg_profile shortcut demo -WhatIf
```

### Profile show

`show PROFILE [-Json]`. Aliases include `info`.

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
