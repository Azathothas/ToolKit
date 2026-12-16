---
name: cg-profile
description: "Create and isolate Windows ChatGPT profiles, select a backend, set up MCP, install launchers, recover settings and verify shortcuts."
---
<!-- bridge-sha256: PinnedSha256=4ac93b3e31f9e90db2e1b3ba8b7a216661c4ff5dfcd97382835cc4c8ab7e5ccf -->

# cg-profile

Read this index before choosing a tool. Check tools/list and agent_capabilities when offered. Verify profile, route, fallback, credits, model, effort and file roots. Run operator commands on the gateway host. Workers use their own shell.
- dot-bridge: Delegation, agent_spawn and media. Check progress, needs_input, steering, recovery and close.
- dot-bridge-operator: Gateway, Messages, pools, hedging and echo. Fleet, rooms, logs, doctor and usage.
- dot-bridge-cloud: Managed slots, env start, transfers, cloudenv. Use tailnet status, join, ssh, scp, leave and reap.
- dot-bridge-remote: Installation, Claude Code, HTTP MCP over SSH. Check remote transfers and mcp-probe.
- cg-profile: Windows launch, setup, backend selection, shortcuts, validation, seed and restore.

Install the release with `uv tool install --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.1.5#subdirectory=scripts/dot_bridge"`. For an upgrade, add `--force` after `install`. For a checkout, run `uv tool install --python 3.13 ./scripts/dot_bridge` from the ToolKit root.

Put the directory from `uv tool dir --bin` first on PATH. Check `dot_bridge version`. Run `dot_bridge post-install --dry-run` for each CLI home. Review the plan. Run `dot_bridge post-install`. Restart running gateways and affected clients.

Use `dot_bridge --help` or `cg_profile help`.

dot_bridge needs Codex CLI 0.177.4 or newer. Check with `codex --version`. Package managers such as winget can lag behind. `dot_bridge post-install` checks the available versions.

- `DOT_BRIDGE_CODEX_BIN` or `DOT_RECORDER_CODEX` pins the binary. An outdated pin stops setup. Update that binary or unset the pin. Run `dot_bridge post-install` again.
- Without a pin, setup reuses the newest compatible binary it finds.
- If no binary exists, setup downloads a private copy without asking.
- If all unpinned copies are old, setup asks before downloading. Use `--yes` to accept. Declining stops setup with `Upgrade declined.` and exit 1.

Setup downloads Codex CLI 0.177.4 from GitHub (`openai/codex`). It verifies the SHA-256 digest. Windows uses `%LOCALAPPDATA%/DotBridge/tools/codex.exe`. Unix uses `~/.local/share/dot-bridge/tools/codex` by default. If you set `XDG_DATA_HOME`, Unix uses `$XDG_DATA_HOME/dot-bridge/tools/codex`.

The default provider display name is "Dot Bridge". Monthly estimates use the API list price for the same tokens. This estimate is for display only. Dot credits pay for Dot work. Dot publishes no balance.

## Windows and PowerShell 7.5 or later

Run `cg_profile list -Json`. Use the name, email or alias as launch shorthand.
Create an isolated profile with `cg_profile add demo`. Preview `cg_profile launch demo -DryRun`.

The preview masks argument and environment values. Launch, sign in and run `cg_profile setup demo`.
Verify paths and running instances. Shared homes share account state.


Check `cg_profile backend demo status` before a switch. Dot mode uses the managed gateway.
Codex mode uses Codex credits. A switch can restart the desktop app.
Use `cg_profile validate` before changes and `cg_profile doctor` after setup.

Save a backup before editing. Use `cg_profile restore` to list recovery points.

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

Inspect or switch the provider. `backend PROFILE [status (default)\|dots\|codex] [-SignedIn \| -OwnToken] [-NoRestart] [-DryRun] [-Json]`.

```powershell
cg_profile backend demo status -Json
```

### Profile backup

Save a registry snapshot. `backup`.

```powershell
cg_profile backup -WhatIf
```

### Profile discover

Find existing profile folders. `discover [-Register]`. Aliases include `adopt`.

```powershell
cg_profile discover
```

### Profile doctor

Inspect isolation, wiring and installed instructions. `doctor`. Aliases include `check`.

```powershell
cg_profile doctor
```

### Profile edit

Validate edits before saving. `edit`.

```powershell
cg_profile edit -WhatIf
```

### Profile help

Show command help. `help`. Aliases include `?`.

```powershell
cg_profile help
```

### Profile install

Install launchers and refresh selected homes. `install [-Profile NAMES] [-Destination DIR] [-AddToProfile [-FunctionName NAME]] [-DryRun]`.

```powershell
cg_profile install -Profile demo -DryRun
```

### Profile launch

Start the selected desktop instance. `launch PROFILE [-Restart [-Force]] [-DryRun] [-NoVerify] [-NoSetup] [-AppArgs ARGS] [-AllowElevated] [-FromShortcut]`. Aliases include `open, run, start`.

```powershell
cg_profile launch demo -DryRun
```

### Profile list

Show profiles and running instances. `list [-Json]`. Aliases include `ls`.

```powershell
cg_profile list -Json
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

List backups or restore a snapshot. `restore [N \| FILE] (list if omitted)`.

```powershell
cg_profile restore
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

Refresh the bridge without launching the app. `setup PROFILE [-DryRun] [-Json]`.

```powershell
cg_profile setup demo -DryRun
```

### Profile shortcut

Manage launch shortcuts. `shortcut PROFILE \| -All [-Location Desktop\|StartMenu\|Both] [-Remove] [-Force]`.

```powershell
cg_profile shortcut demo -WhatIf
```

### Profile show

Show folders and account status. `show PROFILE [-Json]`. Aliases include `info`.

```powershell
cg_profile show demo -Json
```

### Profile status

List matching processes. `status [-Json]`. Aliases include `ps`.

```powershell
cg_profile status -Json
```

### Profile stop

Close a running instance. `stop PROFILE [-Force]`.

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

All forwarded bridge options include `--allow-codex-credits, --codex-home, --default-context-window, --default-effort, --default-model, --dest, --docs-only, --dry-run, --expected-owner, --expose-cloud-models, --fallback, --if-unused, --json, --max-body-mib, --mode, --no-max-models, --no-usage-passthrough, --owner-only, --port, --rate-limit-per-minute, --setup-plan, --signed-in, --tool-set, --usage-passthrough, --worker-environment, --worker-max, --worker-spares, --worker-strategy, --worker-subagents`.
