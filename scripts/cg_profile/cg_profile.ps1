<#
.SYNOPSIS
    Run ChatGPT Desktop as several isolated profiles, one per sign-in. Several profiles can sign in as different members of one workspace.

.DESCRIPTION
    WHAT GOES WRONG WITHOUT IT. A second ChatGPT Desktop instance started with
    only --user-data-dir still falls back to %APPDATA%\Codex inside Electron because
    early-bootstrap overwrites app.setPath("userData") unless
    CODEX_ELECTRON_USER_DATA_PATH is set, and still shares ~/.codex (auth.json,
    config.toml, SQLite threads, memories and logs) unless CODEX_HOME is set.
    Without CODEX_ELECTRON_USER_DATA_PATH, shell-environment loading inside the app
    can also overwrite CODEX_HOME. Started from an agent or coding terminal, the app
    also inherits CODEX_*, OPENAI_* and ELECTRON_* variables and can attach to that
    terminal's console and die when the terminal closes.

    WHAT IT DOES. Each isolated profile gets its own Electron/Owl user-data folder
    (passed as both --user-data-dir and CODEX_ELECTRON_USER_DATA_PATH) and its own
    CODEX_HOME (default <userDataDir>\.codex). Isolated launches prefer the MSIX
    execution alias (chatgpt-desktop.exe) so package identity and runtime frameworks
    stay intact, while the built-in default profile activates through the MSIX AUMID
    (matching Start Menu so Owl resolves resources\owl-app.ini to web\Codex instead
    of splitting into web\chatgpt-desktop; custom env overrides keep MSIX identity
    via chatgpt-desktop.exe with argv[0] set to the package's ChatGPT.exe). Launches
    build the environment from the Windows registry like Explorer, scrub built-in
    and configured patterns, and start the app detached with no console, no live
    parent and no caller job. Each launch reads back from the running process and
    folders that the app wrote into its own UserDataDir and CodexHomeDir and has no
    console.

    WINDOWS ONLY, POWERSHELL 7.5 OR LATER. The version check rejects older
    PowerShell with exit 1; on Linux or macOS under PowerShell 7.5+ it exits 2.
    7.5 is the first with ConvertFrom-Json -DateKind; before it, a value shaped
    like a date in the config is read back as a date and the next write corrupts it.

    Profiles live in ~/.cg_profiles.json, which is hand-editable and validated on
    every write. State, backups, icons and the launch log live in ~/.cg_profiles.d.
    scripts/cg_profile/README.md is the reference; "cg_profile help" lists commands.

.EXAMPLE
    cg_profile add work -Email WORK-EMAIL -Alias w

.EXAMPLE
    cg_profile w

.EXAMPLE
    cg_profile doctor

.NOTES
    Exit codes: 0 it did it, 1 it refused or found a problem, 2 it could not run.
    Through pwsh -File a list parameter arrives as one string, so -Alias,
    -RemoveAlias, -UnsetEnv, -Profile and -Include split their own value on commas.

    SPDX-License-Identifier: 0BSD
#>
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'Medium', PositionalBinding = $false)]
param(
    [Parameter(Position = 0)][string]$Command,
    [Parameter(Position = 1)][string]$Target,
    [Parameter(Position = 2, ValueFromRemainingArguments)][string[]]$Rest,

    [string]$Email,
    [string[]]$Alias,
    [string[]]$RemoveAlias,
    [string]$UserDataDir,
    [string]$CodexHomeDir,
    [switch]$ShareCodexHome,
    [switch]$IsolateCodexHome,
    [object[]]$SetEnv,
    [string[]]$UnsetEnv,
    [string[]]$ProfileArgs,
    [string]$Notes,
    [string]$SeedFrom,
    [string[]]$Include,
    [string[]]$AppArgs,
    [ValidateSet('Desktop', 'StartMenu', 'Both')][string]$Location = 'Both',
    [string]$Destination,
    [Alias('Profile')][string[]]$InstallProfile,
    [string]$FunctionName = 'cgp',
    [string]$AppExe,
    [string]$CodexExe,
    [string]$Browser,
    [string]$ConfigPath,

    [switch]$Restart,
    [switch]$Force,
    [switch]$DryRun,
    [switch]$NoVerify,
    [switch]$NoSetup,
    [switch]$Json,
    [switch]$PurgeData,
    [switch]$Remove,
    [switch]$AddToProfile,
    [switch]$All,
    [switch]$Register,
    [switch]$AllowElevated,
    [switch]$SignedIn,
    [switch]$OwnToken,
    [switch]$NoRestart,
    [switch]$DeviceAuth,
    [switch]$FromShortcut
)

if ($PSVersionTable.PSVersion -lt [version]'7.5') {
    [Console]::Error.WriteLine('cg_profile requires PowerShell 7.5 or later. Run winget install --id Microsoft.PowerShell and open pwsh.')
    exit 1
}
Set-StrictMode -Version 3.0
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$script:ToolName = 'cg_profile'
$script:ToolVersion = '1.0.0'
$script:SchemaVersion = 1
$script:Bound = $PSBoundParameters
$script:MachineOutput = $Json.IsPresent
$script:TraceOn = $VerbosePreference -ne 'SilentlyContinue'
$script:AppCache = $null
$script:ConfigFile = $null
$script:DataDir = $null
$script:ScriptPath = $PSCommandPath
$script:BridgeCommand = $env:CG_PROFILE_BRIDGE
if ($script:BridgeCommand) { Remove-Item Env:CG_PROFILE_BRIDGE -WhatIf:$false }
# The command of 'run', word for word. pwsh -File refuses '--', so the entry points pass it this way.
$script:CommandWords = @()
$script:HasCommand = [bool]$env:CG_PROFILE_RUN -or $PSBoundParameters.ContainsKey('Rest')
if ($env:CG_PROFILE_RUN) {
    $script:CommandWords = @([Text.Json.JsonSerializer]::Deserialize($env:CG_PROFILE_RUN, [string[]]))
    Remove-Item Env:CG_PROFILE_RUN -WhatIf:$false
}
$script:Tgt = $Target
$script:RestArgs = @()
$script:EnvSettings = [ordered]@{}
$script:ExitCode = 0

$script:CommandMap = @{
    'list' = 'list'; 'ls' = 'list'
    'show' = 'show'; 'info' = 'show'
    'add' = 'add'; 'new' = 'add'; 'create' = 'add'
    'set' = 'set'; 'update' = 'set'
    'alias' = 'alias'; 'unalias' = 'unalias'
    'rename' = 'rename'; 'mv' = 'rename'
    'remove' = 'remove'; 'rm' = 'remove'; 'delete' = 'remove'
    'launch' = 'launch'; 'open' = 'launch'; 'start' = 'launch'
    'run' = 'run'; 'env' = 'env'
    'login' = 'login'; 'check' = 'check'
    'stop' = 'stop'
    'status' = 'status'; 'ps' = 'status'
    'doctor' = 'doctor'
    'validate' = 'validate'
    'edit' = 'edit'
    'backup' = 'backup'; 'restore' = 'restore'
    'seed' = 'seed'
    'shortcut' = 'shortcut'
    'discover' = 'discover'; 'adopt' = 'discover'
    'install' = 'install'
    'path' = 'path'
    'backend' = 'backend'
    'setup' = 'setup'
    'help' = 'help'; '?' = 'help'
    'version' = 'version'
}
$script:CommandSpec = [ordered]@{
    'list' = @('[-Json]', 'Show profiles and running instances', 'list -Json')
    'show' = @('PROFILE [-Json]', 'Show the profile''s folders, signed-in email, plan and plan expiry', 'show demo -Json')
    'add' = @('[NAME] [-Email E] [-Alias A] [-UserDataDir DIR] [-CodexHomeDir DIR | -ShareCodexHome] [-SetEnv K=V] [-ProfileArgs ARGS] [-Notes TEXT] [-SeedFrom SRC]', 'Register a profile', 'add demo -Email demo@example.org -WhatIf')
    'set' = @('PROFILE [-Email E] [-Alias A] [-RemoveAlias A] [-SetEnv K=V] [-UnsetEnv K] [-ProfileArgs ARGS] [-Notes TEXT] [-UserDataDir DIR -Force] [-CodexHomeDir DIR | -ShareCodexHome | -IsolateCodexHome]', 'Change profile settings', 'set demo -Notes review -WhatIf')
    'alias' = @('PROFILE ALIAS... or -Alias A', 'Add shorthand names', 'alias demo blue -WhatIf')
    'unalias' = @('ALIAS... (search all profiles)', 'Remove aliases across all profiles', 'unalias blue -WhatIf')
    'rename' = @('OLD NEW', 'Rename the profile and update shortcuts', 'rename demo trial -WhatIf')
    'remove' = @('PROFILE [-PurgeData [-Force]]', 'Unregister a profile', 'remove trial -WhatIf')
    'launch' = @('PROFILE [-Restart [-Force]] [-DryRun] [-NoVerify] [-NoSetup] [-AppArgs ARGS] [-AllowElevated] [-FromShortcut]', 'Start the profile''s instance: run setup if due, start the configured gateway when the profile selects dots, then the app', 'launch demo -DryRun')
    'run' = @('PROFILE -- COMMAND [ARGS]', 'Run a program with the profile''s home and variables. Returns its exit code. Without a command it starts the app', 'run demo -- codex --version')
    'env' = @('PROFILE [-Json]', 'Print the line that selects the profile home in PowerShell', 'env demo -Json')
    'login' = @('PROFILE [-DeviceAuth | -Browser EXE] [-CodexExe EXE] [-Force]', 'Sign in without the app, in a separate browser window. The old sign-in stays until the new one is complete', 'login demo -WhatIf')
    'check' = @('[PROFILE...] [-Json]', 'Ask the service whether each sign-in is valid. Exit codes: 3 sign in, 4 limit, 5 no network', 'check demo -Json')
    'stop' = @('PROFILE [-Force]', 'Close a running instance and stop its profile gateway (other clients using that gateway lose it)', 'stop demo -WhatIf')
    'status' = @('[-Json]', 'List running instances with their profile gateway and model provider', 'status -Json')
    'doctor' = @('', 'Check isolation, bridge wiring, skills and the instruction block, profile gateway health, model provider, sign-in and plan expiry', 'doctor')
    'validate' = @('', 'Check configuration', 'validate')
    'edit' = @('', 'Validate edits before saving', 'edit -WhatIf')
    'backup' = @('', 'Save a profiles file backup', 'backup -WhatIf')
    'restore' = @('[N | FILE] (list if omitted)', 'List profiles file backups, or restore one', 'restore')
    'seed' = @('PROFILE [-SeedFrom SRC] [-Include ITEMS] [-Force]', 'Copy selected safe settings', 'seed demo -WhatIf')
    'shortcut' = @('PROFILE | -All [-Location Desktop|StartMenu|Both] [-Remove] [-Force]', 'Manage launch shortcuts', 'shortcut demo -WhatIf')
    'discover' = @('[-Register]', 'Find existing profile folders (adopt is the same command)', 'discover')
    'install' = @('[-Profile NAMES] [-Destination DIR] [-AddToProfile [-FunctionName NAME]] [-DryRun]', 'Install launchers and update MCP for selected signed-in profiles. Update the model provider only for profiles using the Dot gateway', 'install -Profile demo -DryRun')
    'path' = @('PROFILE [-Json]', 'Show profile folders', 'path demo')
    'backend' = @('PROFILE [status (default)|dots|codex] [-OwnToken | -SignedIn] [-NoRestart] [-DryRun] [-Json]', 'Show or switch ChatGPT Desktop''s model provider: dots (profile gateway; Dot credits by default) or codex (its own OpenAI model provider; your plan''s Codex quota). A switch can restart the app', 'backend demo status -Json')
    'setup' = @('PROFILE [-DryRun] [-Json]', 'Update this profile''s bridge wiring and profile gateway settings without starting the app or its gateway', 'setup demo -DryRun')
    'help' = @('', 'Show command help', 'help')
    'version' = @('', 'Show version and schema', 'version')
}
$script:GatewayFlags = [ordered]@{
        fallback = '--fallback'; maxBodyMiB = '--max-body-mib'; rateLimitPerMinute = '--rate-limit-per-minute'
        defaultModel = '--default-model'; defaultEffort = '--default-effort'; defaultContextWindow = '--default-context-window'
        workerMax = '--worker-max'; workerSpares = '--worker-spares'; workerSubagents = '--worker-subagents'
        workerEnvironment = '--worker-environment'
    }
$script:ReservedNames = @($script:CommandMap.Keys) + @('all', 'none')
# Became commands after profiles could have these names. Such a profile goes on working. No new one gets them.
$script:LaterCommands = @('env', 'login')
# Exit codes of 'check', the most urgent first.
$script:CheckExit = [ordered]@{ sign_in_again = 3; never_signed_in = 3; unknown = 1; no_network = 5; limit_reached = 4; ok = 0 }
$script:SignInSeconds = 900
$script:SignInBrowserDir = '.login-browser'
$script:SignInHomePrefix = '.login-home-'
$script:RefusedMark = 'refused-sign-in'
$script:SeatNote = 'Two users report that one member of a workspace lost the sign-in while another member was signed in on the same PC. The cause is not known. Nobody has shown that a separate browser window prevents it. Run check after each sign-in.'

# \z, not $: in .NET, $ also matches before a final line feed, so "name`n" passed.
# A name does not end in a dot, which Windows drops from a folder name.
$script:NameRx = '^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?\z'
$script:DosDeviceRx = '^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|\z)'
$script:EmailRx = '^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+\z'
$script:EnvKeyRx = '^[A-Za-z_][A-Za-z0-9_]*\z'

# Set by every launch, never by a config. CODEX_ELECTRON_USER_DATA_PATH keeps
# Electron's app.setPath("userData") aligned with --user-data-dir and stops
# shell-env loading from overwriting CODEX_HOME. ELECTRON_NO_ATTACH_CONSOLE stops
# Electron/Owl from attaching to its parent's console.
$script:ManagedEnv = @(
    'CODEX_HOME', 'CODEX_ELECTRON_USER_DATA_PATH', 'CODEX_SQLITE_HOME',
    'ELECTRON_NO_ATTACH_CONSOLE', 'ELECTRON_RUN_AS_NODE'
)

# Removed from every launch, whatever the config says; a config's scrubEnv adds to it.
$script:DefaultScrub = @(
    'CODEX_*', 'OPENAI_*', 'CHATGPT_*', 'OWL_*', 'ELECTRON_*', 'DOT_BRIDGE_HTTP_TOKEN',
    'NODE_OPTIONS', 'NODE_TLS_REJECT_UNAUTHORIZED', 'NODE_EXTRA_CA_CERTS', 'NODE_PATH', 'SSLKEYLOGFILE'
)

# The keys this version knows, in the order a write puts them. Other keys are kept.
$script:TopKeys = @('version', 'root', 'envMode', 'scrubEnv', 'env', 'app', 'launch', 'profiles')
$script:AppKeys = @('exePath', 'extraArgs')
$script:LaunchKeys = @('verifySeconds', 'via')
$script:ProfileKeys = @('email', 'aliases', 'userDataDir', 'codexHomeDir', 'shareCodexHome', 'env', 'args', 'gateway', 'delegateEffort', 'setup', 'notes')
# A profile's managed dot_bridge gateway. Operator ruling 2026-12-14: Dot credits always, never
# Codex credits by default. mode defaults to worker (Dot credits); subagent spends Codex credits
# and needs allowCodexCredits: true; a fallback is never subagent. dots-only is still accepted as an alias for room.
$script:GatewayKeys = @('mode', 'port', 'fallback', 'maxBodyMiB', 'rateLimitPerMinute', 'defaultModel', 'defaultEffort', 'defaultContextWindow',
    'workerStrategy', 'workerMax', 'workerSpares', 'workerSubagents', 'workerEnvironment', 'exposeCloudModels', 'allowCodexCredits',
    'usagePassthrough', 'exposeMaxModels')
$script:GatewayModes = @('worker', 'room', 'subagent')
$script:GatewayDefaultMode = 'worker'
$script:GatewayFallbacks = @('none', 'room')
# The worker strategies of dot_bridge serve (gateway.py WORKER_* holds the same lists).
$script:GatewayStrategies = @('prewarm_orbit', 'fork', 'fork_full', 'direct_source', 'worker_tool_create')
$script:GatewaySubagents = @('client', 'worker')
# Choose client tools only or tools in the Dot worker container. For pc_readonly, use serve.
$script:GatewayEnvironments = @('none', 'managed')
$script:DelegateEfforts = @('low', 'medium', 'high', 'xhigh', 'max')
$script:GatewayEfforts = $script:DelegateEfforts + @('ultra', 'persistent')
$script:GatewayModelRx = '\A[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\z'

# Variables Windows synthesizes per logon session; they are not in the registry
# environment, so a "clean" launch copies them from the current process.
$script:SessionEnvVars = @(
    'ALLUSERSPROFILE', 'APPDATA', 'CommonProgramFiles', 'CommonProgramFiles(x86)', 'CommonProgramW6432',
    'COMPUTERNAME', 'DriverData', 'HOMEDRIVE', 'HOMEPATH', 'LOCALAPPDATA', 'LOGONSERVER', 'ProgramData',
    'ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432', 'PUBLIC', 'SESSIONNAME', 'CLIENTNAME', 'SystemDrive',
    'SystemRoot', 'USERDNSDOMAIN', 'USERDOMAIN', 'USERDOMAIN_ROAMINGPROFILE', 'USERNAME', 'USERPROFILE', 'windir'
)

# Codex home items safe to copy between profiles by default, and items/patterns
# that hold credentials, account identity, locks, databases or session history.
$script:SeedDefault = @('AGENTS.md', 'skills', 'rules', 'prompts')
$script:SeedBlocked = @(
    '.dot_bridge', '.login-browser', 'agents', 'supervise', '.npmrc', '.netrc', '_netrc', '.ssh', '.pypirc',
    'auth.json', 'auth.lock', 'auth.json.lock', 'cap_sid', 'installation_id', '.env',
    '.sandbox', '.sandbox-bin', '.sandbox-secrets', '.sandbox_migration', '.tmp', 'tmp',
    '.codex-global-state.json', '.codex-global-state.json.bak', '.codex-global-state.sqlite',
    'sessions', 'archived_sessions', 'attachments', 'browser', 'cache', 'computer-use',
    'dictation-history', 'history.jsonl', 'logs', 'mcp-oauth-locks', 'memories', 'node_repl',
    'packages', 'pets', 'project-metadata-locks', 'rollout-migrations', 'shell_snapshots',
    'sqlite', 'thread-writer-locks', 'vendor_imports', 'visualizations', 'worktrees',
    'models_cache.json', 'session_index.jsonl', 'session_index.jsonl.lock',
    'transcription-history.jsonl', 'ambient-suggestions', 'code-review-plugin',
    'goals_1.sqlite', 'logs_2.sqlite', 'memories_1.sqlite', 'queue_1.sqlite',
    'state_5.sqlite', 'thread_history_1.sqlite', 'turn_metadata_1.sqlite'
)
$script:SeedBlockedPatterns = @(
    '*.sqlite*', '*.db*', '*.lock', '*.guard',
    'auth.*', '.auth*', '..auth*', '*auth*.json', '.env*',
    '*credential*', '*oauth*', '*token*', '*.key', '*.pem', '*.pfx', '*.p12',
    '.codex-global-state*', '..codex-global-state*',
    'config.toml.context-backup-*', 'config.toml.dot_bridge-backup-*', 'id_ed25519*', 'id_rsa*', 'id_ecdsa*', 'id_dsa*'
)

# Files that identify an existing ChatGPT/Codex Owl/Electron user-data directory.
$script:ProfileMarkers = @('Local State', 'lockfile', 'browser-sidebar-page-states.json', 'statsig-state.json')

#region ---------------------------------------------------------------- output

# Every line a person reads goes through Write-Display; only a VALUE a caller
# consumes (-Json, path) goes to the output stream.
#
# The information stream rather than the output stream, so a caller that
# captures a command's result does not capture its messages. UNDER -Json the
# messages go to stderr instead: run through pwsh -File, the information stream
# is written to stdout, and a status line ahead of the JSON corrupts the value.
function Write-Display([string]$Text = '', [string]$Color, [switch]$NoNewLine) {
    if ($script:MachineOutput) {
        if ($NoNewLine) { [Console]::Error.Write($Text) } else { [Console]::Error.WriteLine($Text) }
        return
    }
    $msg = [Management.Automation.HostInformationMessage]@{ Message = $Text; NoNewLine = $NoNewLine.IsPresent }
    if ($Color) { $msg.ForegroundColor = [ConsoleColor]$Color }
    Write-Information -MessageData $msg -InformationAction Continue
}
function Write-Line([string]$Message = '', [string]$Color) { Write-Display $Message $Color }
function Write-Ok([string]$Message) { Write-Display '[ ok ] ' 'Green' -NoNewLine; Write-Display $Message }
function Write-Note([string]$Message) { Write-Display '[info] ' 'Cyan' -NoNewLine; Write-Display $Message }
function Write-Warn([string]$Message) { Write-Display '[warn] ' 'Yellow' -NoNewLine; Write-Display $Message }
function Write-Bad([string]$Message) { Write-Display '[FAIL] ' 'Red' -NoNewLine; Write-Display $Message }

# Verbose detail. Under -Json it goes to stderr, for the reason Write-Display does,
# and Invoke-Main silences every cmdlet's own verbose output there too.
function Write-Trace([string]$Message) {
    if (-not $script:TraceOn) { return }
    if ($script:MachineOutput) { [Console]::Error.WriteLine("VERBOSE: $Message") } else { Write-Verbose $Message -Verbose }
}

# Exit 2 is "this host cannot run it", which is a different fact from a refusal.
function Stop-CannotRun([string]$Message) {
    $script:ExitCode = 2
    throw $Message
}

# Through pwsh -File, "-Alias a,b" arrives as the one string "a,b". Only lists
# whose items cannot contain a comma are split; -AppArgs and -ProfileArgs are not.
function Split-ListValue([string[]]$Values) {
    return @(foreach ($v in @($Values)) { foreach ($part in ([string]$v).Split(',')) { if ($part.Trim()) { $part.Trim() } } })
}

# -SetEnv takes NAME=VALUE strings, which survive pwsh -File, or a hashtable in-process.
function ConvertTo-EnvSettings([object[]]$Values) {
    $out = [ordered]@{}
    foreach ($v in @($Values)) {
        if ($null -eq $v) { continue }
        if ($v -is [Collections.IDictionary]) {
            foreach ($k in $v.Keys) {
                $val = if ($null -eq $v[$k]) { $null } else { [string]$v[$k] }
                if ($null -ne $val -and $val.IndexOf([char]0) -ge 0) { throw "-SetEnv '$k': value must not contain NUL bytes." }
                $out[[string]$k] = $val
            }
            continue
        }
        $s = [string]$v
        if ($s.IndexOf([char]0) -ge 0) { throw '-SetEnv values must not contain NUL bytes.' }
        $eq = $s.IndexOf('=')
        if ($eq -lt 1) { throw '-SetEnv takes NAME=VALUE (or a hashtable in-process).' }
        $out[$s.Substring(0, $eq)] = $s.Substring($eq + 1)
    }
    return $out
}

function Format-Secret([string]$Key, [string]$Value) {
    if ($Key -eq 'ELECTRON_NO_ATTACH_CONSOLE' -and $Value -ceq '1') { return '1' }
    # Arbitrary environment names can carry passwords, connection strings or signed URLs.
    return '<redacted>'
}

#endregion
#region ---------------------------------------------------------------- paths

function Expand-UserPath([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path)) { return $null }
    $p = $Path.Trim()
    if ($p -eq '~') { $p = $HOME }
    elseif ($p -match '^~[\\/]') { $p = [IO.Path]::Combine($HOME, $p.Substring(2)) }
    return [Environment]::ExpandEnvironmentVariables($p)
}

# [IO.Path] throughout, never Join-Path: Join-Path asks the provider, and a path on
# a drive that is not mounted throws "Cannot find drive" instead of being judged.
#
# The \\?\ and \\.\ prefixes are stripped, so "\\?\C:\Windows\x" is compared as
# the C:\ path it names. Without that, every rule about a folder could be passed
# by spelling the folder another way.
function Get-FullPath([string]$Path, [string]$What = 'Path') {
    $p = Expand-UserPath $Path
    if (-not $p) { return $null }
    if ($p -match '[\x00-\x1F]') { throw "$What contains control characters." }
    if ($p -match '^[\\/]{2}[?.][\\/]UNC[\\/](.+)$') { $p = '\\' + $Matches[1] }
    elseif ($p -match '^[\\/]{2}[?.][\\/](.+)$') { $p = $Matches[1] }
    if (-not [IO.Path]::IsPathFullyQualified($p)) { throw "$What must be absolute or start with '~': '$Path'" }
    if ($p.Length -gt 2 -and $p.Substring(2).IndexOf(':') -ge 0) { throw "$What must not contain alternate data stream colons: '$Path'" }
    $full = [IO.Path]::GetFullPath($p)
    if ($full.Length -gt 3) { $full = $full.TrimEnd('\', '/') }
    return $full
}

# Resolves existing symlinks/junctions along the deepest existing prefix of a path
# so protected-directory and containment checks cannot be bypassed via NTFS junctions.
function Resolve-RealPath([string]$FullPath) {
    if (-not $FullPath) { return $null }
    $cur = $FullPath
    $suffix = [Collections.Generic.Stack[string]]::new()
    while ($cur -and -not [IO.Directory]::Exists($cur) -and -not [IO.File]::Exists($cur)) {
        $parent = [IO.Path]::GetDirectoryName($cur)
        if (-not $parent -or $parent -eq $cur) { return $FullPath }
        $suffix.Push([IO.Path]::GetFileName($cur))
        $cur = $parent
    }
    try {
        $info = if ([IO.Directory]::Exists($cur)) { [IO.DirectoryInfo]::new($cur) } else { [IO.FileInfo]::new($cur) }
        $target = $info.ResolveLinkTarget($true)
        if ($target) { $cur = $target.FullName }
    }
    catch { $null = $_ }
    # Also resolve any ancestor directory junction/symlink above $cur.
    $probe = $cur
    $ancParts = [Collections.Generic.Stack[string]]::new()
    while ($probe) {
        $parent = [IO.Path]::GetDirectoryName($probe)
        if (-not $parent -or $parent -eq $probe) { break }
        try {
            $di = [IO.DirectoryInfo]::new($probe)
            if (($di.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                $t = $di.ResolveLinkTarget($true)
                if ($t) {
                    $cur = $t.FullName
                    foreach ($part in $ancParts) { $cur = [IO.Path]::Combine($cur, $part) }
                    break
                }
            }
        }
        catch { $null = $_ }
        $ancParts.Push([IO.Path]::GetFileName($probe))
        $probe = $parent
    }
    while ($suffix.Count -gt 0) { $cur = [IO.Path]::Combine($cur, $suffix.Pop()) }
    $resolved = [IO.Path]::GetFullPath($cur)
    if ($resolved.Length -gt 3) { $resolved = $resolved.TrimEnd('\', '/') }
    return $resolved
}

function Test-HasReparseAncestor([string]$Path, [string]$Root) {
    $cur = $Path
    while ($cur -and (Test-PathWithin $cur $Root)) {
        try {
            if ([IO.File]::Exists($cur) -or [IO.Directory]::Exists($cur)) {
                $attr = [IO.File]::GetAttributes($cur)
                if (($attr -band [IO.FileAttributes]::ReparsePoint) -ne 0) { return $true }
            }
        }
        catch { return $true }
        $parent = [IO.Path]::GetDirectoryName($cur)
        if (-not $parent -or $parent -eq $cur) { break }
        $cur = $parent
    }
    return $false
}

# A profile folder is on a local drive letter: an Electron/SQLite profile on a
# network share is not something this tool can promise anything about.
function Test-LocalDrivePath([string]$FullPath) { return [bool]($FullPath -match '^[A-Za-z]:\\') }

# Store paths under the home folder as "~/..." so the config stays portable and readable.
function Compress-UserPath([string]$Path) {
    if (-not $Path) { return $Path }
    $h = [IO.Path]::GetFullPath($HOME).TrimEnd('\')
    if ($Path.Equals($h, [StringComparison]::OrdinalIgnoreCase)) { return '~' }
    if ($Path.StartsWith($h + '\', [StringComparison]::OrdinalIgnoreCase)) {
        return '~/' + $Path.Substring($h.Length + 1).Replace('\', '/')
    }
    return $Path
}

function Test-PathEqual([string]$A, [string]$B) {
    if (-not $A -or -not $B) { return $false }
    return [string]::Equals($A.TrimEnd('\'), $B.TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase)
}
function Test-PathWithin([string]$Child, [string]$Parent) {
    if (-not $Child -or -not $Parent) { return $false }
    return $Child.StartsWith($Parent.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)
}
function Test-PathOverlap([string]$A, [string]$B) {
    return (Test-PathEqual $A $B) -or (Test-PathWithin $A $B) -or (Test-PathWithin $B $A)
}

function Test-ChatGptProfileDir([string]$Dir) {
    if (-not $Dir -or -not [IO.Directory]::Exists($Dir)) { return $false }
    foreach ($m in $script:ProfileMarkers) {
        if ([IO.File]::Exists([IO.Path]::Combine($Dir, $m))) { return $true }
    }
    if ([IO.File]::Exists([IO.Path]::Combine($Dir, 'Default', 'Preferences'))) { return $true }
    return [IO.File]::Exists([IO.Path]::Combine($Dir, 'web', 'Codex', 'Local State'))
}

# Places a profile directory must never be, or contain.
function Get-ProtectedDirs {
    $out = [Collections.Generic.List[object]]::new()
    $add = {
        param($p, $why)
        if ($p) { $out.Add([pscustomobject]@{ Path = [IO.Path]::GetFullPath($p).TrimEnd('\'); Why = $why }) }
    }
    & $add ([IO.Path]::Combine($HOME, '.codex')) 'the default Codex home (~/.codex)'
    & $add ([IO.Path]::Combine($HOME, '.agents')) 'the shared global agents folder (~/.agents)'
    & $add $env:APPDATA 'AppData\Roaming (MSIX virtualizes writes there, so the app and this script would see different folders)'
    & $add $env:LOCALAPPDATA 'AppData\Local (MSIX virtualizes writes there, and holds OpenAI\Codex runtime caches)'
    if ($env:ProgramFiles) { & $add ([IO.Path]::Combine($env:ProgramFiles, 'WindowsApps')) "the app's install folder" }
    if ($env:SystemRoot) { & $add $env:SystemRoot 'the Windows folder' }
    if ($script:DataDir) { & $add $script:DataDir "this tool's own data folder" }
    return $out
}

# Every read of a file another process may replace goes through here. It shares
# read, write AND delete: File.ReadAllBytes shares read only, and a reader holding
# the file that way makes a writer's File.Replace fail with "Unable to remove the
# file to be replaced".
function Read-SharedBytes([string]$Path) {
    $fs = [IO.FileStream]::new($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete)
    try {
        $ms = [IO.MemoryStream]::new()
        $fs.CopyTo($ms)
        # The comma keeps the byte[] whole; without it every byte is a pipeline item.
        # Callers use the result as it is and never wrap it in @().
        return , $ms.ToArray()
    }
    finally { $fs.Dispose() }
}

function Get-FileSha256([string]$Path) {
    return [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData((Read-SharedBytes $Path)))
}

# Retries an IO action that a scanner or an indexer holding the file can make fail
# for a moment. Anything still failing after about three seconds is real.
function Invoke-IoRetry([scriptblock]$Action) {
    for ($attempt = 1; ; $attempt++) {
        try { & $Action; return }
        catch [IO.IOException], [UnauthorizedAccessException] {
            if ($attempt -ge 15) { throw }
            Start-Sleep -Milliseconds (50 * $attempt)
        }
    }
}

# One step puts a finished file in the place of another one. The rights of the old file stay.
function Move-FileOver([string]$Source, [string]$Dest) {
    Invoke-IoRetry {
        # [NullString]: PowerShell would otherwise pass $null as "" and Replace rejects an empty backup path.
        if ([IO.File]::Exists($Dest)) { [IO.File]::Replace($Source, $Dest, [NullString]::Value, $true) }
        else { [IO.File]::Move($Source, $Dest) }
    }
}

function Write-FileAtomic([string]$Path, [string]$Text) {
    $dir = [IO.Path]::GetDirectoryName($Path)
    [void][IO.Directory]::CreateDirectory($dir)
    $tmp = [IO.Path]::Combine($dir, ('.{0}.{1}.tmp' -f [IO.Path]::GetFileName($Path), [guid]::NewGuid().ToString('N')))
    try {
        $bytes = [Text.UTF8Encoding]::new($false).GetBytes($Text)
        $fs = [IO.FileStream]::new($tmp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None, 4096, [IO.FileOptions]::WriteThrough)
        try { $fs.Write($bytes, 0, $bytes.Length); $fs.Flush($true) } finally { $fs.Dispose() }
        Move-FileOver $tmp $Path
    }
    finally {
        # The rollback half of this write: the temporary it created above, nothing else.
        if ([IO.File]::Exists($tmp)) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
    }
}

#endregion
#region ---------------------------------------------------------------- command lines

# Splits a Windows command line the way the MSVC runtime / CommandLineToArgvW does.
function Split-CommandLine([string]$Line) {
    $argv = [Collections.Generic.List[string]]::new()
    if (-not $Line) { return @() }
    $sb = [Text.StringBuilder]::new()
    $inQuotes = $false; $hasToken = $false; $i = 0
    while ($i -lt $Line.Length) {
        $c = $Line[$i]
        if ($c -eq [char]'\') {
            $n = 0
            while ($i -lt $Line.Length -and $Line[$i] -eq [char]'\') { $n++; $i++ }
            if ($i -lt $Line.Length -and $Line[$i] -eq [char]'"') {
                [void]$sb.Append([char]'\', [int][Math]::Floor($n / 2))
                if ($n % 2 -eq 1) { [void]$sb.Append([char]'"'); $i++ }
            }
            else { [void]$sb.Append([char]'\', $n) }
            $hasToken = $true
            continue
        }
        if ($c -eq [char]'"') {
            if ($inQuotes -and $i + 1 -lt $Line.Length -and $Line[$i + 1] -eq [char]'"') { [void]$sb.Append([char]'"'); $i += 2; continue }
            $inQuotes = -not $inQuotes; $hasToken = $true; $i++
            continue
        }
        if (-not $inQuotes -and ($c -eq [char]' ' -or $c -eq [char]"`t")) {
            if ($hasToken) { $argv.Add($sb.ToString()); [void]$sb.Clear(); $hasToken = $false }
            $i++
            continue
        }
        [void]$sb.Append($c); $hasToken = $true; $i++
    }
    if ($hasToken) { $argv.Add($sb.ToString()) }
    # A plain return: the caller wraps it in @(). docs/conventions/forbidden-patterns.md
    # has the row for "return , $list" read through @( ... ).
    return $argv.ToArray()
}

function Get-UserDataDirArg([string[]]$Argv) {
    for ($i = 1; $i -lt $Argv.Count; $i++) {
        $a = $Argv[$i]
        if ($a -match '^(?:--|-|/)user-data-dir=(.*)$') { return $Matches[1] }
        if ($a -match '^(?:--|-|/)user-data-dir$' -and $i + 1 -lt $Argv.Count) { return $Argv[$i + 1] }
    }
    return $null
}

function Test-UserDataDirArg([string[]]$Values) {
    foreach ($v in @($Values)) { if ($v -match '^(?:--|-|/)user-data-dir(=|$)') { return $true } }
    return $false
}

#endregion

#region ---------------------------------------------------------------- config file I/O

function Initialize-Locations {
    $cfgPath = if ($ConfigPath) { $ConfigPath } elseif ($env:CG_PROFILES_CONFIG) { $env:CG_PROFILES_CONFIG } else { '~/.cg_profiles.json' }
    $script:ConfigFile = Get-FullPath $cfgPath 'Config path'
    $script:DataDir = [IO.Path]::ChangeExtension($script:ConfigFile, '.d')
    $script:BackupDir = [IO.Path]::Combine($script:DataDir, 'backups')
    $script:StateFile = [IO.Path]::Combine($script:DataDir, 'state.json')
    $script:LogFile = [IO.Path]::Combine($script:DataDir, 'launch.log')
}

# Writes go to the link target so a symlinked config (e.g. from a dotfiles repo) stays a symlink.
function Get-ConfigTargetPath {
    $fi = [IO.FileInfo]::new($script:ConfigFile)
    if ($fi.Exists -and $fi.LinkTarget) {
        $t = $fi.ResolveLinkTarget($true)
        if ($t) { return $t.FullName }
    }
    return $script:ConfigFile
}

# The text of a file, whatever its byte order mark says: UTF-8, or the UTF-16 that
# Windows PowerShell 5.1's Out-File writes. A file with no mark is read as UTF-8.
function ConvertFrom-ConfigBytes([byte[]]$Bytes) {
    $reader = [IO.StreamReader]::new([IO.MemoryStream]::new($Bytes), [Text.UTF8Encoding]::new($false), $true)
    try { return $reader.ReadToEnd() } finally { $reader.Dispose() }
}

function ConvertFrom-JsonText([string]$Text, [string]$Source) {
    # -DateKind String: without it a value shaped like a date comes back as a DateTime.
    try { return ($Text | ConvertFrom-Json -AsHashtable -DateKind String) }
    catch { throw "Invalid JSON in ${Source}: $($_.Exception.Message)" }
}

# ConvertFrom-Json accepts comments and trailing commas, and the canonical rewrite
# drops both. System.Text.Json refuses them in its default mode, so a file it refuses
# holds something that a rewrite would lose.
function Test-StrictJson([string]$Text) {
    try {
        $doc = [Text.Json.JsonDocument]::Parse($Text)
        $doc.Dispose()
        return $true
    }
    catch { return $false }
}

function New-DefaultConfig {
    return [ordered]@{
        version  = $script:SchemaVersion
        root     = '~/cg-profiles'
        envMode  = 'clean'
        scrubEnv = @($script:DefaultScrub)
        env      = [ordered]@{}
        app      = [ordered]@{ exePath = $null; extraArgs = @() }
        launch   = [ordered]@{ verifySeconds = 25; via = 'cmd' }
        profiles = [ordered]@{}
    }
}

# Fills in missing top-level settings, so a hand-written config may name only its profiles.
function Add-ConfigDefaults($Cfg) {
    $d = New-DefaultConfig
    foreach ($k in @($d.Keys)) { if (-not $Cfg.Contains($k) -or $null -eq $Cfg[$k]) { $Cfg[$k] = $d[$k] } }
    foreach ($section in 'app', 'launch') {
        if ($Cfg[$section] -is [Collections.IDictionary]) {
            foreach ($k in @($d[$section].Keys)) { if (-not $Cfg[$section].Contains($k)) { $Cfg[$section][$k] = $d[$section][$k] } }
        }
    }
    return $Cfg
}

function Read-Config {
    $path = Get-ConfigTargetPath
    if (-not [IO.File]::Exists($path)) {
        return [pscustomobject]@{ Config = (New-DefaultConfig); Hash = $null; Exists = $false; Path = $path; Strict = $true }
    }
    $bytes = Read-SharedBytes $path
    $hash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes))
    $text = ConvertFrom-ConfigBytes $bytes
    if ([string]::IsNullOrWhiteSpace($text)) { throw "Config '$path' is empty. Fix it, or run 'restore' to pick a backup." }
    $raw = ConvertFrom-JsonText $text $path
    if ($raw -isnot [Collections.IDictionary]) { throw "Config '$path' must contain a JSON object at the top level." }
    # Every command walks the profiles, so a wrong shape is refused here, once, by name.
    if ($null -ne $raw['profiles'] -and $raw['profiles'] -isnot [Collections.IDictionary]) {
        throw "Config '$path': 'profiles' must be an object keyed by profile name. Fix it with 'edit', or 'restore' a backup."
    }
    return [pscustomobject]@{ Config = (Add-ConfigDefaults $raw); Hash = $hash; Exists = $true; Path = $path; Strict = (Test-StrictJson $text) }
}

# Ordinal, because JSON keys are case-sensitive: a case-insensitive dictionary here
# merged "Path" and "PATH" into one key and silently dropped one of the values.
function New-OrdinalDictionary { return [Collections.Specialized.OrderedDictionary]::new([StringComparer]::Ordinal) }

function Select-Ordered($Dict, [string[]]$Order) {
    $o = New-OrdinalDictionary
    foreach ($k in $Order) { if ($Dict.Contains($k)) { $o[$k] = $Dict[$k] } }
    foreach ($k in @($Dict.Keys | Sort-Object -CaseSensitive)) { if (-not $o.Contains($k)) { $o[$k] = $Dict[$k] } }
    return $o
}

# Deterministic serialization: same config -> same bytes, unknown keys preserved.
function ConvertTo-ConfigJson($Cfg) {
    $c = Select-Ordered $Cfg $script:TopKeys
    if ($c['env'] -is [Collections.IDictionary]) { $c['env'] = Select-Ordered $c['env'] @() }
    if ($c['app'] -is [Collections.IDictionary]) { $c['app'] = Select-Ordered $c['app'] $script:AppKeys }
    if ($c['launch'] -is [Collections.IDictionary]) { $c['launch'] = Select-Ordered $c['launch'] $script:LaunchKeys }
    if ($c['profiles'] -is [Collections.IDictionary]) {
        $ps = New-OrdinalDictionary
        $names = @($c['profiles'].Keys | Sort-Object { if ($_ -eq 'default') { '' } else { $_.ToLowerInvariant() } }, { $_ } -CaseSensitive)
        foreach ($n in $names) {
            $p = $c['profiles'][$n]
            if ($p -is [Collections.IDictionary]) {
                $p = Select-Ordered $p $script:ProfileKeys
                if ($p['env'] -is [Collections.IDictionary]) { $p['env'] = Select-Ordered $p['env'] @() }
            }
            $ps[$n] = $p
        }
        $c['profiles'] = $ps
    }
    return ($c | ConvertTo-Json -Depth 32) + [Environment]::NewLine
}

# Named for the file a write lands on, so two paths to one file take one lock.
function Get-ConfigLockName {
    $target = [IO.Path]::GetFullPath((Get-ConfigTargetPath)).ToLowerInvariant()
    $key = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($target))).Substring(0, 24)
    return "Local\cg_profile-$key"
}

# One named mutex per config file serialises every writer across processes. It is
# taken and released on the same thread, which a mutex requires.
function Enter-ConfigLock {
    $mutex = [Threading.Mutex]::new($false, (Get-ConfigLockName))
    $held = $false
    # An abandoned mutex means its holder died mid-write; Write-FileAtomic left the
    # old file whole in that case, so taking the lock over is safe.
    try { $held = $mutex.WaitOne([TimeSpan]::FromSeconds(30)) }
    catch [Threading.AbandonedMutexException] { $held = $true }
    if (-not $held) {
        $mutex.Dispose()
        throw "Timed out waiting for another $($script:ToolName) process to finish with the config."
    }
    return $mutex
}

function Exit-ConfigLock($Mutex) {
    $Mutex.ReleaseMutex()
    $Mutex.Dispose()
}

function Invoke-WithConfigLock([scriptblock]$__Body) {
    $__mutex = Enter-ConfigLock
    try { & $__Body }
    finally { Exit-ConfigLock $__mutex }
}

# A file name stamp in UTC with its zone (20261214-171109Z): it sorts the same across a DST
# change or a move between time zones, and says which clock it is.
function Get-FileStamp([switch]$Milliseconds) {
    $format = if ($Milliseconds) { "yyyyMMdd-HHmmss-fff'Z'" } else { "yyyyMMdd-HHmmss'Z'" }
    return [DateTime]::UtcNow.ToString($format, [Globalization.CultureInfo]::InvariantCulture)
}

function Backup-ConfigFile([string]$Path, [string]$Reason = 'auto') {
    if (-not [IO.File]::Exists($Path)) { return $null }
    [void][IO.Directory]::CreateDirectory($script:BackupDir)
    # By write time, then name: names from before the UTC stamps hold local time.
    $newest = Get-ChildItem -LiteralPath $script:BackupDir -Filter 'cg_profiles.*.json' -File | Sort-Object LastWriteTimeUtc, Name -Descending | Select-Object -First 1
    if ($Reason -eq 'auto' -and $newest -and (Get-FileSha256 $newest.FullName) -eq (Get-FileSha256 $Path)) { return $newest.FullName }
    $stamp = Get-FileStamp -Milliseconds
    $dest = [IO.Path]::Combine($script:BackupDir, "cg_profiles.$stamp.$Reason.json")
    [IO.File]::WriteAllBytes($dest, (Read-SharedBytes $Path))
    # Keep the newest 30 backups.
    Get-ChildItem -LiteralPath $script:BackupDir -Filter 'cg_profiles.*.json' -File |
        Sort-Object LastWriteTimeUtc, Name -Descending | Select-Object -Skip 30 |
        ForEach-Object { Remove-Contained $_.FullName $script:BackupDir }
    return $dest
}

# The one door every write of the config goes through: Update-Config, restore and
# edit all end here. It refuses a config of a newer schema and an invalid config, and
# refuses when the file changed on disk since it was read. Then it backs up the
# current file, replaces it atomically, and reads it back.
function Save-ConfigText([string]$Text, $ExpectedHash, [string]$Reason = 'auto') {
    $path = Get-ConfigTargetPath
    $parsed = ConvertFrom-JsonText $Text 'the new config'
    if ($parsed -isnot [Collections.IDictionary]) { throw 'Refusing to save: the top level of the config must be a JSON object.' }
    $ver = $parsed['version']
    if ((Test-IsInteger $ver) -and $ver -gt $script:SchemaVersion) {
        throw "Refusing to save: the config is schema $ver, newer than the $($script:SchemaVersion) this $($script:ToolName) understands. Update the script first."
    }
    $check = Test-Config (Add-ConfigDefaults $parsed)
    if ($check.Errors.Count) { throw ("Refusing to save an invalid config:`n  - " + ($check.Errors -join "`n  - ")) }
    $current = if ([IO.File]::Exists($path)) { Get-FileSha256 $path } else { $null }
    if ($current -ne $ExpectedHash) {
        throw 'The config file changed on disk while this command ran (edited elsewhere?). Nothing was written; run the command again.'
    }
    [void](Backup-ConfigFile $path $Reason)
    Write-FileAtomic $path $Text
    if ((ConvertFrom-ConfigBytes (Read-SharedBytes $path)) -cne $Text) { throw "Post-write verification of '$path' failed. Restore with 'restore'." }
}

# Read-modify-write under a cross-process lock. $Mutate receives the config and may change it.
#
# The locals carry a "__" prefix because $Mutate runs in a child of this scope and
# reads its caller's variables through dynamic scoping: a local here named $name
# would silently replace the caller's $name inside the block.
function Update-Config {
    [CmdletBinding(SupportsShouldProcess)]
    param([string]$__Action, [scriptblock]$__Mutate)
    $__lock = Enter-ConfigLock
    try {
        $__state = Read-Config
        $__before = if ($__state.Exists) { ConvertTo-ConfigJson $__state.Config } else { $null }
        $__result = & $__Mutate $__state.Config
        $__after = ConvertTo-ConfigJson $__state.Config
        if ($null -ne $__before -and $__before -ceq $__after) {
            return [pscustomobject]@{ Changed = $false; Result = $__result; Config = $__state.Config }
        }
        # The rewrite is canonical JSON. A comment in a hand-edited file would be lost.
        if ($__state.Exists -and -not $__state.Strict -and -not $Force) {
            throw "The config holds comments or other text that is not strict JSON, and this change would rewrite the file without them. Take them out with 'edit' (a profile's 'notes' keeps a remark), or add -Force to rewrite it."
        }
        if (-not $PSCmdlet.ShouldProcess($script:ConfigFile, $__Action)) {
            return [pscustomobject]@{ Changed = $false; Result = $__result; Config = $__state.Config }
        }
        Save-ConfigText $__after $__state.Hash
        return [pscustomobject]@{ Changed = $true; Result = $__result; Config = $__state.Config }
    }
    finally { Exit-ConfigLock $__lock }
}

#endregion
#region ---------------------------------------------------------------- state (tool-owned, disposable)

function Read-State {
    try {
        if ([IO.File]::Exists($script:StateFile)) {
            $s = ConvertFrom-JsonText (ConvertFrom-ConfigBytes (Read-SharedBytes $script:StateFile)) $script:StateFile
            if ($s -is [Collections.IDictionary]) {
                if ($s['profiles'] -isnot [Collections.IDictionary]) { $s['profiles'] = @{} }
                return $s
            }
        }
    }
    catch { Write-Trace "Ignoring unreadable state file: $($_.Exception.Message)" }
    return @{ profiles = @{} }
}

function Update-ProfileState([string]$Name, [hashtable]$Values) {
    if ($WhatIfPreference) { return }
    try {
        Invoke-WithConfigLock {
            $s = Read-State
            if ($s['profiles'][$Name] -isnot [Collections.IDictionary]) { $s['profiles'][$Name] = @{} }
            foreach ($k in $Values.Keys) { $s['profiles'][$Name][$k] = $Values[$k] }
            Write-FileAtomic $script:StateFile (($s | ConvertTo-Json -Depth 8) + [Environment]::NewLine)
        }
    }
    catch { Write-Trace "Could not update state: $($_.Exception.Message)" }
}

function Rename-ProfileState([string]$Old, [string]$New) {
    if ($WhatIfPreference) { return }
    try {
        Invoke-WithConfigLock {
            $s = Read-State
            if ($s['profiles'].Contains($Old)) {
                $s['profiles'][$New] = $s['profiles'][$Old]; $s['profiles'].Remove($Old)
                Write-FileAtomic $script:StateFile (($s | ConvertTo-Json -Depth 8) + [Environment]::NewLine)
            }
        }
    }
    catch { Write-Trace "Could not update state: $($_.Exception.Message)" }
}

function Write-LaunchLog([string]$Message) {
    if ($WhatIfPreference) { return }
    try {
        [void][IO.Directory]::CreateDirectory($script:DataDir)
        $clean = ($Message -replace '[\r\n]+', ' ')
        $line = '{0}  {1}' -f [DateTime]::Now.ToString('yyyy-MM-dd HH:mm:ss', [Globalization.CultureInfo]::InvariantCulture), $clean
        [IO.File]::AppendAllText($script:LogFile, $line + [Environment]::NewLine)
        if ([IO.FileInfo]::new($script:LogFile).Length -gt 1MB) {
            Invoke-WithConfigLock {
                if ([IO.File]::Exists($script:LogFile) -and [IO.FileInfo]::new($script:LogFile).Length -gt 1MB) {
                    $allText = ConvertFrom-ConfigBytes (Read-SharedBytes $script:LogFile)
                    $keep = @($allText -split '\r?\n' | Where-Object { $_ } | Select-Object -Last 2000)
                    Write-FileAtomic $script:LogFile (($keep -join [Environment]::NewLine) + [Environment]::NewLine)
                }
            }
        }
    }
    catch { Write-Trace "Could not write launch log: $($_.Exception.Message)" }
}

#endregion

#region ---------------------------------------------------------------- validation

function Test-IsInteger($Value) { return ($Value -is [long] -or $Value -is [int]) }

# One message per problem in a profile's gateway object, each starting with the key it
# concerns; nothing when it is valid. The same limits dot_bridge gateway enforces.
function Get-GatewayProblem($Gateway) {
    if ($Gateway -isnot [Collections.IDictionary]) { return ': must be an object with mode and port' }
    foreach ($k in @($Gateway.Keys)) {
        if ($script:GatewayKeys -cnotcontains $k) { ".${k}: unknown key (known: $($script:GatewayKeys -join ', '))" }
    }
    $mode = if ($Gateway.Contains('mode')) { $Gateway['mode'] } else { $script:GatewayDefaultMode }
    if ($mode -ceq 'dots-only') { $mode = 'room' }
    if ($mode -isnot [string] -or $script:GatewayModes -cnotcontains $mode) { '.mode: must be worker, room or subagent' }
    $codex = $Gateway['allowCodexCredits'] -is [bool] -and $Gateway['allowCodexCredits']
    if ($Gateway.Contains('allowCodexCredits') -and $Gateway['allowCodexCredits'] -isnot [bool]) { '.allowCodexCredits: must be true or false' }
    elseif ($mode -ceq 'subagent' -and -not $codex) {
        '.mode: subagent spends Codex credits; dot_bridge uses Dot credits unless allowCodexCredits is true (worker and room use Dot credits)'
    }
    $port = $Gateway['port']
    if (-not (Test-IsInteger $port) -or $port -lt 1024 -or $port -gt 65535) { '.port: must be an integer from 1024 through 65535' }
    if ($Gateway.Contains('fallback')) {
        $f = $Gateway['fallback']
        if ($f -ceq 'subagent') { '.fallback: subagent is refused: a fallback never spends Codex credits (use none or room)' }
        elseif ($f -isnot [string] -or $script:GatewayFallbacks -cnotcontains $f) { '.fallback: must be none or room. subagent is refused because Codex credits are never a fallback.' }
        elseif ($f -ceq $mode) { '.fallback: must differ from mode' }
    }
    foreach ($limit in @(
            @('maxBodyMiB', 1, 256), @('rateLimitPerMinute', 1, 6000),
            @('workerMax', 1, 64), @('workerSpares', 0, 4))) {
        $k = $limit[0]
        if ($Gateway.Contains($k) -and (-not (Test-IsInteger $Gateway[$k]) -or $Gateway[$k] -lt $limit[1] -or $Gateway[$k] -gt $limit[2])) {
            ".${k}: must be an integer from $($limit[1]) to $($limit[2])"
        }
    }
    if ($Gateway.Contains('defaultContextWindow') -and (-not (Test-IsInteger $Gateway['defaultContextWindow']) -or $Gateway['defaultContextWindow'] -lt 32000)) {
        '.defaultContextWindow: must be an integer of at least 32000'
    }
    if ($Gateway.Contains('defaultModel') -and ($Gateway['defaultModel'] -isnot [string] -or $Gateway['defaultModel'] -cnotmatch $script:GatewayModelRx)) {
        '.defaultModel: must be a model slug (letters, digits, . _ : / -)'
    }
    if ($Gateway.Contains('defaultEffort') -and ($Gateway['defaultEffort'] -isnot [string] -or $script:GatewayEfforts -cnotcontains $Gateway['defaultEffort'])) {
        ".defaultEffort: must be one of $($script:GatewayEfforts -join ', ')"
    }
    if ($Gateway.Contains('workerStrategy')) {
        # One name, or a list tried in order; JSON gives a string or an array of strings.
        $ws = $Gateway['workerStrategy']
        $shaped = $ws -is [string] -or $ws -is [Collections.IList]
        $items = @(if ($shaped) { $ws })
        if (-not $shaped -or -not $items.Count -or @($items | Where-Object { $_ -isnot [string] -or $script:GatewayStrategies -cnotcontains $_ }).Count) {
            ".workerStrategy: must be one of $($script:GatewayStrategies -join ', '), or a list of them"
        }
        elseif (@($items | Select-Object -Unique).Count -ne $items.Count) { '.workerStrategy: names a strategy twice' }
    }
    foreach ($choice in @(@('workerSubagents', $script:GatewaySubagents), @('workerEnvironment', $script:GatewayEnvironments))) {
        $k = $choice[0]
        if ($Gateway.Contains($k) -and ($Gateway[$k] -isnot [string] -or $choice[1] -cnotcontains $Gateway[$k])) {
            ".${k}: must be one of $($choice[1] -join ', ')"
        }
    }
    if ($Gateway.Contains('exposeCloudModels') -and $Gateway['exposeCloudModels'] -isnot [bool]) { '.exposeCloudModels: must be true or false' }
    foreach ($k in 'usagePassthrough', 'exposeMaxModels') {
        if ($Gateway.Contains($k) -and $Gateway[$k] -isnot [bool]) { ".${k}: must be true or false" }
    }
}

# The exact dot_bridge arguments for one gateway action. Settings the profile leaves out
# are left to dot_bridge's defaults, so the two never disagree about a default.
function Get-GatewayArgument($View, [string]$Action) {
    $g = $View.Gateway
    $mode = if ($g.Contains('mode')) { [string]$g['mode'] } else { $script:GatewayDefaultMode }
    if ($mode -ceq 'dots-only') { $mode = 'room' }
    $list = @('--codex-home', $View.EffectiveCodexDir, 'gateway', $Action, '--port', [string]$g['port'], '--mode', $mode)
    $flags = $script:GatewayFlags
    foreach ($k in $flags.Keys) {
        if ($g.Contains($k)) { $list += @($flags[$k], [string]$g[$k]) }
    }
    # Repeated in order: the strategies are a ladder, tried first to last.
    if ($g.Contains('workerStrategy')) { foreach ($s in @($g['workerStrategy'])) { $list += @('--worker-strategy', [string]$s) } }
    if ($g.Contains('exposeCloudModels') -and $g['exposeCloudModels'] -eq $true) { $list += '--expose-cloud-models' }
    if ($g.Contains('usagePassthrough')) {
        if ($g['usagePassthrough']) { $list += '--usage-passthrough' } else { $list += '--no-usage-passthrough' }
    }
    if ($g.Contains('exposeMaxModels') -and -not $g['exposeMaxModels']) { $list += '--no-max-models' }
    # The explicit Codex-credit opt-in; dot_bridge refuses mode subagent without it.
    if ($g['allowCodexCredits'] -is [bool] -and $g['allowCodexCredits']) { $list += '--allow-codex-credits' }
    return @($list + '--json')
}

function Test-StringArray($Value) {
    if ($null -eq $Value -or $Value -is [string] -or $Value -isnot [Collections.IEnumerable]) { return $false }
    foreach ($v in $Value) { if ($v -isnot [string]) { return $false } }
    return $true
}

# The rule for a profile name or alias, in one place. Test-Config applies it to every
# saved config, and add, rename and discover apply it before they build a folder path
# from a name. Returns $null for a usable name.
function Get-NameProblem([string]$Name, [string]$Kind = 'name') {
    if ($Name -notmatch $script:NameRx) { return "'$Name' is not a valid $Kind (letters, digits, '.', '_', '-', up to 64 characters, starting with a letter or digit and not ending with a dot)" }
    if ($Name -match $script:DosDeviceRx) { return "'$Name' is reserved by Windows as a device name" }
    if ($script:ReservedNames -contains $Name) { return "'$Name' is reserved (it is a command name)" }
    return $null
}

# Writes one message per problem to the pipeline; nothing for a valid value.
function Test-EnvDict($Value, [string]$Where) {
    if ($null -eq $Value) { return }
    if ($Value -isnot [Collections.IDictionary]) { "${Where}: must be an object of NAME: value"; return }
    $seen = @{}
    foreach ($k in @($Value.Keys)) {
        if ($k -notmatch $script:EnvKeyRx) { "${Where}: '$k' is not a valid variable name" }
        elseif ($script:ManagedEnv -contains $k) { "${Where}: $k is managed by $($script:ToolName) and cannot be set" }
        # Windows ignores case in a variable name, so "Path" and "PATH" are one variable,
        # and which value won would depend on the order the keys were read in.
        elseif ($seen.ContainsKey($k)) { "${Where}: '$($seen[$k])' and '$k' name the same variable (Windows ignores case); keep one" }
        else { $seen[$k] = $k }
        $v = $Value[$k]
        if ($null -ne $v -and $v -isnot [string]) { "${Where}.${k}: value must be a string (or null to remove the variable)" }
        elseif ($v -is [string] -and $v.IndexOf([char]0) -ge 0) { "${Where}.${k}: value must not contain NUL bytes" }
    }
}

# A key spelled like a known key in another case is a typo the reader cannot see:
# JSON keys are case-sensitive, so "Root" is not "root" and would be ignored.
function Test-KeyCase($Dict, [string[]]$Known, [string]$Where) {
    foreach ($k in @($Dict.Keys)) {
        $hit = @($Known | Where-Object { $_ -ieq $k -and $_ -cne $k }) | Select-Object -First 1
        if ($hit) { "$Where${k}: keys are case-sensitive; this one is ignored. Did you mean '$hit'?" }
    }
}

# Returns Errors, Warnings and Issues. Each issue names the profiles it concerns,
# and one that names none concerns every profile; Assert-ConfigUsable reads that.
# Never throws for bad input; callers decide.
function Test-Config($Cfg) {
    $issues = [Collections.Generic.List[object]]::new()
    $E = { param([string]$m, [string[]]$on = @()) $issues.Add([pscustomobject]@{ Level = 'error'; Message = $m; Profiles = $on }) }
    $W = { param([string]$m, [string[]]$on = @()) $issues.Add([pscustomobject]@{ Level = 'warning'; Message = $m; Profiles = $on }) }
    $result = {
        [pscustomobject]@{
            Errors   = @($issues | Where-Object Level -EQ 'error' | ForEach-Object Message)
            Warnings = @($issues | Where-Object Level -EQ 'warning' | ForEach-Object Message)
            Issues   = $issues.ToArray()
        }
    }

    foreach ($m in @(Test-KeyCase $Cfg $script:TopKeys '')) { & $E $m }
    $ver = $Cfg['version']
    if (-not (Test-IsInteger $ver) -or $ver -lt 1) { & $E 'version: must be a positive integer' }
    elseif ($ver -gt $script:SchemaVersion) { & $W "version: $ver is newer than this script understands ($($script:SchemaVersion)); treat as read-only" }

    if ($Cfg['root'] -isnot [string] -or -not $Cfg['root']) { & $E 'root: must be a non-empty path' }
    else { try { [void](Get-FullPath $Cfg['root'] 'root') } catch { & $E "root: $($_.Exception.Message)" } }

    if ($Cfg['envMode'] -isnot [string] -or $Cfg['envMode'] -notin 'clean', 'inherit') { & $E "envMode: must be 'clean' or 'inherit'" }
    if (-not (Test-StringArray $Cfg['scrubEnv'])) { & $E 'scrubEnv: must be an array of variable names (wildcards allowed)' }
    foreach ($m in @(Test-EnvDict $Cfg['env'] 'env')) { & $E $m }

    if ($Cfg['app'] -isnot [Collections.IDictionary]) { & $E 'app: must be an object' }
    else {
        foreach ($m in @(Test-KeyCase $Cfg['app'] $script:AppKeys 'app.')) { & $E $m }
        $x = $Cfg['app']['exePath']
        if ($null -ne $x) {
            if ($x -isnot [string] -or -not $x.Trim()) { & $E 'app.exePath: must be a path string or null' }
            else {
                try {
                    $xf = Get-FullPath $x 'app.exePath'
                    if (-not (Test-LocalDrivePath $xf)) { & $E "app.exePath: '$xf' must be on a local drive letter" }
                    elseif ($xf -notmatch '\.exe\z') { & $E "app.exePath: '$xf' must point to an .exe file" }
                }
                catch { & $E "app.exePath: $($_.Exception.Message)" }
            }
        }
        $xa = $Cfg['app']['extraArgs']
        if (-not (Test-StringArray $xa)) { & $E 'app.extraArgs: must be an array of strings' }
        elseif (@($xa | Where-Object { $_.IndexOf([char]0) -ge 0 }).Count) { & $E 'app.extraArgs: must not contain NUL bytes' }
        elseif (Test-UserDataDirArg $xa) { & $E 'app.extraArgs: must not contain --user-data-dir (it is managed per profile)' }
    }
    if ($Cfg['launch'] -isnot [Collections.IDictionary]) { & $E 'launch: must be an object' }
    else {
        foreach ($m in @(Test-KeyCase $Cfg['launch'] $script:LaunchKeys 'launch.')) { & $E $m }
        $v = $Cfg['launch']['verifySeconds']
        if (-not (Test-IsInteger $v) -or $v -lt 0 -or $v -gt 300) { & $E 'launch.verifySeconds: must be an integer from 0 to 300' }
        if ($Cfg['launch']['via'] -isnot [string] -or $Cfg['launch']['via'] -notin 'cmd', 'direct') { & $E "launch.via: must be 'cmd' or 'direct'" }
    }
    if ($Cfg['profiles'] -isnot [Collections.IDictionary]) { & $E 'profiles: must be an object keyed by profile name'; return (& $result) }

    $protected = Get-ProtectedDirs
    # Lowercased name, alias or email -> who holds it. The built-in default holds its
    # name without an entry, so a clash with it concerns only the other profile.
    $claimed = @{ 'default' = [pscustomobject]@{ Profile = $null; Text = "the built-in 'default' profile" } }
    $dirs = [Collections.Generic.List[object]]::new()

    foreach ($name in @($Cfg['profiles'].Keys)) {
        $p = $Cfg['profiles'][$name]
        $where = "profiles.$name"
        $isDefault = $name -ieq 'default'
        $problem = Get-NameProblem $name
        if ($name -in $script:LaterCommands) { & $W "${where}: '$name' is a command name. Start the profile with 'launch $name', or rename it" $name }
        elseif ($problem) { & $E "${where}: $problem" $name; continue }
        if ($p -isnot [Collections.IDictionary]) { & $E "${where}: must be an object" $name; continue }
        foreach ($m in @(Test-KeyCase $p $script:ProfileKeys "$where.")) { & $E $m $name }

        $claim = {
            param($id, $kind)
            $k = $id.ToLowerInvariant()
            $owner = $claimed[$k]
            if ($null -eq $owner) { $claimed[$k] = [pscustomobject]@{ Profile = $name; Text = "profile '$name' ($kind)" } }
            elseif (-not ($isDefault -and $kind -eq 'name')) {
                & $E "${where}: $kind '$id' is already used by $($owner.Text)" (@($name) + @($owner.Profile | Where-Object { $_ }))
            }
        }
        & $claim $name 'name'

        $em = $p['email']
        if ($null -ne $em) {
            if ($em -isnot [string] -or $em -notmatch $script:EmailRx) { & $E "${where}.email: '$em' is not a valid email address" $name }
            else { & $claim $em 'email' }
        }
        $al = $p['aliases']
        if ($null -ne $al) {
            if (-not (Test-StringArray $al)) { & $E "${where}.aliases: must be an array of strings" $name }
            else {
                foreach ($a in $al) {
                    $problem = Get-NameProblem $a 'alias'
                    if ($a -in $script:LaterCommands) { & $W "${where}.aliases: '$a' is a command name. Use 'launch $a', or another alias" $name; $problem = $null }
                    if ($problem) { & $E "${where}.aliases: $problem" $name }
                    else { & $claim $a 'alias' }
                }
            }
        }
        foreach ($m in @(Test-EnvDict $p['env'] "$where.env")) { & $E $m $name }
        if ($p.Contains('delegateEffort') -and ($p['delegateEffort'] -isnot [string] -or $script:DelegateEfforts -cnotcontains $p['delegateEffort'])) {
            & $E "${where}.delegateEffort is invalid. Choose one of $($script:DelegateEfforts -join ', ')" $name
        }
        if ($p.Contains('setup') -and ($p['setup'] -isnot [string] -or $p['setup'] -cnotin 'auto', 'off')) {
            & $E "${where}.setup: must be 'auto' or 'off'" $name
        }
        $gateway = $p['gateway']
        if ($null -ne $gateway) {
            foreach ($m in @(Get-GatewayProblem $gateway)) { & $E "${where}.gateway$m" $name }
            if ($gateway -is [Collections.IDictionary] -and $gateway['mode'] -ceq 'dots-only') {
                & $W "${where}.gateway.mode: 'dots-only' is deprecated; write 'room'" $name
            }
            if ($gateway -is [Collections.IDictionary] -and @($gateway['workerStrategy']) -ccontains 'fork_full') {
                & $W "${where}.gateway.workerStrategy: fork_full still requires empty history or one verified seed turn." $name
            }
            if ($p['shareCodexHome'] -eq $true) { & $E "${where}.gateway: requires an isolated Codex home" $name }
        }
        if ($null -ne $p['notes'] -and $p['notes'] -isnot [string]) { & $E "${where}.notes: must be a string" $name }
        if ($null -ne $p['args']) {
            if (-not (Test-StringArray $p['args'])) { & $E "${where}.args: must be an array of strings" $name }
            elseif (@($p['args'] | Where-Object { $_.IndexOf([char]0) -ge 0 }).Count) { & $E "${where}.args: must not contain NUL bytes" $name }
            elseif (Test-UserDataDirArg $p['args']) { & $E "${where}.args: must not contain --user-data-dir (use userDataDir)" $name }
        }
        if ($null -ne $p['shareCodexHome'] -and $p['shareCodexHome'] -isnot [bool]) { & $E "${where}.shareCodexHome: must be true or false" $name }

        if ($isDefault) {
            foreach ($k in 'userDataDir', 'codexHomeDir', 'shareCodexHome', 'args') {
                if ($p.Contains($k) -and $null -ne $p[$k]) { & $E "${where}.${k}: not allowed on the built-in default profile (it always uses the app's own folders and ~/.codex)" $name }
            }
            continue
        }

        $udd = $null; $chd = $null
        if ($p['userDataDir'] -isnot [string] -or -not $p['userDataDir']) { & $E "${where}.userDataDir: required" $name }
        else { try { $udd = Get-FullPath $p['userDataDir'] "$where.userDataDir" } catch { & $E $_.Exception.Message $name } }
        if ($p['shareCodexHome'] -eq $true) {
            if ($null -ne $p['codexHomeDir']) { & $E "${where}: set codexHomeDir or shareCodexHome, not both" $name }
            & $W "${where}: shares ~/.codex with the default profile (auth.json, settings, threads and memories mix)" $name
        }
        elseif ($null -ne $p['codexHomeDir']) {
            if ($p['codexHomeDir'] -isnot [string] -or -not $p['codexHomeDir'].Trim()) { & $E "${where}.codexHomeDir: must be a non-empty path string" $name }
            else { try { $chd = Get-FullPath $p['codexHomeDir'] "$where.codexHomeDir" } catch { & $E $_.Exception.Message $name } }
        }
        elseif ($udd) { $chd = [IO.Path]::Combine($udd, '.codex') }

        # The home folder needs no rule of its own: it holds ~/.codex, so the overlap
        # rule below refuses it and every parent of it.
        foreach ($pair in @(, @('userDataDir', $udd)) + @(, @('codexHomeDir', $chd))) {
            $kind = $pair[0]; $path = $pair[1]
            if (-not $path) { continue }
            # A network path can name a protected folder by another route, such as
            # \\localhost\C$\Windows, which no rule here would recognise.
            if (-not (Test-LocalDrivePath $path)) { & $E "${where}.${kind}: '$path' is not on a drive letter; a profile folder cannot be a network path" $name; continue }
            if ([IO.Path]::GetPathRoot($path).TrimEnd('\') -ieq $path.TrimEnd('\')) { & $E "${where}.${kind}: cannot be a drive root" $name; continue }
            $realPath = Resolve-RealPath $path
            $pathsToCheck = @($path)
            if ($realPath -and -not (Test-PathEqual $realPath $path)) {
                if (-not (Test-LocalDrivePath $realPath)) { & $E "${where}.${kind}: '$path' resolves to '$realPath', which is not on a drive letter" $name; continue }
                if ([IO.Path]::GetPathRoot($realPath).TrimEnd('\') -ieq $realPath.TrimEnd('\')) { & $E "${where}.${kind}: '$path' resolves to a drive root" $name; continue }
                $pathsToCheck += $realPath
            }
            foreach ($cp in $pathsToCheck) {
                foreach ($pd in $protected) {
                    if (Test-PathOverlap $cp $pd.Path) { & $E "${where}.${kind}: '$path' overlaps $($pd.Why)" $name }
                }
            }
            $dirs.Add([pscustomobject]@{ Profile = $name; Kind = $kind; Path = $(if ($realPath) { $realPath } else { $path }) })
        }
        if ($udd -and $chd -and ((Test-PathEqual $udd $chd) -or (Test-PathWithin $udd $chd))) {
            & $E "${where}: userDataDir must not be the same as, or inside, codexHomeDir" $name
        }
    }

    for ($i = 0; $i -lt $dirs.Count; $i++) {
        for ($j = $i + 1; $j -lt $dirs.Count; $j++) {
            $a = $dirs[$i]; $b = $dirs[$j]
            if ($a.Profile -ine $b.Profile -and (Test-PathOverlap $a.Path $b.Path)) {
                & $E "profiles.$($a.Profile).$($a.Kind) and profiles.$($b.Profile).$($b.Kind) overlap ('$($a.Path)' / '$($b.Path)'); every profile needs its own folders" @($a.Profile, $b.Profile)
            }
        }
    }
    return (& $result)
}

#endregion
#region ---------------------------------------------------------------- profiles

function Get-ProfileView($Cfg, [string]$Name) {
    $p = $null
    foreach ($k in @($Cfg['profiles'].Keys)) { if ($k -ieq $Name) { $Name = $k; $p = $Cfg['profiles'][$k]; break } }
    $isDefault = $Name -ieq 'default'
    if ($null -eq $p) {
        if ($isDefault) { $p = @{} } else { throw "No profile named '$Name'." }
    }
    $udd = $null; $chd = $null; $share = $isDefault
    if (-not $isDefault) {
        $udd = Get-FullPath $p['userDataDir'] "profiles.$Name.userDataDir"
        $share = $p['shareCodexHome'] -eq $true
        if (-not $share) {
            $chd = if ($p['codexHomeDir']) { Get-FullPath $p['codexHomeDir'] "profiles.$Name.codexHomeDir" } else { [IO.Path]::Combine($udd, '.codex') }
        }
    }
    $envd = if ($p['env'] -is [Collections.IDictionary]) { $p['env'] } else { @{} }
    return [pscustomobject]@{
        Name              = if ($isDefault) { 'default' } else { $Name }
        IsDefault         = $isDefault
        Email             = if ($p['email'] -is [string]) { $p['email'] } else { $null }
        Aliases           = @(if (Test-StringArray $p['aliases']) { $p['aliases'] })
        UserDataDir       = $udd
        CodexHomeDir      = $chd
        SharesCodexHome   = $share
        # An alternate registry owns the stock home only when it explicitly includes default.
        UnmanagedDefault  = $isDefault -and ($ConfigPath -or $env:CG_PROFILES_CONFIG) -and -not $Cfg.profiles.Contains('default')
        EffectiveCodexDir = if ($chd) { $chd } else { [IO.Path]::Combine($HOME, '.codex') }
        Gateway           = $p['gateway']
        Setup             = $p['setup'] ?? 'auto'
        DelegateEffort    = if ($p.Contains('delegateEffort')) { $p['delegateEffort'] } else { 'xhigh' }
        Env               = $envd
        Args              = @(if (Test-StringArray $p['args']) { $p['args'] })
        Notes             = if ($p['notes'] -is [string]) { $p['notes'] } else { $null }
    }
}

function Get-AllProfileViews($Cfg) {
    $names = @($Cfg['profiles'].Keys | Where-Object { $_ -ine 'default' } | Sort-Object { $_.ToLowerInvariant() })
    $views = [Collections.Generic.List[object]]::new()
    $views.Add((Get-ProfileView $Cfg 'default'))
    foreach ($n in $names) {
        try { $views.Add((Get-ProfileView $Cfg $n)) } catch { Write-Warn "Skipping profile '$n': $($_.Exception.Message)" }
    }
    return $views
}

# Map of lowercased name/alias/email -> profile name.
function Get-IdentifierMap($Cfg) {
    $map = @{ 'default' = 'default' }
    foreach ($n in @($Cfg['profiles'].Keys)) {
        $p = $Cfg['profiles'][$n]
        $map[$n.ToLowerInvariant()] = $n
        if ($p -isnot [Collections.IDictionary]) { continue }
        if ($p['email'] -is [string]) { $map[$p['email'].ToLowerInvariant()] = $n }
        if (Test-StringArray $p['aliases']) { foreach ($a in $p['aliases']) { $map[$a.ToLowerInvariant()] = $n } }
    }
    return $map
}

function Resolve-ProfileName($Cfg, [string]$Id) {
    if ([string]::IsNullOrWhiteSpace($Id)) { throw 'Specify a profile by name, alias or email.' }
    $Id = $Id.Trim()
    foreach ($n in @('default') + @($Cfg['profiles'].Keys)) { if ($n -ieq $Id) { return $(if ($n -ieq 'default') { 'default' } else { $n }) } }
    $hits = [Collections.Generic.List[string]]::new()
    foreach ($n in @($Cfg['profiles'].Keys)) {
        $p = $Cfg['profiles'][$n]
        if ($p -isnot [Collections.IDictionary]) { continue }
        $aliasHit = (Test-StringArray $p['aliases']) -and (@($p['aliases']) -icontains $Id)
        $emailHit = $p['email'] -is [string] -and $p['email'] -ieq $Id
        if (($aliasHit -or $emailHit) -and -not $hits.Contains($n)) { $hits.Add($n) }
    }
    if ($hits.Count -eq 1) { return $hits[0] }
    if ($hits.Count -gt 1) { throw "'$Id' matches several profiles ($($hits -join ', ')). Use the profile name." }
    $known = @((Get-IdentifierMap $Cfg).Keys | Sort-Object)
    $pattern = '*' + [WildcardPattern]::Escape($Id.ToLowerInvariant()) + '*'
    $similar = @($known | Where-Object { $_ -like $pattern })
    $hint = if ($similar.Count) { " Did you mean: $($similar -join ', ')?" } else { " Known: $($known -join ', ')." }
    throw "No profile or command matches '$Id'.$hint"
}

function ConvertTo-ProfileName([string]$EmailAddress, $Cfg) {
    $parts = $EmailAddress.Split('@', 2)
    $base = ($parts[0].ToLowerInvariant() -replace '[^a-z0-9._-]', '-').Trim('.', '_', '-')
    if (-not $base) { $base = 'profile' }
    if ($base.Length -gt 48) { $base = $base.Substring(0, 48) }
    $domain = (($parts[1].Split('.')[0]).ToLowerInvariant() -replace '[^a-z0-9-]', '-').Trim('-')
    $taken = Get-IdentifierMap $Cfg
    $candidates = @($base) + @(if ($domain) { "$base-$domain" }) + @(2..99 | ForEach-Object { "$base-$_" })
    foreach ($c in $candidates) {
        if (-not (Get-NameProblem $c) -and -not $taken.ContainsKey($c)) { return $c }
    }
    throw "Could not derive a free profile name from '$EmailAddress'; pass one explicitly."
}

# Decodes ONLY the non-secret JWT payload claims (email, chatgpt_plan_type,
# chatgpt_subscription_active_until, chatgpt_account_id and chatgpt_user_id) from
# $CODEX_HOME/auth.json so show and doctor can report which account is signed in.
# Never returns, prints or logs any token or API key.
function ConvertFrom-Base64Url([string]$Segment) {
    $s = $Segment.Replace('-', '+').Replace('_', '/')
    $pad = (4 - ($s.Length % 4)) % 4
    if ($pad -gt 0) { $s += ('=' * $pad) }
    return [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($s))
}

function Get-PlanExpiryWarning([string]$PlanActiveUntil) {
    if ([string]::IsNullOrWhiteSpace($PlanActiveUntil)) { return $null }
    $dto = [datetimeoffset]::MinValue
    $ok = [datetimeoffset]::TryParse(
        $PlanActiveUntil.Trim(),
        [Globalization.CultureInfo]::InvariantCulture,
        [Globalization.DateTimeStyles]::AssumeUniversal -bor [Globalization.DateTimeStyles]::AdjustToUniversal,
        [ref]$dto
    )
    if (-not $ok) { return $null }
    $remaining = $dto.UtcDateTime - [DateTime]::UtcNow
    $dateStr = $dto.UtcDateTime.ToString('yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture)
    if ($remaining.TotalSeconds -le 0) { return "subscription expired on $dateStr ($PlanActiveUntil)" }
    if ($remaining.TotalDays -le 7) {
        $daysLeft = [int][Math]::Ceiling($remaining.TotalDays)
        return "subscription expires in $daysLeft day(s) ($dateStr)"
    }
    return $null
}

function Get-DetectedAccount($View) {
    $file = [IO.Path]::Combine($View.EffectiveCodexDir, 'auth.json')
    try {
        if (-not [IO.File]::Exists($file)) { return $null }
        $j = ConvertFrom-JsonText (ConvertFrom-ConfigBytes (Read-SharedBytes $file)) $file
        if ($j -isnot [Collections.IDictionary]) { return $null }
        $mode = if ($j['auth_mode'] -is [string] -and $j['auth_mode']) { $j['auth_mode'] } else { $null }
        $email = $null; $plan = $null; $planActiveUntil = $null; $accountId = $null; $userId = $null
        if ($j['tokens'] -is [Collections.IDictionary]) {
            foreach ($tokKey in @('id_token', 'access_token')) {
                $tok = $j['tokens'][$tokKey]
                if ($tok -isnot [string] -or -not $tok) { continue }
                $parts = $tok.Split('.')
                if ($parts.Count -lt 2 -or -not $parts[1]) { continue }
                try { $payload = ConvertFrom-JsonText (ConvertFrom-Base64Url $parts[1]) "$file ($tokKey payload)" }
                catch { continue }
                if ($payload -isnot [Collections.IDictionary]) { continue }
                if (-not $email -and $payload['email'] -is [string] -and $payload['email']) { $email = $payload['email'] }
                $authClaim = $payload['https://api.openai.com/auth']
                if ($authClaim -is [Collections.IDictionary]) {
                    if (-not $plan -and $authClaim['chatgpt_plan_type'] -is [string] -and $authClaim['chatgpt_plan_type']) {
                        $plan = $authClaim['chatgpt_plan_type']
                    }
                    if (-not $planActiveUntil -and $authClaim['chatgpt_subscription_active_until'] -is [string] -and $authClaim['chatgpt_subscription_active_until'].Trim()) {
                        $planActiveUntil = $authClaim['chatgpt_subscription_active_until'].Trim()
                    }
                    if (-not $accountId -and $authClaim['chatgpt_account_id'] -is [string] -and $authClaim['chatgpt_account_id'].Trim()) {
                        $accountId = $authClaim['chatgpt_account_id'].Trim()
                    }
                    if (-not $userId -and $authClaim['chatgpt_user_id'] -is [string] -and $authClaim['chatgpt_user_id'].Trim()) {
                        $userId = $authClaim['chatgpt_user_id'].Trim()
                    }
                }
            }
        }
        if (-not $email -and -not $mode -and -not $accountId) { return $null }
        return [pscustomobject]@{
            Email           = $email
            Plan            = $plan
            PlanActiveUntil = $planActiveUntil
            AccountId       = $accountId
            UserId          = $userId
            AuthMode        = $mode
        }
    }
    catch { Write-Trace "Could not read account metadata from ${file}: $($_.Exception.Message)" }
    return $null
}

function Get-DetectedEmail($View) {
    $acc = Get-DetectedAccount $View
    if ($acc -and $acc.Email) { return $acc.Email }
    return $null
}

#endregion

#region ---------------------------------------------------------------- app discovery

# An Electron/Owl app ships resources\app.asar (or an unpacked resources\app) next to
# its exe. This separates the desktop app from the standalone codex CLI binary.
function Test-ElectronAppExe([string]$Exe) {
    if (-not $Exe) { return $false }
    try {
        if (-not [IO.File]::Exists($Exe)) { return $false }
        $dir = [IO.Path]::GetDirectoryName($Exe)
        return [IO.File]::Exists([IO.Path]::Combine($dir, 'resources', 'app.asar')) -or [IO.Directory]::Exists([IO.Path]::Combine($dir, 'resources', 'app'))
    }
    catch { return $false }
}

function Test-ChatGptProcessExe([string]$Exe) {
    if (Test-ElectronAppExe $Exe) { return $true }
    if ($Exe -and $Exe -match '[\\/]WindowsApps[\\/]chatgpt-desktop\.exe\z') { return $true }
    return $false
}

function Get-ExeVersion([string]$Exe) {
    try {
        $vi = [Diagnostics.FileVersionInfo]::GetVersionInfo($Exe)
        if ($vi.ProductVersion) { return $vi.ProductVersion.Trim() }
    }
    catch {
        # An unreadable version resource means "version unknown", and callers print a dash.
        $null = $_
    }
    return $null
}

function Get-ManifestApp([string]$InstallDir) {
    try {
        $manifest = [IO.Path]::Combine($InstallDir, 'AppxManifest.xml')
        if (-not [IO.File]::Exists($manifest)) { return $null }
        $x = [xml][IO.File]::ReadAllText($manifest)
        $apps = @($x.DocumentElement.GetElementsByTagName('Application'))
        $ordered = @($apps | Where-Object { $_.GetAttribute('Id') -eq 'App' }) + @($apps | Where-Object { $_.GetAttribute('Id') -ne 'App' })
        foreach ($a in $ordered) {
            $rel = $a.GetAttribute('Executable')
            if (-not $rel) { continue }
            $exe = [IO.Path]::GetFullPath([IO.Path]::Combine($InstallDir, $rel))
            if (-not (Test-PathWithin $exe $InstallDir)) { continue }
            if (-not (Test-ElectronAppExe $exe)) { continue }
            $logoDirs = [Collections.Generic.List[string]]::new()
            foreach ($ve in @($a.GetElementsByTagName('VisualElements', '*'))) {
                foreach ($attr in @($ve.Attributes)) {
                    if ($attr.Value -match '\.png$') {
                        $d = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath([IO.Path]::Combine($InstallDir, $attr.Value)))
                        if ((Test-PathWithin $d $InstallDir) -and -not $logoDirs.Contains($d)) { $logoDirs.Add($d) }
                    }
                }
            }
            $aliasName = $null
            foreach ($ea in @($a.GetElementsByTagName('ExecutionAlias', '*'))) {
                $val = $ea.GetAttribute('Alias')
                if ($val -and $val -notmatch '[\\/]' -and $val -match '\.exe\z') { $aliasName = $val; break }
            }
            return [pscustomobject]@{
                Exe        = $exe
                AppId      = $a.GetAttribute('Id')
                LogoDirs   = $logoDirs.ToArray()
                AliasName  = $aliasName
            }
        }
    }
    catch { Write-Trace "Could not read manifest in ${InstallDir}: $($_.Exception.Message)" }
    return $null
}

function Get-ObjectProperty($Obj, [string]$Name) {
    if ($null -eq $Obj) { return $null }
    $prop = $Obj.PSObject.Properties[$Name]
    if ($prop) { return $prop.Value }
    return $null
}

function New-AppCandidate([string]$Exe, [string]$Source, $Version, [string]$InstallDir, [string]$Family, [string[]]$LogoDirs, [Nullable[bool]]$IsElectron = $null, [string]$AppId = $null, [string]$TargetExe = $null) {
    $isEl = if ($null -ne $IsElectron) { [bool]$IsElectron } else { Test-ElectronAppExe $Exe }
    $validFamily = $Family -and $Family -match '^[A-Za-z0-9._-]+_[A-Za-z0-9]{13}\z'
    $validAppId = $AppId -and $AppId -match '^[A-Za-z0-9._-]{1,64}\z'
    $aumid = if ($validFamily -and $validAppId) { "$Family!$AppId" } else { $null }
    return [pscustomobject]@{
        Exe           = $Exe
        Source        = $Source
        Version       = if ($Version) { [string]$Version } else { Get-ExeVersion $Exe }
        InstallDir    = $InstallDir
        PackageFamily = $Family
        AppId         = $AppId
        Aumid         = $aumid
        TargetExe     = if ($TargetExe) { $TargetExe } else { $Exe }
        LogoDirs      = @($LogoDirs)
        IsElectron    = $isEl
    }
}

# The installed MSIX packages that are the ChatGPT Desktop, read in a
# runspace of their own so -WhatIf never prints Appx module import lines and no
# module leaks into a caller's session. Excludes framework packages such as
# OpenAI.CodexPrimaryRuntime.*.
function Get-ChatGptPackages {
    $ps = [PowerShell]::Create()
    try {
        $pkgs = @($ps.AddCommand('Get-AppxPackage').AddParameter('Name', 'OpenAI.Codex').Invoke() | Where-Object { -not $_.IsFramework })
        if (-not $pkgs.Count) {
            $ps.Commands.Clear()
            $pkgs = @($ps.AddCommand('Get-AppxPackage').Invoke() | Where-Object {
                    -not $_.IsFramework -and $_.Name -match '^OpenAI\.(Codex|ChatGPT)(\.|$)' -and $_.Name -notmatch 'PrimaryRuntime'
                })
        }
        if (-not $pkgs.Count -and $ps.HadErrors) { throw @($ps.Streams.Error)[0].Exception }
        return $pkgs
    }
    finally { $ps.Dispose() }
}

# Every way we know to locate the app, best first. Preferring the MSIX execution alias
# (chatgpt-desktop.exe) preserves full MSIX package identity so both default and
# isolated profiles get the primary runtime framework and fast startup, while keeping
# direct MSIX and non-MSIX installs as automatic fallbacks across future updates.
function Find-ChatGptAppCandidates($Cfg) {
    $out = [Collections.Generic.List[object]]::new()

    $override = if ($AppExe) { $AppExe } elseif ($Cfg -and $Cfg['app'] -is [Collections.IDictionary] -and $Cfg['app']['exePath']) { $Cfg['app']['exePath'] } else { $null }
    if ($override) {
        $o = Get-FullPath $override 'app.exePath'
        if ([IO.File]::Exists($o)) { $out.Add((New-AppCandidate $o 'override')) }
        else { Write-Warn "Configured app path '$o' does not exist; falling back to discovery." }
    }

    $msixFound = [Collections.Generic.List[object]]::new()
    try {
        foreach ($p in @(Get-ChatGptPackages | Sort-Object { [version]$_.Version } -Descending)) {
            if (-not $p.InstallLocation) { continue }
            $m = Get-ManifestApp $p.InstallLocation
            if ($m) {
                $msixFound.Add([pscustomobject]@{
                        Exe = $m.Exe; Source = 'msix'; Version = [string]$p.Version
                        InstallDir = $p.InstallLocation; Family = $p.PackageFamilyName
                        AppId = $m.AppId; LogoDirs = $m.LogoDirs; AliasName = $m.AliasName
                    })
            }
        }
    }
    catch { Write-Trace "Get-AppxPackage unavailable: $($_.Exception.Message)" }

    $repo = 'HKCU:\Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages'
    try {
        $keys = @(Get-ChildItem -LiteralPath $repo -ErrorAction Stop | Where-Object { $_.PSChildName -match '^OpenAI\.(?:Codex|ChatGPT)_[0-9.]+_[^_]*__\w+$' })
        foreach ($k in @($keys | Sort-Object { [version]($_.PSChildName.Split('_')[1]) } -Descending)) {
            $parts = $k.PSChildName.Split('_')
            $root = $null
            # A key without the value is a stale registration; the next key is tried.
            try { $root = Get-ItemPropertyValue -LiteralPath $k.PSPath -Name 'PackageRootFolder' -ErrorAction Stop } catch { $null = $_ }
            if (-not $root -or -not [IO.Directory]::Exists($root)) { continue }
            $m = Get-ManifestApp $root
            if ($m) {
                $msixFound.Add([pscustomobject]@{
                        Exe = $m.Exe; Source = 'msix-registry'; Version = $parts[1]
                        InstallDir = $root; Family = "$($parts[0])_$($parts[-1])"
                        AppId = $m.AppId; LogoDirs = $m.LogoDirs; AliasName = $m.AliasName
                    })
            }
        }
    }
    catch { Write-Trace "Package repository not readable: $($_.Exception.Message)" }

    # Prefer the MSIX execution alias paired with the discovered package metadata.
    if ($env:LOCALAPPDATA) {
        $primaryMsix = $msixFound | Select-Object -First 1
        $aliasNames = [Collections.Generic.List[string]]::new()
        if ($primaryMsix -and $primaryMsix.AliasName) { $aliasNames.Add($primaryMsix.AliasName) }
        if (-not $aliasNames.Contains('chatgpt-desktop.exe')) { $aliasNames.Add('chatgpt-desktop.exe') }
        foreach ($an in $aliasNames) {
            $aliasPath = [IO.Path]::Combine($env:LOCALAPPDATA, 'Microsoft', 'WindowsApps', $an)
            if ([IO.File]::Exists($aliasPath)) {
                if ($primaryMsix) {
                    $out.Add((New-AppCandidate $aliasPath 'msix-alias' $primaryMsix.Version $primaryMsix.InstallDir $primaryMsix.Family $primaryMsix.LogoDirs $true $primaryMsix.AppId $primaryMsix.Exe))
                }
                else {
                    $out.Add((New-AppCandidate $aliasPath 'execution-alias'))
                }
                break
            }
        }
    }

    foreach ($m in $msixFound) {
        $out.Add((New-AppCandidate $m.Exe $m.Source $m.Version $m.InstallDir $m.Family $m.LogoDirs $null $m.AppId $m.Exe))
    }

    if ($env:LOCALAPPDATA) {
        foreach ($rel in @(
                @('Programs', 'OpenAI', 'ChatGPT', 'ChatGPT.exe'),
                @('Programs', 'OpenAI', 'Codex', 'ChatGPT.exe'),
                @('Programs', 'ChatGPT', 'ChatGPT.exe'),
                @('Programs', 'Codex', 'ChatGPT.exe')
            )) {
            $e = [IO.Path]::Combine([string[]]@($env:LOCALAPPDATA) + $rel)
            if (Test-ElectronAppExe $e) { $out.Add((New-AppCandidate $e 'per-user-install')) }
        }
    }
    if ($env:ProgramFiles) {
        foreach ($rel in @(
                @('OpenAI', 'ChatGPT', 'ChatGPT.exe'),
                @('OpenAI', 'Codex', 'ChatGPT.exe'),
                @('ChatGPT', 'ChatGPT.exe')
            )) {
            $e = [IO.Path]::Combine([string[]]@($env:ProgramFiles) + $rel)
            if (Test-ElectronAppExe $e) { $out.Add((New-AppCandidate $e 'machine-install')) }
        }
    }
    foreach ($i in @(Get-ChatGptInstances)) { $out.Add((New-AppCandidate $i.Exe 'running-process')) }

    $seen = @{}
    return @($out | Where-Object { $k = $_.Exe.ToLowerInvariant(); if ($seen.ContainsKey($k)) { $false } else { $seen[$k] = 1; $true } })
}

function Find-ChatGptApp($Cfg) {
    if ($script:AppCache) { return $script:AppCache }
    $pick = @(Find-ChatGptAppCandidates $Cfg) | Select-Object -First 1
    if (-not $pick) {
        Stop-CannotRun "Could not find the ChatGPT Desktop. Install it, or set app.exePath in $($script:ConfigFile) (or pass -AppExe)."
    }
    $script:AppCache = $pick
    return $pick
}

#endregion
#region ---------------------------------------------------------------- icon

function Read-PngSize([string]$Path) {
    try {
        $fs = [IO.File]::OpenRead($Path)
        try {
            $b = [byte[]]::new(24)
            if ($fs.Read($b, 0, 24) -lt 24) { return $null }
        }
        finally { $fs.Dispose() }
        if ($b[0] -ne 0x89 -or $b[1] -ne 0x50 -or $b[2] -ne 0x4E -or $b[3] -ne 0x47) { return $null }
        $w = ([int]$b[16] -shl 24) -bor ([int]$b[17] -shl 16) -bor ([int]$b[18] -shl 8) -bor [int]$b[19]
        $h = ([int]$b[20] -shl 24) -bor ([int]$b[21] -shl 16) -bor ([int]$b[22] -shl 8) -bor [int]$b[23]
        return [pscustomobject]@{ Width = $w; Height = $h }
    }
    catch { return $null }
}

# A Vista+ .ico may embed a PNG directly: 6-byte header + one 16-byte entry + the PNG.
function Write-IcoFromPng([byte[]]$Png, [int]$Size, [string]$Path) {
    $ms = [IO.MemoryStream]::new()
    $bw = [IO.BinaryWriter]::new($ms)
    $dim = if ($Size -ge 256) { 0 } else { $Size }
    $bw.Write([uint16]0); $bw.Write([uint16]1); $bw.Write([uint16]1)
    $bw.Write([byte]$dim); $bw.Write([byte]$dim); $bw.Write([byte]0); $bw.Write([byte]0)
    $bw.Write([uint16]1); $bw.Write([uint16]32); $bw.Write([uint32]$Png.Length); $bw.Write([uint32]22)
    $bw.Write($Png); $bw.Flush()
    $tmp = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    [IO.File]::WriteAllBytes($tmp, $ms.ToArray())
    [IO.File]::Move($tmp, $Path, $true)
}

# Shortcut icons must not point into the versioned install folder (it moves on every
# MSIX update), so the icon is copied to ~/.cg_profiles.d/icons once.
function Get-StableIconPath($App, [switch]$Refresh) {
    $iconDir = [IO.Path]::Combine($script:DataDir, 'icons')
    $ico = [IO.Path]::Combine($iconDir, 'chatgpt.ico')
    if (-not $Refresh -and [IO.File]::Exists($ico)) { return $ico }
    [void][IO.Directory]::CreateDirectory($iconDir)

    # Prefer the bundled multi-size .ico shipped in app\resources when present.
    if ($App.InstallDir) {
        foreach ($name in @('icon-chatgpt.ico', 'chatgpt-app-dark.ico', 'chatgpt-app-light.ico')) {
            $bundled = [IO.Path]::Combine($App.InstallDir, 'app', 'resources', $name)
            if ([IO.File]::Exists($bundled)) {
                try {
                    $tmp = "$ico.$([guid]::NewGuid().ToString('N')).tmp"
                    [IO.File]::WriteAllBytes($tmp, (Read-SharedBytes $bundled))
                    [IO.File]::Move($tmp, $ico, $true)
                    return $ico
                }
                catch { Write-Trace "Bundled icon copy failed: $($_.Exception.Message)" }
            }
        }
    }

    $dirs = @($App.LogoDirs | Where-Object { $_ })
    if (-not $dirs.Count -and $App.InstallDir) {
        $dirs = @([IO.Path]::Combine($App.InstallDir, 'assets'), [IO.Path]::Combine($App.InstallDir, 'Assets'))
    }
    $best = $null; $bestScore = -1
    foreach ($d in $dirs) {
        if (-not [IO.Directory]::Exists($d)) { continue }
        foreach ($f in [IO.Directory]::EnumerateFiles($d, '*.png')) {
            $s = Read-PngSize $f
            if (-not $s -or $s.Width -ne $s.Height -or $s.Width -gt 256 -or $s.Width -lt 16) { continue }
            $leaf = [IO.Path]::GetFileName($f)
            $variant = if ($leaf -match 'lightunplated') { 0 } elseif ($leaf -match 'unplated') { 2 } else { 1 }
            $score = $s.Width * 10 + $variant
            if ($score -gt $bestScore) { $bestScore = $score; $best = [pscustomobject]@{ Path = $f; Size = $s.Width } }
        }
    }
    try {
        if ($best) { Write-IcoFromPng ([IO.File]::ReadAllBytes($best.Path)) $best.Size $ico; return $ico }
        Add-Type -AssemblyName System.Drawing
        $icon = [Drawing.Icon]::ExtractAssociatedIcon($App.Exe)
        if ($icon) {
            $tmp = "$ico.$([guid]::NewGuid().ToString('N')).tmp"
            try {
                $fs = [IO.File]::Create($tmp)
                try { $icon.Save($fs) } finally { $fs.Dispose(); $icon.Dispose() }
                if ([IO.FileInfo]::new($tmp).Length -gt 0) {
                    [IO.File]::Move($tmp, $ico, $true)
                    return $ico
                }
            }
            finally {
                if ([IO.File]::Exists($tmp)) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
            }
        }
    }
    catch { Write-Trace "Icon extraction failed: $($_.Exception.Message)" }
    return $App.Exe
}

#endregion
#region ---------------------------------------------------------------- processes

# Main (browser) processes of the ChatGPT Desktop, with the --user-data-dir
# each was started with and all descendant PIDs (Chromium utilities, codex.exe
# app-server/exec-server, codex-code-mode-host.exe, codex-computer-use-swift.exe).
function Get-ChatGptInstances {
    $list = [Collections.Generic.List[object]]::new()
    $procs = @()
    $mySession = [Diagnostics.Process]::GetCurrentProcess().SessionId
    try {
        $procs = @(Get-CimInstance -ClassName Win32_Process -Filter "SessionId=$mySession AND (Name='ChatGPT.exe' OR Name='codex.exe' OR Name='codex-code-mode-host.exe' OR Name='codex-computer-use-swift.exe')" -ErrorAction Stop -Verbose:$false)
    }
    catch { Write-Trace "Process query failed: $($_.Exception.Message)"; return $list }

    $childrenByParent = @{}
    $procByPid = @{}
    foreach ($p in $procs) {
        $pidInt = [int]$p.ProcessId
        $ppidInt = [int]$p.ParentProcessId
        $procByPid[$pidInt] = $p
        if (-not $childrenByParent.ContainsKey($ppidInt)) { $childrenByParent[$ppidInt] = [Collections.Generic.List[int]]::new() }
        $childrenByParent[$ppidInt].Add($pidInt)
    }

    foreach ($p in $procs) {
        if ($p.Name -ine 'ChatGPT.exe') { continue }
        $cl = [string]$p.CommandLine
        if (-not $cl) { continue }
        $argv = @(Split-CommandLine $cl)
        if (@($argv | Where-Object { $_ -like '--type=*' }).Count) { continue }
        $exe = if ($p.ExecutablePath) { [string]$p.ExecutablePath } elseif ($argv.Count) { $argv[0] } else { $null }
        if (-not (Test-ChatGptProcessExe $exe)) { continue }
        $udd = Get-UserDataDirArg $argv
        $full = $null
        if ($udd) { try { $full = Get-FullPath $udd } catch { $full = $udd } }

        # Walk the descendant graph rooted at this main ChatGPT.exe process,
        # requiring child CreationDate > parent CreationDate to avoid PID reuse.
        $rootPid = [int]$p.ProcessId
        $descendants = [Collections.Generic.List[int]]::new()
        $codexPids = [Collections.Generic.List[int]]::new()
        $procSpecs = [Collections.Generic.List[object]]::new()
        $procSpecs.Add([pscustomobject]@{
                Pid        = $rootPid
                Name       = [IO.Path]::GetFileNameWithoutExtension([string]$p.Name)
                StartedUtc = if ($p.CreationDate) { ([datetime]$p.CreationDate).ToUniversalTime() } else { $null }
            })
        $visited = [Collections.Generic.HashSet[int]]::new()
        [void]$visited.Add($rootPid)
        $queue = [Collections.Generic.Queue[int]]::new()
        $queue.Enqueue($rootPid)
        while ($queue.Count -gt 0) {
            $cur = $queue.Dequeue()
            $parentProc = $procByPid[$cur]
            if (-not $childrenByParent.ContainsKey($cur)) { continue }
            foreach ($cid in $childrenByParent[$cur]) {
                $cp = $procByPid[$cid]
                if (-not $cp -or -not $parentProc -or -not $cp.CreationDate -or -not $parentProc.CreationDate -or ([datetime]$cp.CreationDate) -le ([datetime]$parentProc.CreationDate)) {
                    continue
                }
                if (-not $visited.Add($cid)) { continue }
                $descendants.Add($cid)
                if ($cp) {
                    $procSpecs.Add([pscustomobject]@{
                            Pid        = $cid
                            Name       = [IO.Path]::GetFileNameWithoutExtension([string]$cp.Name)
                            StartedUtc = if ($cp.CreationDate) { ([datetime]$cp.CreationDate).ToUniversalTime() } else { $null }
                        })
                    if ($cp.Name -ieq 'codex.exe') { $codexPids.Add($cid) }
                }
                $queue.Enqueue($cid)
            }
        }

        $list.Add([pscustomobject]@{
                Pid            = $rootPid
                ParentPid      = [int]$p.ParentProcessId
                Exe            = $exe
                UserDataDir    = $full
                Started        = $p.CreationDate
                CodexPids      = $codexPids.ToArray()
                DescendantPids = $descendants.ToArray()
                ProcessSpecs   = $procSpecs.ToArray()
            })
    }
    return $list
}

function Test-InstanceMatch($Instance, $View) {
    if ($View.IsDefault) { return -not $Instance.UserDataDir }
    return [bool]($Instance.UserDataDir -and (Test-PathEqual $Instance.UserDataDir $View.UserDataDir))
}

function Get-DirActivityUtc([string]$Dir, [string]$ExcludeDir = $null) {
    $latest = [datetime]::MinValue
    if (-not $Dir) { return $latest }
    foreach ($d in @(
            $Dir,
            [IO.Path]::Combine($Dir, 'Default'),
            [IO.Path]::Combine($Dir, 'Crashpad'),
            [IO.Path]::Combine($Dir, 'sentry'),
            [IO.Path]::Combine($Dir, 'logs'),
            [IO.Path]::Combine($Dir, 'web', 'Codex')
        )) {
        if (-not [IO.Directory]::Exists($d)) { continue }
        foreach ($e in [IO.DirectoryInfo]::new($d).EnumerateFileSystemInfos()) {
            if (($e.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
            # Creating <UserDataDir>\.codex before launch must not read as an app write.
            if ($e.Name -ieq '.codex' -and $e -is [IO.DirectoryInfo]) { continue }
            if ($ExcludeDir -and (Test-PathEqual $e.FullName $ExcludeDir)) { continue }
            if ($e.LastWriteTimeUtc -gt $latest) { $latest = $e.LastWriteTimeUtc }
        }
    }
    return $latest
}

function Get-CodexActivityUtc([string]$CodexDir) {
    $latest = [datetime]::MinValue
    if (-not $CodexDir) { return $latest }
    foreach ($d in @(
            $CodexDir,
            [IO.Path]::Combine($CodexDir, 'sqlite'),
            [IO.Path]::Combine($CodexDir, '.sandbox'),
            [IO.Path]::Combine($CodexDir, 'logs'),
            [IO.Path]::Combine($CodexDir, 'plugins'),
            [IO.Path]::Combine($CodexDir, 'vendor_imports')
        )) {
        if (-not [IO.Directory]::Exists($d)) { continue }
        foreach ($e in [IO.DirectoryInfo]::new($d).EnumerateFileSystemInfos()) {
            # Ignore reparse points so shared links never read as a fresh write inside this profile.
            if (($e.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
            if ($e.LastWriteTimeUtc -gt $latest) { $latest = $e.LastWriteTimeUtc }
        }
    }
    return $latest
}

# Verifies a PID still belongs to the same process (same name and start time within
# one CIM microsecond) so a recycled PID is never touched after waiting.
function Get-VerifiedProcess($Spec) {
    $pr = Get-Process -Id $Spec.Pid -ErrorAction SilentlyContinue
    if (-not $pr) { return $null }
    if ($Spec.Name -and $pr.ProcessName -ine $Spec.Name) { return $null }
    if (-not $Spec.StartedUtc) { return $null }
    try {
        $null = $pr.Handle
        $diff = [math]::Abs(($pr.StartTime.ToUniversalTime() - $Spec.StartedUtc).Ticks)
        if ($diff -ge 10) { return $null }
    }
    catch { return $null }
    return $pr
}

# A process that runs but cannot be compared is not gone.
function Test-ProcessGone($Spec) {
    $pr = $null
    try {
        $pr = [Diagnostics.Process]::GetProcessById($Spec.Pid)
        if ($pr.HasExited -or ($Spec.Name -and $pr.ProcessName -ine $Spec.Name)) { return $true }
        if (-not $Spec.StartedUtc) { return $false }
        return [math]::Abs(($pr.StartTime.ToUniversalTime() - $Spec.StartedUtc).Ticks) -ge 10
    }
    catch [ArgumentException] { return $true }
    catch { return $false }
    finally { if ($pr) { $pr.Dispose() } }
}

function Wait-SpecsExit([object[]]$Specs, [int]$Seconds) {
    $deadline = [DateTime]::UtcNow.AddSeconds($Seconds)
    do {
        $alive = @($Specs | Where-Object { -not (Test-ProcessGone $_) })
        if (-not $alive.Count) { return $true }
        Start-Sleep -Milliseconds 300
    } while ([DateTime]::UtcNow -lt $deadline)
    return $false
}

# CloseMainWindow first. ChatGPT Desktop can keep running in the tray or leave app-server
# processes running. A stop that must end the process needs -Force and cleans up the
# whole descendant tree belonging to that instance alone, verifying start time per PID.
function Stop-ProfileInstances {
    [CmdletBinding(SupportsShouldProcess)]
    param($View, [object[]]$Instances)
    $ids = @($Instances | ForEach-Object { $_.Pid })
    $specByPid = @{}
    foreach ($inst in $Instances) {
        if ($inst.PSObject.Properties['ProcessSpecs'] -and $inst.ProcessSpecs) {
            foreach ($sp in $inst.ProcessSpecs) { $specByPid[[int]$sp.Pid] = $sp }
        }
        else {
            $specByPid[[int]$inst.Pid] = [pscustomobject]@{ Pid = [int]$inst.Pid; Name = 'ChatGPT'; StartedUtc = if ($inst.Started) { ([datetime]$inst.Started).ToUniversalTime() } else { $null } }
            foreach ($dp in @($inst.DescendantPids)) {
                if ($dp -and -not $specByPid.ContainsKey([int]$dp)) {
                    $specByPid[[int]$dp] = [pscustomobject]@{ Pid = [int]$dp; Name = $null; StartedUtc = $null }
                }
            }
        }
    }
    $allSpecs = @($specByPid.Values)
    if (-not $PSCmdlet.ShouldProcess("ChatGPT/Codex profile '$($View.Name)' (pid $($ids -join ', '))", 'Close')) {
        if ($WhatIfPreference) { return $false }
        throw 'Cancelled.'
    }
    foreach ($id in $ids) {
        $pr = Get-VerifiedProcess $specByPid[[int]$id]
        if ($pr) { [void]$pr.CloseMainWindow() }
    }
    if (Wait-SpecsExit $allSpecs 15) { Write-Ok "Closed '$($View.Name)'."; return $true }
    if (-not $Force) {
        if (-not $View.IsDefault) {
            throw "'$($View.Name)' is still running. Use 'launch $($View.Name)' to reopen its window or 'stop $($View.Name) -Force' to terminate this profile."
        }
        throw "'$($View.Name)' is still running (it probably went to the tray). Quit it from the tray icon, or add -Force to terminate it."
    }
    foreach ($sp in $allSpecs) {
        $pr = Get-VerifiedProcess $sp
        if ($pr) { try { $pr.Kill() } catch [InvalidOperationException] { $null = $_ } }
        elseif (-not (Test-ProcessGone $sp)) { Write-Warn "Skipped pid $($sp.Pid): its start time could not be verified." }
    }
    if (-not (Wait-SpecsExit $allSpecs 10)) {
        $left = @($allSpecs | Where-Object { -not (Test-ProcessGone $_) } | ForEach-Object { $_.Pid })
        throw "Could not stop pid $($left -join ', ')."
    }
    Write-Warn "Terminated '$($View.Name)'."
    return $true
}

#endregion

#region ---------------------------------------------------------------- environment

function Test-WildcardAny([string]$Name, [string[]]$Patterns) {
    foreach ($p in @($Patterns)) { if ($p -and $Name -like $p) { return $true } }
    return $false
}

# "clean": what a fresh Start-menu launch gets (machine + user registry environment,
# user PATH appended to machine PATH, plus per-session variables), regardless of the
# shell this script runs in. "inherit": the current process environment.
function Get-BaseEnvironment([string]$Mode) {
    $envd = [Collections.Generic.Dictionary[string, string]]::new([StringComparer]::OrdinalIgnoreCase)
    if ($Mode -eq 'inherit') {
        foreach ($de in [Environment]::GetEnvironmentVariables().GetEnumerator()) { $envd[[string]$de.Key] = [string]$de.Value }
        return $envd
    }
    # Same layering as Windows' CreateEnvironmentBlock: machine, then the logon session's
    # own variables (the machine block carries USERNAME=SYSTEM), then the user's.
    # .NET already expands REG_EXPAND_SZ when reading registry environment targets, so
    # values are kept as read rather than re-expanded against the caller's process env.
    $machine = [Environment]::GetEnvironmentVariables('Machine')
    foreach ($k in @($machine.Keys)) { $envd[[string]$k] = [string]$machine[$k] }
    foreach ($n in $script:SessionEnvVars) {
        $v = [Environment]::GetEnvironmentVariable($n)
        if ($v) { $envd[$n] = $v }
    }
    # Authoritative OS profile paths in clean mode, immune to shell overrides.
    $fpUser = [Environment]::GetFolderPath('UserProfile')
    $fpAppData = [Environment]::GetFolderPath('ApplicationData')
    $fpLocalAppData = [Environment]::GetFolderPath('LocalApplicationData')
    if ($fpUser) { $envd['USERPROFILE'] = $fpUser }
    if ($fpAppData) { $envd['APPDATA'] = $fpAppData }
    if ($fpLocalAppData) { $envd['LOCALAPPDATA'] = $fpLocalAppData }
    $user = [Environment]::GetEnvironmentVariables('User')
    foreach ($k in @($user.Keys)) {
        $v = [string]$user[$k]
        if ($k -ieq 'Path' -and $envd.ContainsKey('Path')) { $envd['Path'] = $envd['Path'].TrimEnd(';') + ';' + $v }
        else { $envd[[string]$k] = $v }
    }
    # A plain return: PowerShell does not unroll an IDictionary.
    return $envd
}

# Takes the variables of another Codex or OpenAI setup out of $Envd and puts the profile's own in.
function Set-ProfileVariables($Cfg, $View, $Envd) {
    # The built-in patterns always apply: a config can add to them, not empty them.
    # A variable the app should get goes in env, which is applied after the scrub.
    $patterns = $script:DefaultScrub + @($Cfg['scrubEnv']) + $script:ManagedEnv
    $scrubbed = [Collections.Generic.List[string]]::new()
    foreach ($k in @($Envd.Keys)) {
        if (Test-WildcardAny $k $patterns) { [void]$Envd.Remove($k); $scrubbed.Add($k) }
    }
    $applied = [Collections.Generic.List[string]]::new()
    foreach ($src in @($Cfg['env'], $View.Env)) {
        if ($src -isnot [Collections.IDictionary]) { continue }
        foreach ($k in @($src.Keys)) {
            if ($null -eq $src[$k]) { [void]$Envd.Remove([string]$k) } else { $Envd[[string]$k] = [string]$src[$k] }
            $applied.Add([string]$k)
        }
    }
    return [pscustomobject]@{ Scrubbed = $scrubbed.ToArray(); Applied = $applied.ToArray() }
}

function New-LaunchSpec($Cfg, $View, $App) {
    $envd = Get-BaseEnvironment $Cfg['envMode']
    $variables = Set-ProfileVariables $Cfg $View $envd
    if (-not $View.IsDefault) {
        # Both CODEX_ELECTRON_USER_DATA_PATH and --user-data-dir are required:
        # early-bootstrap overwrites app.setPath("userData") from the env var and
        # preserves CODEX_HOME across shell-env loads only when it is set.
        $envd['CODEX_ELECTRON_USER_DATA_PATH'] = $View.UserDataDir
    }
    if ($View.CodexHomeDir) { $envd['CODEX_HOME'] = $View.CodexHomeDir }
    # Without it Electron/Owl calls AttachConsole(ATTACH_PARENT_PROCESS): started from
    # a terminal, it prints its log there and dies when that terminal closes.
    $envd['ELECTRON_NO_ATTACH_CONSOLE'] = '1'

    if (Test-UserDataDirArg $AppArgs) { throw '-AppArgs must not contain --user-data-dir (set userDataDir on the profile instead).' }
    $argv = [Collections.Generic.List[string]]::new()
    if (-not $View.IsDefault) { $argv.Add("--user-data-dir=$($View.UserDataDir)") }
    foreach ($a in @($Cfg['app']['extraArgs']) + @($View.Args) + @($AppArgs)) {
        if ($a) {
            $s = [string]$a
            if ($s.IndexOf([char]0) -ge 0) { throw 'Launch arguments must not contain NUL bytes.' }
            $argv.Add($s)
        }
    }

    # Owl's chrome_elf.dll resolves the default userData subfolder (<APPDATA>\Codex\web\<name>)
    # from resources\owl-app.ini beside argv[0], falling back to argv[0]'s stem when absent.
    # Starting default via WindowsApps\chatgpt-desktop.exe with argv[0]=chatgpt-desktop.exe
    # misses owl-app.ini and splits default into web\chatgpt-desktop (minting a duplicate Dots
    # executor UUID) instead of reusing Start Menu's web\Codex.
    $appAumid = Get-ObjectProperty $App 'Aumid'
    $appTargetExe = Get-ObjectProperty $App 'TargetExe'
    # Only experimental Desktop API routing needs a gateway-specific environment.
    $gateway = Get-ObjectProperty $View 'Gateway'
    $hasCustomEnv = ($gateway -and $gateway['usagePassthrough'] -eq $true) -or $variables.Applied.Count -gt 0 -or $variables.Scrubbed.Count -gt 0 -or $Cfg['envMode'] -eq 'inherit' -or ($AllowElevated -and (Test-IsElevated))
    $launchExe = $App.Exe
    $launchAumid = $null
    $launchArgv0 = $null
    if ($View.IsDefault -and $App.Source -ne 'override') {
        if ($appAumid -and -not $hasCustomEnv) {
            $launchAumid = $appAumid
            if ($appTargetExe) { $launchExe = $appTargetExe }
        }
        elseif ($App.Source -eq 'msix-alias' -and $appTargetExe -and -not (Test-PathEqual $appTargetExe $App.Exe)) {
            $launchArgv0 = $appTargetExe
        }
    }

    return [pscustomobject]@{
        Exe              = $launchExe
        Argv0            = $launchArgv0
        Aumid            = $launchAumid
        Args             = $argv.ToArray()
        Env              = $envd
        Scrubbed         = $variables.Scrubbed
        Applied          = $variables.Applied
        WorkingDirectory = [IO.Path]::GetFullPath($HOME)
    }
}

function Show-LaunchSpec($Spec, $View, $App, $Cfg) {
    $aumid = Get-ObjectProperty $Spec 'Aumid'
    $argv0 = Get-ObjectProperty $Spec 'Argv0'
    Write-Line "Profile               : $($View.Name)$(if ($View.Email) { " <$($View.Email)>" })"
    if ($aumid) {
        Write-Line "Activation            : MSIX AUMID $aumid  (v$($App.Version), matches Start Menu web\Codex)"
        Write-Line "Executable            : $($Spec.Exe)  (via $($App.Source))"
    }
    else {
        Write-Line "Executable            : $($Spec.Exe)  (v$($App.Version), via $($App.Source))"
        if ($argv0 -and -not (Test-PathEqual $argv0 $Spec.Exe)) {
            Write-Line "Command argv[0]       : $argv0  (preserves owl-app.ini web\Codex lookup)"
        }
    }
    Write-Line "Arguments             : $(@($Spec.Args).Count) (values hidden)"
    if ($View.UserDataDir -and $Spec.Args -ccontains "--user-data-dir=$($View.UserDataDir)") {
        Write-Line 'Isolation             : --user-data-dir matches profile'
    }
    Write-Line "CODEX_ELECTRON_USER_DATA_PATH: $(if ($Spec.Env.ContainsKey('CODEX_ELECTRON_USER_DATA_PATH')) { $Spec.Env['CODEX_ELECTRON_USER_DATA_PATH'] } else { '(unset -> app default)' })"
    Write-Line "CODEX_HOME            : $(if ($Spec.Env.ContainsKey('CODEX_HOME')) { $Spec.Env['CODEX_HOME'] } else { '(unset -> ~/.codex)' })"
    Write-Line "Working directory     : $($Spec.WorkingDirectory)"
    if ($aumid) {
        Write-Line 'Environment           : Windows AppModel activation (clean user environment; shell variables are not passed)'
        return
    }
    Write-Line "Environment           : $($Cfg['envMode']) mode, $($Spec.Env.Count) variables"
    $current = [Collections.Generic.Dictionary[string, string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($de in [Environment]::GetEnvironmentVariables().GetEnumerator()) { $current[[string]$de.Key] = [string]$de.Value }
    $added = @($Spec.Env.Keys | Where-Object { -not $current.ContainsKey($_) } | Sort-Object)
    $changed = @($Spec.Env.Keys | Where-Object { $current.ContainsKey($_) -and $current[$_] -cne $Spec.Env[$_] } | Sort-Object)
    $removed = @($current.Keys | Where-Object { -not $Spec.Env.ContainsKey($_) } | Sort-Object)
    foreach ($k in $added) { Write-Line "  + $k=$(Format-Secret $k $Spec.Env[$k])" -Color Green }
    foreach ($k in $changed) {
        $v = Format-Secret $k $Spec.Env[$k]
        if ($v.Length -gt 120) { $v = $v.Substring(0, 117) + '...' }
        Write-Line "  ~ $k=$v" -Color Yellow
    }
    foreach ($k in $removed) { Write-Line "  - $k" -Color DarkGray }
    Write-Line '(+ added, ~ changed, - not passed on; compared with this shell)' -Color DarkGray
}

#endregion
#region ---------------------------------------------------------------- process creation

# Quotes one argument so CommandLineToArgvW / the MSVC runtime read it back unchanged.
# -Always quotes even a plain one, which a line cmd.exe parses needs: unquoted, cmd
# reads & | < > ( ) ^ as its own syntax.
function Format-CommandLineArg([string]$Arg, [switch]$Always) {
    if (-not $Always -and $Arg.Length -gt 0 -and $Arg -notmatch '[\s"]') { return $Arg }
    $sb = [Text.StringBuilder]::new('"')
    $slashes = 0
    foreach ($ch in $Arg.ToCharArray()) {
        if ($ch -eq [char]'\') { $slashes++; continue }
        if ($ch -eq [char]'"') { [void]$sb.Append([char]'\', $slashes * 2 + 1).Append('"'); $slashes = 0; continue }
        if ($slashes) { [void]$sb.Append([char]'\', $slashes); $slashes = 0 }
        [void]$sb.Append($ch)
    }
    if ($slashes) { [void]$sb.Append([char]'\', $slashes * 2) }
    return $sb.Append('"').ToString()
}

# Lines rather than a here-string: Windows PowerShell 5.1 mis-parses a here-string
# whose terminator arrives with a bare LF (docs/conventions/shell.md section 5).
# The type name carries a version, because a type cannot be redefined in a session.
$script:NativeSource = @(
    'using System;'
    'using System.ComponentModel;'
    'using System.Runtime.InteropServices;'
    'using System.Text;'
    ''
    'public static class CgProfileNative1 {'
    '    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]'
    '    struct STARTUPINFO {'
    '        public int cb; public string lpReserved; public string lpDesktop; public string lpTitle;'
    '        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute, dwFlags;'
    '        public short wShowWindow, cbReserved2;'
    '        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;'
    '    }'
    '    [StructLayout(LayoutKind.Sequential)]'
    '    struct PROCESS_INFORMATION { public IntPtr hProcess, hThread; public int dwProcessId, dwThreadId; }'
    ''
    '    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]'
    '    static extern bool CreateProcessW(string app, StringBuilder cmd, IntPtr pa, IntPtr ta, bool inherit,'
    '        uint flags, IntPtr env, string cwd, ref STARTUPINFO si, out PROCESS_INFORMATION pi);'
    '    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);'
    '    [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(IntPtr h, uint ms);'
    '    [DllImport("kernel32.dll")] static extern bool GetExitCodeProcess(IntPtr h, out uint code);'
    ''
    '    const uint DETACHED_PROCESS = 0x8, CREATE_NEW_PROCESS_GROUP = 0x200, CREATE_UNICODE_ENVIRONMENT = 0x400,'
    '               CREATE_BREAKAWAY_FROM_JOB = 0x01000000, CREATE_DEFAULT_ERROR_MODE = 0x04000000,'
    '               CREATE_NO_WINDOW = 0x08000000;'
    ''
    '    // No inherited handles, its own process group, and out of the job of the caller when'
    '    // that job allows it. hiddenConsole gives a console program a console nobody sees;'
    '    // otherwise the process has none. waitMs > 0 waits that long for it to exit, and'
    '    // exited says whether it did.'
    '    public static int Start(string exe, string commandLine, string[] env, string cwd, bool hiddenConsole,'
    '                            int waitMs, out bool brokeAway, out bool exited, out int exitCode) {'
    '        if (commandLine != null && commandLine.IndexOf((char)0) >= 0) throw new ArgumentException("commandLine contains NUL");'
    '        var sb = new StringBuilder();'
    '        foreach (var e in env) {'
    '            if (e != null && e.IndexOf((char)0) >= 0) throw new ArgumentException("environment entry contains NUL");'
    '            sb.Append(e).Append((char)0);'
    '        }'
    '        sb.Append((char)0);'
    '        IntPtr block = Marshal.StringToHGlobalUni(sb.ToString());'
    '        try {'
    '            uint flags = (hiddenConsole ? CREATE_NO_WINDOW : DETACHED_PROCESS) | CREATE_NEW_PROCESS_GROUP'
    '                         | CREATE_UNICODE_ENVIRONMENT | CREATE_DEFAULT_ERROR_MODE;'
    '            var si = new STARTUPINFO(); si.cb = Marshal.SizeOf(typeof(STARTUPINFO));'
    '            PROCESS_INFORMATION pi;'
    '            brokeAway = true;'
    '            bool ok = CreateProcessW(exe, new StringBuilder(commandLine), IntPtr.Zero, IntPtr.Zero, false,'
    '                flags | CREATE_BREAKAWAY_FROM_JOB, block, cwd, ref si, out pi);'
    '            if (!ok && Marshal.GetLastWin32Error() == 5) {'
    '                brokeAway = false;'
    '                ok = CreateProcessW(exe, new StringBuilder(commandLine), IntPtr.Zero, IntPtr.Zero, false,'
    '                    flags, block, cwd, ref si, out pi);'
    '            }'
    '            if (!ok) throw new Win32Exception(Marshal.GetLastWin32Error());'
    '            exited = false; exitCode = -1;'
    '            if (waitMs > 0 && WaitForSingleObject(pi.hProcess, (uint)waitMs) == 0) {'
    '                exited = true;'
    '                uint code;'
    '                if (GetExitCodeProcess(pi.hProcess, out code)) exitCode = (int)code;'
    '            }'
    '            CloseHandle(pi.hThread); CloseHandle(pi.hProcess);'
    '            return pi.dwProcessId;'
    '        } finally { Marshal.FreeHGlobal(block); }'
    '    }'
    '}'
) -join "`n"

# One start through CreateProcessW. It is a function of its own so that a test can
# stand in for it and see every start a launch asks for, without starting anything.
function Invoke-NativeStart([string]$Exe, [string]$CommandLine, [string[]]$Environment, [string]$Directory, [bool]$HiddenConsole, [int]$WaitMs) {
    try { if (-not ('CgProfileNative1' -as [type])) { Add-Type -TypeDefinition $script:NativeSource -Language CSharp } }
    catch {
        # No fallback to Process.Start: it hands the app this terminal's console and
        # handles, which is the failure this tool exists to prevent.
        Stop-CannotRun "Cannot start ChatGPT/Codex detached here: compiling the launcher failed ($($_.Exception.Message)). Nothing was launched."
    }
    $brokeAway = $false; $exited = $false; $exitCode = -1
    try { $id = [CgProfileNative1]::Start($Exe, $CommandLine, $Environment, $Directory, $HiddenConsole, $WaitMs, [ref]$brokeAway, [ref]$exited, [ref]$exitCode) }
    catch {
        $inner = if ($_.Exception.InnerException) { $_.Exception.InnerException.Message } else { $_.Exception.Message }
        throw "Could not start ${Exe}: $inner"
    }
    return [pscustomobject]@{ Pid = $id; BrokeAway = $brokeAway; Exited = $exited; ExitCode = $exitCode }
}

# Activates an MSIX package by its AppUserModelID through Windows' out-of-process
# ApplicationActivationManager COM server, matching Start Menu activation exactly.
$script:AumidSource = @(
    'using System;'
    'using System.Runtime.InteropServices;'
    ''
    'public static class CgProfileAumid1 {'
    '    [ComImport, Guid("2e941141-7f97-4756-ba1d-9decde894a3d"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]'
    '    interface IApplicationActivationManager {'
    '        [PreserveSig]'
    '        int ActivateApplication('
    '            [MarshalAs(UnmanagedType.LPWStr)] string appUserModelId,'
    '            [MarshalAs(UnmanagedType.LPWStr)] string arguments,'
    '            uint options,'
    '            out uint processId);'
    '    }'
    '    [ComImport, Guid("45ba127d-10a8-46ea-8ab7-56ea9078943c")]'
    '    class ApplicationActivationManager {}'
    ''
    '    public static int Activate(string aumid, string arguments) {'
    '        if (string.IsNullOrEmpty(aumid) || aumid.IndexOf((char)0) >= 0) throw new ArgumentException("invalid AUMID");'
    '        if (arguments != null && arguments.IndexOf((char)0) >= 0) throw new ArgumentException("arguments contain NUL");'
    '        var mgr = (IApplicationActivationManager)new ApplicationActivationManager();'
    '        try {'
    '            uint pid;'
    '            int hr = mgr.ActivateApplication(aumid, string.IsNullOrEmpty(arguments) ? null : arguments, 0, out pid);'
    '            if (hr < 0) Marshal.ThrowExceptionForHR(hr);'
    '            return unchecked((int)pid);'
    '        } finally {'
    '            Marshal.ReleaseComObject(mgr);'
    '        }'
    '    }'
    '}'
) -join "`n"

# One activation through IApplicationActivationManager. Separate function so tests can stub it.
function Invoke-AumidStart([string]$Aumid, [string]$Arguments) {
    try { if (-not ('CgProfileAumid1' -as [type])) { Add-Type -TypeDefinition $script:AumidSource -Language CSharp } }
    catch {
        Stop-CannotRun "Cannot activate ChatGPT/Codex via MSIX AUMID here: compiling the launcher failed ($($_.Exception.Message)). Nothing was launched."
    }
    try { $id = [CgProfileAumid1]::Activate($Aumid, $Arguments) }
    catch {
        $inner = if ($_.Exception.InnerException) { $_.Exception.InnerException.Message } else { $_.Exception.Message }
        throw "Could not activate ${Aumid}: $inner"
    }
    return [pscustomobject]@{ Pid = $(if ($id -gt 0) { $id } else { $null }) }
}

# Starts the app so nothing the launching terminal does can end it.
#
# NO CONSOLE. ELECTRON_NO_ATTACH_CONSOLE, which New-LaunchSpec sets on every launch,
# stops the app attaching to its parent's console, and the process is created
# without one. So the app prints nothing into the terminal, and closing the terminal
# sends it nothing. Confirm-Isolation reads this back from the running app.
# NOT IN THE TREE. Through cmd's start, the app's parent is a cmd.exe that exits at
# once, so a tree kill of the terminal (taskkill /T, "End process tree") cannot reach
# it. launch.via = "direct" skips this hop, and the app is then a child of this process.
# OUT OF THE JOB. Created with breakaway, where the caller's job permits it.
#
# Through cmd every argument is quoted, which makes & | < > ( ) ^ literal. cmd still
# expands % inside quotes and cannot carry a double quote or a line break, so an
# argument holding one goes direct. /v:off keeps ! literal whatever the registry says.
function Start-DetachedProcess($Spec, [string]$Via = 'cmd') {
    $aumid = Get-ObjectProperty $Spec 'Aumid'
    if ($aumid) {
        foreach ($a in @($Spec.Args)) {
            if (([string]$a).IndexOf([char]0) -ge 0) { throw 'Launch arguments must not contain NUL bytes.' }
        }
        $argText = if (@($Spec.Args).Count) { (@($Spec.Args) | ForEach-Object { Format-CommandLineArg $_ }) -join ' ' } else { $null }
        $r = Invoke-AumidStart $aumid $argText
        return [pscustomobject]@{ Pid = $r.Pid; Via = $null; Method = "MSIX AUMID activation ($aumid)" }
    }
    $specArgv0 = Get-ObjectProperty $Spec 'Argv0'
    $hasArgv0 = [bool]($specArgv0 -and -not (Test-PathEqual $specArgv0 $Spec.Exe))
    $argv0 = if ($hasArgv0) { [string]$specArgv0 } else { [string]$Spec.Exe }
    $argv = @($argv0) + @($Spec.Args)
    if (@($argv | Where-Object { ([string]$_).IndexOf([char]0) -ge 0 }).Count) { throw 'Launch arguments must not contain NUL bytes.' }
    $direct = ($argv | ForEach-Object { Format-CommandLineArg $_ }) -join ' '
    $quoted = ($argv | ForEach-Object { Format-CommandLineArg $_ -Always }) -join ' '
    $envList = [string[]]@($Spec.Env.Keys | Sort-Object { $_.ToUpperInvariant() } | ForEach-Object {
            $val = [string]$Spec.Env[$_]
            if ($val.IndexOf([char]0) -ge 0) { throw "Environment variable '$_' contains a NUL byte." }
            "$_=$val"
        })
    $viaCmd = $Via -eq 'cmd' -and -not @($argv | Where-Object { $_ -match '[%"\r\n]' }).Count -and -not $hasArgv0
    if ($viaCmd) {
        $cmdExe = [IO.Path]::Combine([Environment]::SystemDirectory, 'cmd.exe')
        $cmdLine = "`"$cmdExe`" /d /v:off /s /c `"start `"`" $quoted`""
        $r = Invoke-NativeStart $cmdExe $cmdLine $envList $Spec.WorkingDirectory $true 15000
        $jobNote = if ($r.BrokeAway) { '' } else { '; job breakaway not allowed' }
        if (-not $r.Exited) {
            # Still running, so start may be waiting on a prompt and may yet start the
            # app. A direct start now could start it twice.
            Write-Warn "cmd start (pid $($r.Pid)) had not finished after 15 s; not starting the app a second time."
            return [pscustomobject]@{ Pid = $null; Via = $r.Pid; Method = "cmd start, unfinished after 15 s$jobNote" }
        }
        if ($r.ExitCode -eq 0) { return [pscustomobject]@{ Pid = $null; Via = $r.Pid; Method = "cmd start, orphaned and detached$jobNote" } }
        Write-Warn "cmd start answered exit code $($r.ExitCode); launching directly instead."
    }
    $r = Invoke-NativeStart $Spec.Exe $direct $envList $Spec.WorkingDirectory $false 0
    $jobNote = if ($r.BrokeAway) { '' } else { '; job breakaway not allowed' }
    return [pscustomobject]@{ Pid = $r.Pid; Via = $null; Method = "CreateProcess, detached, a child of this process$jobNote" }
}

#endregion
#region ---------------------------------------------------------------- consoles

$script:ConsoleProbeSource = @(
    'using System;'
    'using System.Runtime.InteropServices;'
    'public static class CgProfileConsoleProbe1 {'
    '    [DllImport("kernel32.dll", SetLastError = true)] static extern bool FreeConsole();'
    '    [DllImport("kernel32.dll", SetLastError = true)] static extern bool AttachConsole(uint pid);'
    '    [DllImport("kernel32.dll", SetLastError = true)] static extern uint GetConsoleProcessList(uint[] list, uint count);'
    '    // "attached|PID,PID" lists the other processes on that console; "none|" means the'
    '    // process has no console (ERROR_INVALID_HANDLE); "unknown|CODE" is anything else.'
    '    public static string Probe(uint pid) {'
    '        FreeConsole();'
    '        if (!AttachConsole(pid)) {'
    '            int e = Marshal.GetLastWin32Error();'
    '            return e == 6 ? "none|" : "unknown|" + e;'
    '        }'
    '        try {'
    '            uint[] buf = new uint[1024];'
    '            uint n = GetConsoleProcessList(buf, (uint)buf.Length);'
    '            uint self = (uint)System.Diagnostics.Process.GetCurrentProcess().Id;'
    '            var sb = new System.Text.StringBuilder();'
    '            for (uint i = 0; i < n && i < buf.Length; i++) {'
    '                if (buf[i] == self) continue;'
    '                if (sb.Length > 0) sb.Append(",");'
    '                sb.Append(buf[i]);'
    '            }'
    '            return "attached|" + sb.ToString();'
    '        } finally { FreeConsole(); }'
    '    }'
    '}'
) -join "`n"

$script:ConsoleProbeScript = @(
    'Add-Type -TypeDefinition $env:CG_PROFILE_PROBE_SOURCE'
    'foreach ($t in $env:CG_PROFILE_PROBE_PIDS.Split('','')) {'
    '    [Console]::Out.WriteLine(''PROBE|'' + $t + ''|'' + [CgProfileConsoleProbe1]::Probe([uint32]$t))'
    '}'
) -join "`n"

# Whether each process is attached to a console, and which processes share it.
#
# Electron/Owl attaches to its parent's console unless told not to. Attached, the app
# prints its log into that terminal, and closing the terminal sends CTRL_CLOSE_EVENT to
# every process on the console, which ends the app.
#
# Asked from a CHILD process, because the only way to ask is to attach: FreeConsole
# in this process would cut the caller's own shell off its terminal. Read-only: the
# child writes nothing to the console it visits.
function Get-ConsoleAttachment([int[]]$Ids) {
    $result = @{}
    $wanted = @($Ids | Where-Object { $_ -gt 0 } | Select-Object -Unique)
    if (-not $wanted.Count) { return $result }
    $psi = [Diagnostics.ProcessStartInfo]::new((Get-Process -Id $PID).Path)
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($script:ConsoleProbeScript))
    foreach ($a in '-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', $encoded) { $psi.ArgumentList.Add($a) }
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.Environment['CG_PROFILE_PROBE_SOURCE'] = $script:ConsoleProbeSource
    $psi.Environment['CG_PROFILE_PROBE_PIDS'] = $wanted -join ','
    $p = [Diagnostics.Process]::Start($psi)
    $outTask = $p.StandardOutput.ReadToEndAsync()
    $errTask = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit(30000)) {
        # The console probe runs in-process. Use its original handle.
        $p.Kill()
        Write-Trace 'The console probe did not answer within 30s.'
        return $result
    }
    foreach ($line in ($outTask.Result -split '\r?\n')) {
        if ($line -match '^PROBE\|(\d+)\|(attached|none|unknown)\|(.*)$') {
            $sharing = @(if ($Matches[2] -eq 'attached') { $Matches[3].Split(',', [StringSplitOptions]::RemoveEmptyEntries) | ForEach-Object { [int]$_ } })
            $detail = if ($Matches[2] -eq 'unknown') { "error $($Matches[3])" } else { '' }
            $result[[int]$Matches[1]] = [pscustomobject]@{ State = $Matches[2]; Sharing = $sharing; Detail = $detail }
        }
    }
    if ($errTask.Result) { Write-Trace "Console probe stderr: $($errTask.Result.Trim())" }
    return $result
}

function Format-ProcessList([int[]]$Ids, [int]$Exclude) {
    $names = @(foreach ($id in @($Ids | Where-Object { $_ -ne $Exclude })) {
            $p = Get-Process -Id $id -ErrorAction SilentlyContinue
            if ($p) { "$($p.ProcessName) $id" } else { "$id" }
        })
    if (-not $names.Count) { return 'no other process' }
    if ($names.Count -gt 4) { return (($names | Select-Object -First 4) -join ', ') + ", and $($names.Count - 4) more" }
    return $names -join ', '
}

# Names each instance that is attached to a console, and each whose console could
# not be read. An attached instance was started outside this tool, or by a version
# that did not set ELECTRON_NO_ATTACH_CONSOLE. An unread one is not reported as fine:
# that is the claim this tool cannot make without reading it.
# Returns how many it named. $Probe is a probe result already taken, if any.
function Write-AttachedInstances($View, [object[]]$Instances, [switch]$AsFailure, [hashtable]$Probe) {
    $states = if ($null -ne $Probe) { $Probe } else { Get-ConsoleAttachment @($Instances | ForEach-Object { $_.Pid }) }
    $fix = "Quit it and run '$($script:ToolName) $($View.Name)' again, or restart it now with '$($script:ToolName) $($View.Name) -Restart -Force'."
    $found = 0
    foreach ($i in $Instances) {
        $a = $states[$i.Pid]
        if ($a -and $a.State -eq 'none') { continue }
        $found++
        if ($a -and $a.State -eq 'attached') {
            $msg = "pid $($i.Pid) of '$($View.Name)' is attached to a terminal (shared with $(Format-ProcessList $a.Sharing $i.Pid)). " +
            "It prints its log there, and closing that terminal ends it. $fix"
        }
        else {
            $why = if ($a) { $a.Detail } else { 'no answer from the probe' }
            $msg = "Could not read whether pid $($i.Pid) of '$($View.Name)' is attached to a terminal ($why). " +
            "If it was started from one, closing that terminal ends it. $fix"
        }
        if ($AsFailure) { Write-Bad $msg } else { Write-Warn $msg }
    }
    return $found
}

#endregion
#region ---------------------------------------------------------------- launch

function Test-IsElevated {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    try { return ([Security.Principal.WindowsPrincipal]::new($id)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) }
    finally { $id.Dispose() }
}

# An error blocks a profile when it names that profile, or names none. So a mistake
# in one profile does not stop the others, and a mistake in the shared settings
# stops them all. Test-Config says which profiles each error concerns.
function Assert-ConfigUsable($Cfg, [string]$Name) {
    # Validation enumerates properties with ForEach-Object, which inherits the caller's -WhatIf.
    $WhatIfPreference = $false
    $t = Test-Config $Cfg
    if (-not $t.Errors.Count) { return }
    $mine = @($t.Issues | Where-Object { $_.Level -eq 'error' -and (-not $_.Profiles.Count -or $_.Profiles -contains $Name) } | ForEach-Object { $_.Message })
    if ($mine.Count) { throw ("The config has problems that affect '$Name' (fix with 'edit' or 'restore'):`n  - " + ($mine -join "`n  - ")) }
    Write-Warn "The config has problems in other profiles; run 'validate'."
}

function Get-DotBridgeLauncher {
    if ($script:BridgeCommand) {
        if (-not [IO.Path]::IsPathFullyQualified($script:BridgeCommand) -or -not [IO.File]::Exists($script:BridgeCommand)) {
            throw 'The installed dot_bridge command is missing. Reinstall the uv tool.'
        }
        return $script:BridgeCommand
    }
    # A developer copy in ~/bin has a forwarding shim. A checkout has a sibling project.
    $launcher = Join-Path $PSScriptRoot 'dot_bridge.ps1'
    if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) { $launcher = Join-Path $PSScriptRoot '../dot_bridge/dot_bridge.ps1' }
    if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) { throw 'Install dot_bridge beside cg_profile.' }
    return $launcher
}

function Invoke-DotBridge([string[]]$Arguments) {
    $launcher = Get-DotBridgeLauncher
    $result = & $launcher @Arguments
    return [pscustomobject]@{ Code = $LASTEXITCODE; Text = (@($result) -join "`n").Trim() }
}

# Runs dot_bridge with --json arguments and returns its parsed answer. A refusal throws
# "$What failed." with dot_bridge's own words and $Advice.
function Invoke-DotBridgeJson([string[]]$Arguments, [string]$What, [string]$Advice) {
    $answer = Invoke-DotBridge $Arguments
    $text = $answer.Text
    if ($answer.Code -ne 0) {
        # dot_bridge --json answers a refusal with {"error", "code"}; pass its words on.
        $why = try { $text | ConvertFrom-Json -ErrorAction Stop } catch { $null }
        $detail = if ($why -and (Get-ObjectProperty $why 'error')) { " $($why.error) ($($why.code))" } else { '' }
        throw "$What failed.$detail $Advice"
    }
    return ($text | ConvertFrom-Json)
}

function Invoke-ProfileGateway($View, [string]$Action, [string]$ExpectedOwner) {
    if (-not $View.Gateway) { return }
    if (-not $View.IsDefault -and $View.SharesCodexHome) { throw 'Cannot manage a shared gateway.' }
    $arguments = @(Get-GatewayArgument $View $Action)
    if ($ExpectedOwner) { $arguments += @('--expected-owner', $ExpectedOwner) }
    return Invoke-DotBridgeJson $arguments "Profile gateway $Action" 'Check dot_bridge gateway status and install-provider.'
}

# The words for a backend: dots (Dot credits, through the gateway) or codex (Codex credits).
function Format-Backend([string]$Backend) {
    switch ($Backend) {
        'dots' { return 'dots (Dot credits)' }
        'codex' { return 'codex (Codex credits)' }
        { -not $_ } { return 'unknown' }
        default { return "$Backend (another provider)" }
    }
}

# One line for status and doctor: the default turn route, its fallback turn route, the port and its health.
function Format-GatewayHealth($Health) {
    if (-not $Health) { return '' }
    $fallback = if (Get-ObjectProperty $Health 'fallback') { $Health.fallback } else { 'none' }
    $state = if ($Health.healthy) { 'healthy' } elseif ($Health.running) { 'UNHEALTHY' } else { 'stopped' }
    $line = "$($Health.mode) (fallback $fallback) port $($Health.port) $state"
    if (Get-ObjectProperty $Health 'usage_passthrough') {
        $line += if (Get-ObjectProperty $Health 'passthrough_healthy') { ', usagePassthrough active' } else { ', usagePassthrough unavailable' }
    }
    $settings = Get-ObjectProperty $Health 'settings'
    if ($settings -and (Get-ObjectProperty $settings 'allow_codex_credits') -eq $true) { $line += ', Codex credits enabled' }
    if ((Get-ObjectProperty $Health 'settings_match') -eq $false) { $line += ', settings changed: restart to apply' }
    return $line
}

# The managed gateway's bearer token, or a refusal that says what to do. A gateway that
# reported healthy wrote it, so a missing or malformed file means something removed it.
function Read-GatewayToken($View) {
    $tokenFile = Join-Path $View.EffectiveCodexDir '.dot_bridge/managed-token.txt'
    $token = $null
    try { $token = [IO.File]::ReadAllText($tokenFile).Trim() }
    catch [IO.IOException], [UnauthorizedAccessException] { $token = $null }
    if (-not $token -or $token -notmatch '\A[0-9a-f]{64}\z') {
        throw "The gateway of '$($View.Name)' is healthy but its token file is missing or unreadable ($tokenFile). Stop and start the gateway ('dot_bridge gateway stop', then launch again)."
    }
    return $token
}

# Starts the profile's gateway before its app. A gateway still running with older
# settings is restarted when no instance of the app uses it, and refused otherwise.
function Start-ProfileGateway($View, [object[]]$Running, [switch]$SetupFailed) {
    $status = Invoke-ProfileGateway $View 'status'
    # 'cg_profile backend PROFILE codex' made the built-in provider the default: Codex credits, no gateway.
    if ((Get-ObjectProperty $status 'backend') -ceq 'codex') {
        if ((Get-ObjectProperty $status 'explicit_openai') -ne $true) {
            throw "Gateway profile '$($View.Name)' has no explicit provider. Run setup or select a backend."
        }
        Write-Note "'$($View.Name)' uses the codex backend (Codex credits), so its gateway is not started. 'backend $($View.Name) dots' switches back."
        return $null
    }
    if ($SetupFailed) { throw 'Setup failed. Resolve the profile issue before starting the gateway.' }
    if ($status.running -and (Get-ObjectProperty $status 'settings_match') -eq $false) {
        if (@($Running).Count) { throw "The gateway of '$($View.Name)' runs older settings. Restart the profile with -Restart to apply them." }
        Write-Note "Restarting the gateway of '$($View.Name)' with its new settings."
        if ($status.port -ne $View.Gateway['port']) {
            $owner = Get-ObjectProperty $status 'owner_revision'
            if (-not $owner) { throw 'Missing gateway owner revision. Check gateway status before moving ports.' }
            [void](Invoke-ProfileGateway $View 'configure' $owner)
        }
        else { [void](Invoke-ProfileGateway $View 'stop') }
    }
    $health = Invoke-ProfileGateway $View 'start'
    $mode = if ($View.Gateway.Contains('mode')) { $View.Gateway['mode'] } else { $script:GatewayDefaultMode }
    if ($mode -ceq 'dots-only') { $mode = 'room' }
    if (-not $health.healthy -or -not $health.wired -or $health.backend -cne 'dots' -or
        $health.settings_match -ne $true -or $health.port -ne $View.Gateway['port'] -or $health.mode -cne $mode) {
        throw 'Gateway is not ready with the requested profile and billing settings.'
    }
    return $health
}

function Set-DesktopApiEnvironment($View, $Health, $Environment) {
    [void]$Environment.Remove('CODEX_API_BASE_URL')
    if ((Get-ObjectProperty $Health 'backend') -cne 'dots' -or (Get-ObjectProperty $Health 'auth_mode') -cne 'signed_in') { return }
    if ($View.Gateway['usagePassthrough'] -ne $true -or $View.Gateway['mode'] -ceq 'subagent') { return }
    $port = $View.Gateway['port']
    if ($Health.healthy -and $Health.wired -and $Health.port -eq $port -and
        (Get-ObjectProperty $Health 'settings_match') -ne $false -and
        (Get-ObjectProperty $Health 'usage_passthrough') -and (Get-ObjectProperty $Health 'passthrough_healthy')) {
        $Environment['CODEX_API_BASE_URL'] = "http://127.0.0.1:$port/backend-api"
    }
    else { Write-Warn 'ChatGPT Desktop usage passthrough is unavailable. Send follows Codex usage.' }
}

# A managed child can outlive its registry entry. A leftover file alone is
# insufficient: ask the bridge for the lease, independent of port and health.
function Test-UnconfiguredGatewayRecord($View) {
    if ($View.Gateway -or (Get-ObjectProperty $View 'UnmanagedDefault') -or (-not $View.IsDefault -and $View.SharesCodexHome)) { return $false }
    return [IO.File]::Exists((Join-Path $View.EffectiveCodexDir '.dot_bridge/managed.json'))
}

function Get-UnconfiguredGateway($View) {
    if (-not (Test-UnconfiguredGatewayRecord $View)) { return }
    $prefix = @('--codex-home', $View.EffectiveCodexDir, 'gateway')
    $owner = Invoke-DotBridgeJson ($prefix + @('status', '--owner-only', '--json')) 'Gateway check' 'Check the managed gateway record.'
    if ($owner.running) {
        $quoted = $View.EffectiveCodexDir.Replace("'", "''")
        $message = "Managed gateway on port $($owner.port) has no gateway entry."
        if (Get-ObjectProperty $owner 'in_use') { $message += ' The active provider uses this gateway.' }
        return "$message Run dot_bridge --codex-home '$quoted' gateway stop --if-unused"
    }
}

function Invoke-ProfileSetup {
    [CmdletBinding(SupportsShouldProcess)]
    param($View, [switch]$Automatic, [object[]]$Running = @())
    if (Get-ObjectProperty $View 'UnmanagedDefault') {
        if ($Automatic) { return }
        throw 'The other profiles file must include the default profile to manage the default profile home.'
    }
    if (-not ($Automatic -or $DryRun -or $WhatIfPreference -or $PSCmdlet.ShouldProcess($View.Name, 'Set up dot_bridge'))) { return }
    if (-not $View.IsDefault -and $View.SharesCodexHome) {
        if ($Automatic) { Write-Note 'Shared Codex home uses setup from the default profile.'; return }
        throw 'This profile shares the default Codex home. Use setup default.'
    }
    if ($script:DelegateEfforts -cnotcontains $View.DelegateEffort) {
        throw "This delegateEffort value is refused for Dot workers. Choose one of $($script:DelegateEfforts -join ', ') before setup."
    }
    $setupArgs = @('--codex-home', $View.EffectiveCodexDir, 'setup-profile', '--default-effort', $View.DelegateEffort)
    $configured = $null
    if ($View.Gateway) {
        $setupArgs += @('--port', [string]$View.Gateway['port'])
        if ($View.Gateway['exposeMaxModels'] -eq $false) { $setupArgs += '--no-max-models' }
        if (-not ($DryRun -or $WhatIfPreference)) {
            [void](Invoke-DotBridgeJson ($setupArgs + @('--dry-run', '--json')) 'Profile preview' 'Review profile ownership.')
            $owner = $null
            if ($Automatic) {
                $current = Invoke-ProfileGateway $View 'status'
                if ($current.running -and $current.backend -ceq 'dots' -and $current.port -ne $View.Gateway['port']) {
                    if ($Running.Count) { throw 'Restart the profile with -Restart to change gateway ports.' }
                    $owner = Get-ObjectProperty $current 'owner_revision'
                    if (-not $owner) { throw 'Missing gateway owner revision. Check gateway status before moving ports.' }
                }
            }
            $configured = Invoke-ProfileGateway $View 'configure' $owner
        }
    }
    if ($DryRun -or $WhatIfPreference) { $setupArgs += '--dry-run' }
    $result = Invoke-DotBridgeJson ($setupArgs + '--json') 'Profile setup' 'Check dot_bridge and the profile configuration.'
    $gatewayWarning = $null
    if (Test-UnconfiguredGatewayRecord $View) {
        $prefix = @('--codex-home', $View.EffectiveCodexDir, 'gateway')
        if ($DryRun -or $WhatIfPreference -or $result.backend -eq 'dots') {
            $owner = Invoke-DotBridgeJson ($prefix + @('status', '--owner-only', '--json')) 'Gateway check' 'Check the managed gateway record.'
            $inUse = $result.backend -eq 'dots' -or (Get-ObjectProperty $owner 'in_use')
            if ($owner.running -and $inUse) { $gatewayWarning = 'The active provider uses this gateway. Keeping it running.' }
            $cleanup = $owner.running -and -not $inUse
        }
        else {
            # Observe and compare the owner inside one bridge call. Never send an unconditional stop.
            $stopArgs = $prefix + @('stop', '--if-unused', '--json')
            $stop = Invoke-DotBridgeJson $stopArgs 'Gateway cleanup' 'Check the managed gateway record.'
            $gatewayWarning = Get-ObjectProperty $stop 'warning'
            $cleanup = $stop.stopped
        }
        if ($gatewayWarning) { $result.notices = @($result.notices) + $gatewayWarning }
        if ($cleanup) {
            $result.changed = $true
            $result.changes = @($result.changes) + 'stale gateway'
            $verb = if ($DryRun -or $WhatIfPreference) { 'Would stop' } else { 'Stopped' }
            $result.notices = @($result.notices) + "$verb the unused profile gateway for this MCP-only profile."
        }
    }
    if ($configured -and $configured.changed) {
        $result.changed = $true
        $result.changes = @($result.changes) + 'gateway settings'
    }
    $relay = (Get-ObjectProperty $result 'signed_in') -and $View.Gateway -and
        $View.Gateway['usagePassthrough'] -eq $true -and $View.Gateway['mode'] -cne 'subagent'
    $result | Add-Member -NotePropertyName usagePassthrough -NotePropertyValue $relay
    if ($Json -and -not $Automatic) { $result | ConvertTo-Json -Depth 6; return }
    $action = if (-not $result.changed) { 'no change' } elseif ($result.dry_run) { 'would update' } else { 'updated' }
    $mode = if ($View.Gateway) { $result.backend } else { "MCP entry only, model provider selection unchanged ($($result.backend))" }
    $summary = "Setup '$($View.Name)' ($mode) $action"
    if ($result.changed) { $summary += " $($result.changes -join ', ')" }
    if (-not $Automatic -and $View.Gateway -and $result.backend -eq 'dots') {
        $summary += ". Configured usagePassthrough $relay, exposeMaxModels $(Get-ObjectProperty $result 'exposeMaxModels')."
    }
    Write-Ok $summary
    foreach ($notice in $result.notices) {
        if ($notice -eq $gatewayWarning) { Write-Warn $notice } else { Write-Note $notice }
    }
}

function Invoke-Launch {
    [CmdletBinding(SupportsShouldProcess)]
    param($Cfg, [string]$Name)
    $view = Get-ProfileView $Cfg $Name
    $app = Find-ChatGptApp $Cfg
    $spec = New-LaunchSpec $Cfg $view $app
    $running = @(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $view })

    if ($DryRun) {
        Show-LaunchSpec $spec $view $app $Cfg
        if ($running.Count) { Write-Note "Running now: pid $(@($running | ForEach-Object { $_.Pid }) -join ', ')" }
        return
    }
    # A switch of its own: -Force answers "end the running instance", and advice that
    # says -Restart -Force must not also start ChatGPT/Codex as administrator.
    if ((Test-IsElevated) -and -not $AllowElevated) {
        throw 'This shell is elevated, so ChatGPT/Codex would run as administrator. Launch from a normal shell, or add -AllowElevated.'
    }
    if (-not $view.IsDefault) {
        foreach ($d in @($view.UserDataDir, $view.CodexHomeDir)) {
            if ($d -and -not [IO.Directory]::Exists($d) -and $PSCmdlet.ShouldProcess($d, 'Create directory')) {
                [void][IO.Directory]::CreateDirectory($d)
            }
        }
    }
    if ($running.Count) {
        if ($Restart) {
            if (Stop-ProfileInstances $view $running) { $running = @() }
        }
        else {
            Write-Note "'$($view.Name)' is already running (pid $(@($running | ForEach-Object { $_.Pid }) -join ', ')); bringing it to the front."
            Write-Note 'Environment and argument changes only apply after a restart (-Restart).'
            # Focusing is not "ok" when the instance is tied to a terminal.
            [void](Write-AttachedInstances $view $running)
        }
    }
    elseif ($Restart) { Write-Note "'$($view.Name)' was not running." }

    if (-not $PSCmdlet.ShouldProcess("ChatGPT/Codex profile '$($view.Name)'", 'Launch')) { return }
    $setupFailed = $false
    if (-not $NoSetup -and $view.PSObject.Properties['Setup']?.Value -ne 'off') {
        try { Invoke-ProfileSetup $view -Automatic -Running $running }
        catch { $setupFailed = $true; Write-Warn "Bridge setup incomplete. $($_.Exception.Message)" }
    }
    $t0 = [DateTime]::UtcNow
    $health = $null
    if ($view.Gateway) {
        $health = Start-ProfileGateway $view $running -SetupFailed:$setupFailed
        Set-DesktopApiEnvironment $view $health $spec.Env
    }
    if ($health) {
        Write-Trace "Gateway: $(Format-GatewayHealth $health)"
    }
    $started = Start-DetachedProcess $spec $Cfg['launch']['via']
    Write-Trace "Started: $($started.Method) (pid $($started.Pid), through pid $($started.Via))"
    Write-LaunchLog "launch profile=$($view.Name) app=$($app.Version) via=$($app.Source) method=$($started.Method) exe=$($spec.Exe)"
    Update-ProfileState $view.Name @{ lastLaunched = [DateTime]::Now.ToString('o', [Globalization.CultureInfo]::InvariantCulture); lastAppVersion = $app.Version; lastExe = $app.Exe }
    $verb = if ($running.Count) { 'Focused' } else { 'Launched' }
    Write-Ok "$verb '$($view.Name)'$(if ($view.Email) { " <$($view.Email)>" }) with ChatGPT/Codex $($app.Version)."
    if (-not $running.Count -and -not $NoVerify) { Confirm-Isolation $Cfg $view $t0 }
}

# Reads back what the launch claims, from the running app and its folders: a main
# process for the profile appears, it writes into its own UserDataDir and CodexHomeDir
# (the default profile has none to check), and it has no console. Catches a future
# app release that ignores --user-data-dir, CODEX_ELECTRON_USER_DATA_PATH or CODEX_HOME.
function Confirm-Isolation($Cfg, $View, [datetime]$StartUtc) {
    $seconds = [int]$Cfg['launch']['verifySeconds']
    if ($seconds -le 0) { return }
    $deadline = $StartUtc.AddSeconds($seconds)
    $instance = $null
    $uddActive = $View.IsDefault
    $codexActive = $View.IsDefault -or $View.SharesCodexHome

    do {
        Start-Sleep -Milliseconds 500
        $instNow = @(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $View }) | Select-Object -First 1
        if ($instNow) { $instance = $instNow }
        if (-not $uddActive) { $uddActive = (Get-DirActivityUtc $View.UserDataDir $View.CodexHomeDir) -ge $StartUtc.AddSeconds(-2) }
        if (-not $codexActive) { $codexActive = (Get-CodexActivityUtc $View.CodexHomeDir) -ge $StartUtc.AddSeconds(-2) }
    } while (-not ($instance -and $uddActive -and $codexActive) -and [DateTime]::UtcNow -lt $deadline)

    if (-not $instance -or -not $uddActive) {
        $msg = if (-not $instance) {
            if ($View.IsDefault) { "No default instance appeared within ${seconds}s. If no window opened, run 'doctor'." }
            else { "No instance carrying this profile's --user-data-dir appeared within ${seconds}s. If no window opened, run 'doctor'." }
        }
        else { "The app started but wrote nothing to $(Compress-UserPath $View.UserDataDir) within ${seconds}s. A newer app version may be ignoring --user-data-dir or CODEX_ELECTRON_USER_DATA_PATH; run 'doctor' before signing in." }
        Write-Warn $msg
        Write-LaunchLog "verify-warning profile=$($View.Name): $msg"
        return
    }
    if ($View.IsDefault) { Write-Ok "Verified: pid $($instance.Pid) is running." }
    else { Write-Ok "Verified: pid $($instance.Pid) is running with its data in $(Compress-UserPath $View.UserDataDir)." }

    if (-not $View.IsDefault -and -not $View.SharesCodexHome) {
        if ($codexActive) { Write-Ok "Codex home isolated: $(Compress-UserPath $View.CodexHomeDir)." }
        else {
            $msg = "Nothing was written to $(Compress-UserPath $View.CodexHomeDir) within ${seconds}s. A newer app version may be ignoring CODEX_HOME; run 'doctor' before signing in."
            Write-Warn $msg
            Write-LaunchLog "verify-warning profile=$($View.Name): $msg"
        }
    }

    # Both facts are read from the running app, not assumed from how it was started.
    $console = (Get-ConsoleAttachment @($instance.Pid))[$instance.Pid]
    $parentAlive = [bool](Get-Process -Id $instance.ParentPid -ErrorAction SilentlyContinue)
    if ($console -and $console.State -eq 'none' -and -not $parentAlive) {
        Write-Ok 'Detached: it has no console and its parent has exited, so closing or killing this terminal does not end it. Quitting the app does.'
        return
    }
    if ($console -and $console.State -eq 'none') {
        Write-Ok 'Detached from the console: closing this terminal does not end it. It is a child of a running process, so a tree kill of that process would.'
        return
    }
    $msg = if ($console -and $console.State -eq 'attached') {
        "It is attached to a console (shared with $(Format-ProcessList $console.Sharing $instance.Pid)), so closing that terminal ends it. This app version may ignore ELECTRON_NO_ATTACH_CONSOLE; run 'doctor'."
    }
    else { "Whether it is attached to a console could not be read ($(if ($console) { $console.Detail } else { 'no answer from the probe' })); run 'doctor'." }
    Write-Warn $msg
    Write-LaunchLog "verify-warning profile=$($View.Name): $msg"
}

#endregion

#region ---------------------------------------------------------------- commands: profiles

function Assert-NoExtraArgs {
    if ($script:RestArgs.Count) { throw "Unexpected argument(s): $($script:RestArgs -join ' '). Run 'help' for usage." }
}

function Find-ProfileKey($Cfg, [string]$Name) {
    foreach ($k in @($Cfg['profiles'].Keys)) { if ($k -ieq $Name) { return $k } }
    return $null
}

# Invariant culture throughout: a custom format's ':' is the culture's time separator,
# so under fi-FI "HH:mm" printed "12.34", and -Json output changed with the locale.
function Format-When($Value) {
    if (-not $Value) { return '' }
    $inv = [Globalization.CultureInfo]::InvariantCulture
    try { return ([datetime]::Parse([string]$Value, $inv)).ToString('yyyy-MM-dd HH:mm', $inv) } catch { return [string]$Value }
}

function Invoke-List($Cfg, $ReadResult) {
    Assert-NoExtraArgs
    $state = Read-State
    $instances = @(Get-ChatGptInstances)
    $views = @(Get-AllProfileViews $Cfg)
    $rows = foreach ($v in $views) {
        $pids = @($instances | Where-Object { Test-InstanceMatch $_ $v } | ForEach-Object { $_.Pid })
        $st = $state['profiles'][$v.Name]
        [pscustomobject]@{
            Name       = $v.Name
            Email      = $v.Email
            Aliases    = $v.Aliases -join ', '
            Running    = if ($pids.Count) { "pid $($pids -join ',')" } else { '' }
            CodexHome  = if ($v.IsDefault) { '~/.codex' } elseif ($v.SharesCodexHome) { '~/.codex (shared!)' } else { Compress-UserPath $v.CodexHomeDir }
            AppData    = if ($v.IsDefault) { '(app default)' } else { Compress-UserPath $v.UserDataDir }
            LastLaunch = if ($st -is [Collections.IDictionary]) { Format-When $st['lastLaunched'] } else { '' }
        }
    }
    if ($Json) { ConvertTo-Json -InputObject @($rows) -Depth 4; return }
    Write-Display ($rows | Format-Table -AutoSize | Out-String -Width 4096).TrimEnd()
    foreach ($i in $instances) {
        if (-not @($views | Where-Object { Test-InstanceMatch $i $_ }).Count) {
            Write-Warn "pid $($i.Pid) runs with an unregistered folder: $($i.UserDataDir)  (see 'discover')"
        }
    }
    if (-not $ReadResult.Exists) { Write-Note "No config yet; 'add NAME -Email EMAIL' creates $($script:ConfigFile)." }
}

function Invoke-Show($Cfg) {
    Assert-NoExtraArgs
    $name = Resolve-ProfileName $Cfg $script:Tgt
    $v = Get-ProfileView $Cfg $name
    $st = (Read-State)['profiles'][$v.Name]
    $matched = @(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $v })
    $pids = @($matched | ForEach-Object { $_.Pid })
    $codexPids = @($matched | ForEach-Object { @($_.CodexPids) } | Where-Object { $_ } | Select-Object -Unique)
    $acc = Get-DetectedAccount $v
    $envShown = [ordered]@{}
    foreach ($k in @($v.Env.Keys | Sort-Object)) { $envShown[$k] = if ($null -eq $v.Env[$k]) { '(removed)' } else { Format-Secret $k $v.Env[$k] } }
    $info = [ordered]@{
        name              = $v.Name
        email             = $v.Email
        aliases           = @($v.Aliases)
        signedInAs        = if ($acc) { $acc.Email } else { $null }
        plan              = if ($acc) { $acc.Plan } else { $null }
        plan_active_until = if ($acc) { $acc.PlanActiveUntil } else { $null }
        userDataDir       = if ($v.IsDefault) { '(app default)' } else { $v.UserDataDir }
        codexHomeDir      = $v.EffectiveCodexDir
        sharesCodexHome   = $v.SharesCodexHome
        env               = $envShown
        argumentCount     = @($v.Args).Count
        notes             = $v.Notes
        running           = @($pids)
        codexServerPids   = @($codexPids)
        lastLaunched      = if ($st -is [Collections.IDictionary]) { Format-When $st['lastLaunched'] } else { '' }
        lastAppVersion    = if ($st -is [Collections.IDictionary]) { $st['lastAppVersion'] } else { $null }
    }
    if ($Json) { $info | ConvertTo-Json -Depth 5; return }
    foreach ($k in $info.Keys) {
        $val = $info[$k]
        $text = if ($val -is [Collections.IDictionary]) { (@($val.Keys | ForEach-Object { "$_=$($val[$_])" }) -join '; ') }
        elseif ($val -is [array]) { $val -join ', ' } else { [string]$val }
        Write-Line ('{0,-17}: {1}' -f $k, $text)
    }
    if ($v.Email -and $info.signedInAs -and $v.Email -ine $info.signedInAs) {
        Write-Warn "Configured for $($v.Email), but Codex in this profile is signed in as $($info.signedInAs)."
    }
    if ($acc -and $acc.PlanActiveUntil) {
        $expWarn = Get-PlanExpiryWarning $acc.PlanActiveUntil
        if ($expWarn) { Write-Warn "Codex $expWarn." }
    }
}

function Invoke-Add {
    Assert-NoExtraArgs
    $name = $script:Tgt
    # A name is made from an address only once the address is known to be one.
    if ($Email -and $Email -notmatch $script:EmailRx) { throw "'$Email' is not a valid email address." }
    if (-not $name) {
        if (-not $Email) { throw 'Usage: add NAME [-Email EMAIL] [-Alias a,b] [-UserDataDir DIR] [-CodexHomeDir DIR | -ShareCodexHome] [-SetEnv NAME=VALUE] [-SeedFrom default]' }
        $name = ConvertTo-ProfileName $Email (Read-Config).Config
    }
    if ($name -ieq 'default') { throw "'default' is built in. Use: set default -Email EMAIL -Alias main" }
    # Before a folder path is built from it. The save applies the same rule again.
    $problem = Get-NameProblem $name
    if ($problem) { throw "Cannot add that profile: $problem." }
    if ($ShareCodexHome -and $CodexHomeDir) { throw 'Use either -ShareCodexHome or -CodexHomeDir, not both.' }

    $res = Update-Config "add profile '$name'" {
        param($cfg)
        $root = Get-FullPath $cfg['root'] 'root'
        $udd = if ($UserDataDir) { Get-FullPath $UserDataDir '-UserDataDir' } else { [IO.Path]::Combine($root, $name) }
        $chd = if ($ShareCodexHome) { $null } elseif ($CodexHomeDir) { Get-FullPath $CodexHomeDir '-CodexHomeDir' } else { [IO.Path]::Combine($udd, '.codex') }
        $existing = Find-ProfileKey $cfg $name
        if ($existing) {
            $v = Get-ProfileView $cfg $existing
            $diff = [Collections.Generic.List[string]]::new()
            if ($Email -and $v.Email -ine $Email) { $diff.Add("email is '$($v.Email)'") }
            if ($script:Bound.ContainsKey('UserDataDir') -and -not (Test-PathEqual $v.UserDataDir $udd)) { $diff.Add("userDataDir is '$(Compress-UserPath $v.UserDataDir)'") }
            if ($script:Bound.ContainsKey('CodexHomeDir') -and -not (Test-PathEqual $v.CodexHomeDir $chd)) { $diff.Add("codexHomeDir is '$(Compress-UserPath $v.EffectiveCodexDir)'") }
            if ($ShareCodexHome -and -not $v.SharesCodexHome) { $diff.Add('it has its own Codex home') }
            foreach ($a in @($Alias | Where-Object { $_ })) { if (@($v.Aliases) -inotcontains $a) { $diff.Add("alias '$a' is not set") } }
            foreach ($ek in $script:EnvSettings.Keys) {
                $curVal = $null
                foreach ($vk in @($v.Env.Keys)) { if ($vk -ieq $ek) { $curVal = $v.Env[$vk]; break } }
                if ($curVal -cne $script:EnvSettings[$ek]) { $diff.Add("env '$ek' differs") }
            }
            if ($script:Bound.ContainsKey('ProfileArgs')) {
                $wantArgs = @($ProfileArgs | Where-Object { $_ })
                if (($wantArgs -join "`0") -cne ($v.Args -join "`0")) { $diff.Add('args differ') }
            }
            if ($script:Bound.ContainsKey('Notes') -and $v.Notes -cne $Notes) { $diff.Add('notes differ') }
            if ($diff.Count) { throw "Profile '$existing' already exists and differs ($($diff -join '; ')). Use 'set' to change it." }
            return 'unchanged'
        }
        if ([IO.Directory]::Exists($udd) -and -not $Force) {
            # A folder holding only the .codex dir this script creates counts as ours.
            $entries = @([IO.Directory]::EnumerateFileSystemEntries($udd) | Where-Object { [IO.Path]::GetFileName($_) -ne '.codex' } | Select-Object -First 1)
            if ($entries.Count -and -not (Test-ChatGptProfileDir $udd)) {
                throw "'$udd' exists and doesn't look like a ChatGPT/Codex profile folder. Pick another -UserDataDir, or add -Force to use it anyway."
            }
        }
        $entry = [ordered]@{}
        if ($Email) { $entry['email'] = $Email }
        $entry['aliases'] = @($Alias | Where-Object { $_ } | Select-Object -Unique)
        $entry['userDataDir'] = Compress-UserPath $udd
        if ($ShareCodexHome) { $entry['shareCodexHome'] = $true } else { $entry['codexHomeDir'] = Compress-UserPath $chd }
        $entry['env'] = [ordered]@{}
        foreach ($k in $script:EnvSettings.Keys) { $entry['env'][$k] = $script:EnvSettings[$k] }
        $entry['args'] = @($ProfileArgs | Where-Object { $_ })
        if ($Notes) { $entry['notes'] = $Notes }
        $cfg['profiles'][$name] = $entry
        return $(if ([IO.Directory]::Exists($udd)) { 'adopted' } else { 'added' })
    }

    if ($res.Result -eq 'unchanged') { Write-Ok "Profile '$name' already exists with these settings; nothing to do."; return }
    if (-not $res.Changed) { return }
    $v = Get-ProfileView $res.Config $name
    foreach ($d in @($v.UserDataDir, $v.CodexHomeDir)) { if ($d) { [void][IO.Directory]::CreateDirectory($d) } }
    if ($res.Result -eq 'adopted') { Write-Ok "Added '$name', adopting the existing data in $(Compress-UserPath $v.UserDataDir)." }
    else { Write-Ok "Added '$name'." }
    Write-Line "  app data   : $(Compress-UserPath $v.UserDataDir)"
    Write-Line "  codex home : $(Compress-UserPath $v.EffectiveCodexDir)$(if ($v.SharesCodexHome) { ' (shared with default)' })"
    if ($SeedFrom) { Invoke-Seed (Read-Config).Config $name $SeedFrom }
    if ($res.Changed) {
        $handle = if ($Alias) { @($Alias)[0] } else { $name }
        Write-Line ''
        Write-Line "Launch it   : $($script:ToolName) $handle      (desktop and start-menu icon: $($script:ToolName) shortcut $name)"
        Write-Line 'Signing in  : browser OAuth returns over http://localhost:1455/auth/callback directly to this'
        Write-Line '              profile; sign in one profile at a time so port 1455 does not collide.'
        Write-Line "Without app : $($script:ToolName) login $name, then $($script:ToolName) run $name -- COMMAND"
    }
}

function Invoke-Set {
    Assert-NoExtraArgs
    if (-not $script:Tgt) { throw 'Usage: set PROFILE [-Email ..] [-Alias ..] [-RemoveAlias ..] [-SetEnv NAME=VALUE] [-UnsetEnv ..] [-Notes ..] [-ProfileArgs ..] [-UserDataDir ..] [-CodexHomeDir .. | -ShareCodexHome | -IsolateCodexHome]' }
    $knobs = @('Email', 'Alias', 'RemoveAlias', 'SetEnv', 'UnsetEnv', 'Notes', 'ProfileArgs', 'UserDataDir', 'CodexHomeDir', 'ShareCodexHome', 'IsolateCodexHome')
    if (-not @($knobs | Where-Object { $script:Bound.ContainsKey($_) }).Count) { throw "Nothing to change. Options: -$($knobs -join ', -')" }
    if (@('CodexHomeDir', 'ShareCodexHome', 'IsolateCodexHome' | Where-Object { $script:Bound.ContainsKey($_) }).Count -gt 1) {
        throw 'Use only one of -CodexHomeDir, -ShareCodexHome, -IsolateCodexHome.'
    }
    $res = Update-Config "update profile '$($script:Tgt)'" {
        param($cfg)
        $name = Resolve-ProfileName $cfg $script:Tgt
        $key = Find-ProfileKey $cfg $name
        if (-not $key) { $key = 'default'; $cfg['profiles'][$key] = [ordered]@{} }
        $p = $cfg['profiles'][$key]
        if ($name -eq 'default') {
            foreach ($k in 'UserDataDir', 'CodexHomeDir', 'ShareCodexHome', 'IsolateCodexHome', 'ProfileArgs') {
                if ($script:Bound.ContainsKey($k)) { throw "-$k is not allowed on the built-in default profile." }
            }
        }
        if ($script:Bound.ContainsKey('Email')) {
            if ($Email) { if ($Email -notmatch $script:EmailRx) { throw "'$Email' is not a valid email address." }; $p['email'] = $Email }
            else { $p.Remove('email') }
        }
        if ($script:Bound.ContainsKey('Alias') -or $script:Bound.ContainsKey('RemoveAlias')) {
            $cur = @(if (Test-StringArray $p['aliases']) { $p['aliases'] })
            foreach ($a in @($Alias | Where-Object { $_ })) { if ($cur -inotcontains $a) { $cur += $a } }
            foreach ($a in @($RemoveAlias | Where-Object { $_ })) {
                if ($cur -icontains $a) { $cur = @($cur | Where-Object { $_ -ine $a }) } else { Write-Warn "'$name' has no alias '$a'." }
            }
            $p['aliases'] = @($cur)
        }
        if ($SetEnv -or $UnsetEnv) {
            if ($p['env'] -isnot [Collections.IDictionary]) { $p['env'] = [ordered]@{} }
            $envd = $p['env']
            foreach ($k in $script:EnvSettings.Keys) {
                # One variable whatever its case: Windows reads "http_proxy" and
                # "HTTP_PROXY" as one, so the new spelling replaces the old entry.
                foreach ($old in @($envd.Keys | Where-Object { $_ -ieq $k -and $_ -cne $k })) { $envd.Remove($old) }
                $envd[$k] = $script:EnvSettings[$k]
            }
            foreach ($k in @($UnsetEnv | Where-Object { $_ })) {
                $hit = @($envd.Keys | Where-Object { $_ -ieq $k })
                if ($hit.Count) { foreach ($h in $hit) { $envd.Remove($h) } } else { Write-Warn "'$name' does not set $k." }
            }
        }
        if ($script:Bound.ContainsKey('Notes')) { if ($Notes) { $p['notes'] = $Notes } else { $p.Remove('notes') } }
        if ($script:Bound.ContainsKey('ProfileArgs')) { $p['args'] = @($ProfileArgs | Where-Object { $_ }) }
        if ($script:Bound.ContainsKey('UserDataDir')) {
            $new = Get-FullPath $UserDataDir '-UserDataDir'
            $old = Get-FullPath $p['userDataDir'] 'userDataDir'
            if (-not (Test-PathEqual $new $old)) {
                $hasData = [IO.Directory]::Exists($old) -and @([IO.Directory]::EnumerateFileSystemEntries($old) | Select-Object -First 1).Count
                if ($hasData -and -not $Force) {
                    throw "Changing userDataDir does not move data: '$old' would be left behind and '$name' would start signed out. Move the folder first, or add -Force."
                }
                if (-not $p['codexHomeDir'] -and $p['shareCodexHome'] -ne $true) {
                    $keep = [IO.Path]::Combine($old, '.codex')
                    $p['codexHomeDir'] = Compress-UserPath $keep
                    Write-Note "codexHomeDir stays at $(Compress-UserPath $keep); change it with -CodexHomeDir."
                }
                $p['userDataDir'] = Compress-UserPath $new
            }
        }
        if ($script:Bound.ContainsKey('CodexHomeDir')) { $p.Remove('shareCodexHome'); $p['codexHomeDir'] = Compress-UserPath (Get-FullPath $CodexHomeDir '-CodexHomeDir') }
        if ($ShareCodexHome) { $p.Remove('codexHomeDir'); $p['shareCodexHome'] = $true }
        if ($IsolateCodexHome) {
            $p.Remove('shareCodexHome')
            if (-not $p['codexHomeDir']) { $p['codexHomeDir'] = Compress-UserPath ([IO.Path]::Combine((Get-FullPath $p['userDataDir'] 'userDataDir'), '.codex')) }
        }
        return $name
    }
    if (-not $res.Changed) { if (-not $WhatIfPreference) { Write-Ok 'No change.' }; return }
    $name = $res.Result
    Write-Ok "Updated '$name'."
    $needsRestart = @('SetEnv', 'UnsetEnv', 'ProfileArgs', 'UserDataDir', 'CodexHomeDir', 'ShareCodexHome', 'IsolateCodexHome' | Where-Object { $script:Bound.ContainsKey($_) }).Count
    $v = Get-ProfileView $res.Config $name
    if ($needsRestart -and @(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $v }).Count) { Write-Note "'$name' is running; restart it to apply: $($script:ToolName) $name -Restart" }
}

# Positional words are split on commas too: through pwsh -File and the .cmd entry,
# "alias work a,b" arrives as the one word "a,b", as -Alias a,b does.
function Invoke-Alias {
    $aliases = @(Split-ListValue (@($script:RestArgs) + @($Alias)))
    $script:RestArgs = @()
    if (-not $script:Tgt -or -not $aliases.Count) { throw 'Usage: alias PROFILE ALIAS [ALIAS ...]' }
    $res = Update-Config "add alias(es) to '$($script:Tgt)'" {
        param($cfg)
        $name = Resolve-ProfileName $cfg $script:Tgt
        $key = Find-ProfileKey $cfg $name
        if (-not $key) { $key = 'default'; $cfg['profiles'][$key] = [ordered]@{} }
        $p = $cfg['profiles'][$key]
        $cur = [Collections.Generic.List[string]]::new()
        if (Test-StringArray $p['aliases']) { foreach ($a in $p['aliases']) { $cur.Add($a) } }
        foreach ($a in $aliases) { if (-not ($cur -icontains $a)) { $cur.Add($a) } }
        $p['aliases'] = @($cur)
        return $name
    }
    if ($res.Changed) { Write-Ok "'$($res.Result)' now answers to: $((Get-ProfileView $res.Config $res.Result).Aliases -join ', ')" }
    elseif (-not $WhatIfPreference) { Write-Ok 'Already set; no change.' }
}

function Invoke-Unalias {
    $aliases = @(Split-ListValue (@($script:Tgt) + @($script:RestArgs)))
    $script:RestArgs = @()
    if (-not $aliases.Count) { throw 'Usage: unalias ALIAS [ALIAS ...]' }
    $res = Update-Config 'remove alias(es)' {
        param($cfg)
        $removed = [Collections.Generic.List[string]]::new()
        foreach ($k in @($cfg['profiles'].Keys)) {
            $p = $cfg['profiles'][$k]
            if ($p -isnot [Collections.IDictionary] -or -not (Test-StringArray $p['aliases'])) { continue }
            $keep = @($p['aliases'] | Where-Object { $aliases -inotcontains $_ })
            if ($keep.Count -ne @($p['aliases']).Count) { $p['aliases'] = $keep; $removed.Add($k) }
        }
        return $removed
    }
    if ($res.Changed) { Write-Ok "Removed from: $(@($res.Result) -join ', ')" } elseif (-not $WhatIfPreference) { Write-Warn 'No such alias.' }
}

function Invoke-Rename {
    $newName = if ($script:RestArgs.Count) { [string]$script:RestArgs[0] } else { $null }
    $script:RestArgs = @($script:RestArgs | Select-Object -Skip 1)
    Assert-NoExtraArgs
    if (-not $script:Tgt -or -not $newName) { throw 'Usage: rename PROFILE NEW-NAME' }
    if ($newName -ieq 'default') { throw "'default' is built in; pick another name." }
    $problem = Get-NameProblem $newName
    if ($problem) { throw "Cannot rename to that: $problem." }
    $before = (Read-Config).Config
    $oldName = Resolve-ProfileName $before $script:Tgt
    if ($oldName -eq 'default') { throw 'The built-in default profile cannot be renamed.' }
    # The profile's shortcuts are renamed with it. Whatever could stop that is checked
    # before the config changes, so a refusal leaves the config and the shortcuts as
    # they were, and a new shortcut exists before the old one is removed.
    $links = @(foreach ($dir in Get-ShortcutDirs 'Both') {
            $old = Get-ShortcutPath $dir $oldName
            if (Test-ShortcutOwned $old) { [pscustomobject]@{ Dir = $dir; Old = $old; New = Get-ShortcutPath $dir $newName } }
        })
    $app = $null
    if ($links.Count) {
        foreach ($l in $links) {
            if (-not (Test-PathEqual $l.Old $l.New) -and [IO.File]::Exists($l.New) -and -not (Test-ShortcutOwned $l.New)) {
                throw "$($l.New) exists and is not this configuration's shortcut. Nothing was renamed."
            }
        }
        Assert-ShortcutScript
        $app = Find-ChatGptApp $before
    }
    $res = Update-Config "rename profile '$oldName' to '$newName'" {
        param($cfg)
        $old = Resolve-ProfileName $cfg $script:Tgt
        if ($old -cne $oldName) { throw 'The config changed while this command ran. Nothing was renamed; run it again.' }
        $clash = Find-ProfileKey $cfg $newName
        if ($clash -and $clash -cne $old) { throw "A profile named '$clash' already exists." }
        $rebuilt = [ordered]@{}
        foreach ($k in @($cfg['profiles'].Keys)) { if ($k -ceq $old) { $rebuilt[$newName] = $cfg['profiles'][$k] } else { $rebuilt[$k] = $cfg['profiles'][$k] } }
        $cfg['profiles'] = $rebuilt
        return $old
    }
    if (-not $res.Changed) { return }
    Rename-ProfileState $oldName $newName
    Write-Ok "Renamed '$oldName' to '$newName'. Its folders did not move."
    if (-not $links.Count) { return }
    Set-ProfileShortcut (Get-ProfileView $res.Config $newName) $app @($links | ForEach-Object { $_.Dir })
    foreach ($l in $links) {
        # A rename that only changes case names the same file twice.
        if (-not (Test-PathEqual $l.Old $l.New) -and [IO.File]::Exists($l.New)) { Remove-Contained $l.Old $l.Dir }
    }
}

# Refuses to move a folder that is not one profile's alone: one off a drive letter, a
# drive root, a protected folder or one holding it, or a folder another profile uses.
# Test-Config refuses a config that names one, but a hand edit can still hold one,
# and this is the last check before data moves.
function Assert-SafeToTrash([string]$Path, [object[]]$Others) {
    if (-not (Test-LocalDrivePath $Path)) { throw "Refusing to move '$Path': it is not on a drive letter. Nothing was moved." }
    if ([IO.Path]::GetPathRoot($Path).TrimEnd('\') -ieq $Path.TrimEnd('\')) { throw "Refusing to move '$Path': it is a drive root. Nothing was moved." }
    $real = Resolve-RealPath $Path
    $hasLink = $real -and -not (Test-PathEqual $real $Path)
    if ($hasLink -and -not (Test-LocalDrivePath $real)) { throw "Refusing to move '$Path': it resolves to '$real', which is not on a drive letter. Nothing was moved." }
    if ($hasLink -and [IO.Path]::GetPathRoot($real).TrimEnd('\') -ieq $real.TrimEnd('\')) { throw "Refusing to move '$Path': it resolves to a drive root. Nothing was moved." }
    foreach ($pd in Get-ProtectedDirs) {
        if (Test-PathOverlap $Path $pd.Path) { throw "Refusing to move '$Path': it overlaps $($pd.Why). Nothing was moved." }
        if ($hasLink -and (Test-PathOverlap $real $pd.Path)) { throw "Refusing to move '$Path': it resolves to '$real', which overlaps $($pd.Why). Nothing was moved." }
    }
    foreach ($o in $Others) {
        foreach ($d in @($o.UserDataDir, $o.EffectiveCodexDir)) {
            if ($d -and (Test-PathOverlap $Path $d)) { throw "Refusing to move '$Path': profile '$($o.Name)' uses '$d'. Nothing was moved." }
            if ($d -and $hasLink -and (Test-PathOverlap $real (Resolve-RealPath $d))) { throw "Refusing to move '$Path': profile '$($o.Name)' uses '$d'. Nothing was moved." }
        }
    }
}

# A profile's data is never deleted: it is moved beside itself, into .cg-trash, on
# the same volume so the move is a rename. The state is read back afterwards.
function Move-ToTrash {
    [CmdletBinding(SupportsShouldProcess)]
    param([string]$Path, [string]$Label, [string]$CodexHome)
    if (-not [IO.Directory]::Exists($Path)) { return }
    $trash = [IO.Path]::Combine([IO.Path]::GetDirectoryName($Path), '.cg-trash')
    $stamp = Get-FileStamp
    # The folder's own name goes into the destination, then a counter when that is
    # taken, so two folders of one profile moved in the same second never collide.
    $leaf = [IO.Path]::GetFileName($Path)
    $base = if ($leaf -ieq $Label) { "$Label-$stamp" } else { "$Label-$leaf-$stamp" }
    $dest = [IO.Path]::Combine($trash, $base)
    for ($n = 2; [IO.Directory]::Exists($dest) -or [IO.File]::Exists($dest); $n++) { $dest = [IO.Path]::Combine($trash, "$base-$n") }
    if (-not $PSCmdlet.ShouldProcess($Path, "Move to $dest")) { return }
    [void][IO.Directory]::CreateDirectory($trash)
    if (((Test-PathEqual $CodexHome $Path) -or (Test-PathWithin $CodexHome $Path)) -and
        [IO.File]::Exists([IO.Path]::Combine($CodexHome, '.dot_bridge', 'podssh', 'active.json'))) {
        $result = Invoke-DotBridge @('_move-profile-data', $Path, $dest, $CodexHome)
        if ($result.Code -ne 0) { throw "Could not move the profile. $($result.Text)" }
    }
    else { [IO.Directory]::Move($Path, $dest) }
    if ([IO.Directory]::Exists($Path) -or -not [IO.Directory]::Exists($dest)) {
        throw "Moving '$Path' to '$dest' did not take effect; check both folders."
    }
    Write-Ok "Moved $Path -> $dest (delete it yourself once you are sure)."
}

# The one deletion in this tool. It refuses a path outside $Root, and $Root itself:
# "root\..." and "root\." both normalise to the root. It reads the state back, so a
# removal that failed is reported as failed. TODO/RULES.md section 3.
function Remove-Contained([string]$Path, [string]$Root) {
    if ($Path -match '^[\\/]{2}[?.][\\/]UNC[\\/](.+)$') { $Path = '\\' + $Matches[1] }
    elseif ($Path -match '^[\\/]{2}[?.][\\/](.+)$') { $Path = $Matches[1] }
    if ($Root -match '^[\\/]{2}[?.][\\/]UNC[\\/](.+)$') { $Root = '\\' + $Matches[1] }
    elseif ($Root -match '^[\\/]{2}[?.][\\/](.+)$') { $Root = $Matches[1] }
    $full = [IO.Path]::GetFullPath($Path).TrimEnd('\')
    $rootFull = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    if (-not (Test-PathWithin $full $rootFull)) { throw "Refusing to remove '$full': it is not inside '$rootFull'." }
    if (Test-HasReparseAncestor $full $rootFull) { throw "Refusing to remove '$full': a symlink or junction lies inside '$rootFull'." }
    if (-not (Test-Path -LiteralPath $full)) { return }
    Remove-Item -LiteralPath $full -Recurse -Force
    if (Test-Path -LiteralPath $full) { throw "Removing '$full' did not take effect; it is still there." }
}

function Invoke-Remove {
    [CmdletBinding(SupportsShouldProcess)]
    param($Cfg, [switch]$Force)
    Assert-NoExtraArgs
    $name = Resolve-ProfileName $Cfg $script:Tgt
    if ($name -eq 'default') { throw "The built-in default profile can't be removed (clear its details with: set default -Email '')." }
    $v0 = Get-ProfileView $Cfg $name
    $dirs0 = @($v0.UserDataDir) + @(if ($v0.CodexHomeDir -and -not (Test-PathWithin $v0.CodexHomeDir $v0.UserDataDir)) { $v0.CodexHomeDir })
    if ($PurgeData -and -not $Force -and -not $WhatIfPreference) {
        if (-not $PSCmdlet.ShouldContinue("Move these folders of '$name' to a .cg-trash folder next to them?`n  $($dirs0 -join "`n  ")", 'Purge profile data')) { throw 'Cancelled.' }
    }
    if (-not $PSCmdlet.ShouldProcess($script:ConfigFile, "remove profile '$name'")) { return }

    $rm = Invoke-WithConfigLock {
        $rr = Read-Config
        $curCfg = $rr.Config
        $ver = $curCfg['version']
        if ((Test-IsInteger $ver) -and $ver -gt $script:SchemaVersion) {
            throw "Refusing to save: the config is schema $ver, newer than the $($script:SchemaVersion) this $($script:ToolName) understands. Update the script first."
        }
        $k = Find-ProfileKey $curCfg $name
        if (-not $k) { return [pscustomobject]@{ Changed = $false; Dirs = $dirs0 } }
        $v = Get-ProfileView $curCfg $k
        $curDirs = @($v.UserDataDir) + @(if ($v.CodexHomeDir -and -not (Test-PathWithin $v.CodexHomeDir $v.UserDataDir)) { $v.CodexHomeDir })
        if ($PurgeData) {
            # Everything that could refuse is checked under the config lock before
            # anything moves, and the folders move before the entry goes.
            $running = @(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $v })
            if ($running.Count) { throw "'$name' is running (pid $(@($running | ForEach-Object { $_.Pid }) -join ', ')). Quit it first." }
            $others = @(Get-AllProfileViews $curCfg | Where-Object { $_.Name -ne $k })
            foreach ($d in $curDirs) { Assert-SafeToTrash $d $others }
            $left = @((Test-Config $curCfg).Issues | Where-Object { $_.Level -eq 'error' -and $_.Profiles -notcontains $k } | ForEach-Object { $_.Message })
            if ($left.Count) { throw ("Removing '$name' could not be saved, because the config has other problems. Nothing was moved. Fix them first:`n  - " + ($left -join "`n  - ")) }
            if ($rr.Exists -and -not $rr.Strict -and -not $Force) {
                throw "The config holds comments or other text that is not strict JSON, and removing '$name' would rewrite it without them. Nothing was moved. Take them out with 'edit', or add -Force."
            }
            # Refuse a busy login before moving a separate desktop folder.
            if ($curDirs.Count -gt 1 -and $v.CodexHomeDir -and
                [IO.File]::Exists([IO.Path]::Combine($v.CodexHomeDir, '.dot_bridge', 'podssh', 'active.json'))) {
                $curDirs = @($v.CodexHomeDir) + @($curDirs | Where-Object { -not (Test-PathEqual $_ $v.CodexHomeDir) })
            }
            foreach ($d in $curDirs) { Move-ToTrash $d $k $v.CodexHomeDir }
        }
        elseif ($rr.Exists -and -not $rr.Strict -and -not $Force) {
            throw "The config holds comments or other text that is not strict JSON, and this change would rewrite the file without them. Take them out with 'edit' (a profile's 'notes' keeps a remark), or add -Force to rewrite it."
        }
        $curCfg['profiles'].Remove($k)
        $after = ConvertTo-ConfigJson $curCfg
        Save-ConfigText $after $rr.Hash
        return [pscustomobject]@{ Changed = $true; Dirs = $curDirs }
    }
    if (-not $rm -or -not $rm.Changed) { return }
    $dirs = $rm.Dirs
    Write-Ok "Removed '$name' from the config (previous version backed up in $(Compress-UserPath $script:BackupDir))."
    foreach ($dir in Get-ShortcutDirs 'Both') {
        $lnk = Get-ShortcutPath $dir $name
        if (-not [IO.File]::Exists($lnk)) { continue }
        if (Test-ShortcutOwned $lnk) { Remove-Contained $lnk $dir; Write-Ok "Removed shortcut $lnk" }
        else { Write-Note "Left $lnk as it is: another configuration launches it, or $($script:ToolName) did not make it." }
    }
    if (-not $PurgeData) { Write-Note "Data kept: $(@($dirs | ForEach-Object { Compress-UserPath $_ }) -join ', '). Re-adding '$name' adopts it again." }
}

function Invoke-Status($Cfg) {
    Assert-NoExtraArgs
    $views = @(Get-AllProfileViews $Cfg)
    $instances = @(Get-ChatGptInstances)
    $states = Get-ConsoleAttachment @($instances | ForEach-Object { $_.Pid })
    $rows = foreach ($i in $instances) {
        $owner = @($views | Where-Object { Test-InstanceMatch $i $_ }) | Select-Object -First 1
        $c = $states[$i.Pid]
        $gw = if ($owner -and $owner.Gateway) { Invoke-ProfileGateway $owner 'status' } else { $null }
        [pscustomobject]@{
            Pid          = $i.Pid
            Gateway      = if (-not $gw) { $null } elseif ($Json) { $gw } else { Format-GatewayHealth $gw }
            Backend      = if ($gw) { Get-ObjectProperty $gw 'backend' } else { $null }
            CodexServers = @($i.CodexPids) -join ','
            Profile      = if ($owner) { $owner.Name } else { '(unregistered)' }
            Console      = if (-not $c) { 'unknown (no answer)' } elseif ($c.State -eq 'attached') { "ATTACHED: $(Format-ProcessList $c.Sharing $i.Pid)" } elseif ($c.State -eq 'unknown') { "unknown ($($c.Detail))" } else { $c.State }
            Started      = if ($i.Started) { ([datetime]$i.Started).ToString('yyyy-MM-dd HH:mm:ss', [Globalization.CultureInfo]::InvariantCulture) } else { '' }
            UserDataDir  = if ($i.UserDataDir) { Compress-UserPath $i.UserDataDir } else { '(app default)' }
        }
    }
    if ($Json) { ConvertTo-Json -InputObject @($rows) -Depth 3; return }
    if (-not @($rows).Count) { Write-Note 'No ChatGPT Desktop instances are running.'; return }
    Write-Display ($rows | Format-Table -AutoSize | Out-String -Width 4096).TrimEnd()
    if (@($rows | Where-Object { $_.Console -like 'ATTACHED*' }).Count) {
        Write-Warn "An ATTACHED instance prints its log into that terminal and ends when it closes; 'doctor' says how to restart it detached."
    }
    if (@($rows | Where-Object { $_.Console -like 'unknown*' }).Count) {
        Write-Warn 'The console of an instance marked unknown could not be read, so whether a terminal can end it is not known.'
    }
}

function Invoke-Stop($Cfg) {
    Assert-NoExtraArgs
    $name = Resolve-ProfileName $Cfg $script:Tgt
    $view = Get-ProfileView $Cfg $name
    $running = @(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $view })
    if ($running.Count) {
        if (-not (Stop-ProfileInstances $view $running)) { return }
    }
    else { Write-Note "'$($view.Name)' is not running." }
    if ($view.Gateway -and -not $WhatIfPreference) { [void](Invoke-ProfileGateway $view 'stop') }
}

#endregion

#region ---------------------------------------------------------------- commands: sign-in and programs without the app

# An address as a hint for its owner, not as an address: d***@example.org.
function Format-MaskedEmail([string]$Address) {
    if ($Address -notmatch '^(.)[^@]*(@.+)$') { return 'an account without an address' }
    return "$($Matches[1])***$($Matches[2])"
}

# The profile whose sign-in a command reads or replaces.
function Get-SignInView($Cfg, [string]$Id) {
    $name = Resolve-ProfileName $Cfg $Id
    Assert-ConfigUsable $Cfg $name
    $view = Get-ProfileView $Cfg $name
    if (-not $view.IsDefault -and $view.SharesCodexHome) { throw "'$name' shares the sign-in of the default profile. Use default." }
    if ($view.UnmanagedDefault) { throw 'The other profiles file must include the default profile to manage the default profile home.' }
    return $view
}

# What a program of this profile gets: the caller's variables without those of another Codex
# or OpenAI setup, then the profile's own, then its Codex home.
function Get-CommandEnvironment($Cfg, $View) {
    $envd = Get-BaseEnvironment 'inherit'
    [void](Set-ProfileVariables $Cfg $View $envd)
    $envd['CODEX_HOME'] = $View.EffectiveCodexDir
    return $envd
}

function Invoke-Run($Cfg) {
    $view = Get-ProfileView $Cfg (Resolve-ProfileName $Cfg $script:Tgt)
    Assert-ConfigUsable $Cfg $view.Name
    $words = @($script:CommandWords)
    if ($DryRun -or $WhatIfPreference) { Write-Note "Would run $($words[0]) with the variables of '$($view.Name)'."; return }
    $wanted = Get-CommandEnvironment $Cfg $view
    # In a PowerShell session these are the variables of the caller, so all of them come back at the end.
    $before = Get-BaseEnvironment 'inherit'
    # Exit codes belong to the program. PowerShell can be set to turn them into errors of its own.
    $PSNativeCommandUseErrorActionPreference = $false
    try {
        foreach ($k in @($before.Keys)) { if (-not $wanted.ContainsKey($k)) { [Environment]::SetEnvironmentVariable($k, $null) } }
        foreach ($k in @($wanted.Keys)) { [Environment]::SetEnvironmentVariable($k, $wanted[$k]) }
        $program = Get-Command $words[0] -CommandType Application, ExternalScript -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $program) { Stop-CannotRun "No program '$($words[0])' on PATH." }
        $programArgs = @($words | Select-Object -Skip 1)
        $global:LASTEXITCODE = 0
        & $program.Source @programArgs
        $script:ExitCode = $global:LASTEXITCODE
    }
    finally {
        foreach ($k in @($wanted.Keys)) { if (-not $before.ContainsKey($k)) { [Environment]::SetEnvironmentVariable($k, $null) } }
        foreach ($k in @($before.Keys)) { [Environment]::SetEnvironmentVariable($k, $before[$k]) }
    }
}

function Invoke-Env($Cfg) {
    Assert-NoExtraArgs
    $view = Get-ProfileView $Cfg (Resolve-ProfileName $Cfg $script:Tgt)
    if ($Json) { [ordered]@{ CODEX_HOME = $view.EffectiveCodexDir } | ConvertTo-Json }
    else { "`$env:CODEX_HOME = $(ConvertTo-SingleQuoted $view.EffectiveCodexDir)" }
    $own = @(@($Cfg['env'].Keys) + @($view.Env.Keys) | Where-Object { $_ } | Sort-Object -Unique)
    # On stderr: stdout is for a shell to run.
    if ($own.Count) { [Console]::Error.WriteLine("Not printed, because a value can be a secret: $($own -join ', '). 'run' sets them.") }
}

function Find-CodexProgram {
    if ($CodexExe) {
        $path = Get-FullPath $CodexExe '-CodexExe'
        if (-not [IO.File]::Exists($path)) { throw "-CodexExe names no file: $path" }
        return $path
    }
    $onPath = Get-Command codex -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($onPath) { return $onPath.Source }
    $own = "$env:LOCALAPPDATA/DotBridge/tools/codex.exe"
    if ([IO.File]::Exists($own)) { return $own }
    throw 'Codex CLI is missing. Run npm install -g @openai/codex, or name it with -CodexExe.'
}

# A browser that takes its data folder as an argument. Only then is its sign-in separate from the others.
function Find-SignInBrowser {
    if ($Browser) {
        $path = Get-FullPath $Browser '-Browser'
        if (-not [IO.File]::Exists($path)) { throw "-Browser names no file: $path" }
        return $path
    }
    foreach ($exe in 'msedge.exe', 'chrome.exe', 'brave.exe') {
        foreach ($hive in 'HKCU:', 'HKLM:') {
            $key = Get-Item -LiteralPath "$hive\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\$exe" -ErrorAction SilentlyContinue
            $path = if ($key) { ([string]$key.GetValue('')).Trim('"') } else { $null }
            if ($path -and [IO.File]::Exists($path)) { return $path }
        }
    }
    throw 'Found no Edge, Chrome or Brave. Name one with -Browser, or use --device-auth.'
}

# Signs in through codex app-server, whose protocol gives the address to the caller and opens no browser itself.
# $SignInHome is a temporary Codex home. Nothing here touches the sign-in that the profile has.
function Invoke-CodexSignIn($Cfg, $View, [string]$Codex, [string]$SignInHome, [string]$BrowserExe) {
    $psi = [Diagnostics.ProcessStartInfo]::new($Codex)
    foreach ($a in '-c', 'cli_auth_credentials_store=file', 'app-server') { $psi.ArgumentList.Add($a) }
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
    $psi.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    $psi.WorkingDirectory = $SignInHome
    $psi.Environment.Clear()
    $envd = Get-CommandEnvironment $Cfg $View
    foreach ($k in $envd.Keys) { $psi.Environment[$k] = $envd[$k] }
    $psi.Environment['CODEX_HOME'] = $SignInHome
    $kind = if ($BrowserExe) { 'chatgpt' } else { 'chatgptDeviceCode' }
    $p = [Diagnostics.Process]::Start($psi)
    try {
        [void]$p.StandardError.ReadToEndAsync()
        $send = {
            param($Message)
            $Message['jsonrpc'] = '2.0'
            $p.StandardInput.WriteLine(($Message | ConvertTo-Json -Compress -Depth 5))
            $p.StandardInput.Flush()
        }
        & $send @{ id = 1; method = 'initialize'; params = @{ clientInfo = @{ name = $script:ToolName; version = $script:ToolVersion } } }
        # A minute for the program to start and to give the address. Then the person has the time.
        $deadline = [DateTime]::UtcNow.AddSeconds(60)
        $loginId = $null
        while ($true) {
            $line = $p.StandardOutput.ReadLineAsync()
            # In slices, so that Ctrl+C ends the wait.
            while (-not $line.Wait(500)) {
                if ([DateTime]::UtcNow -lt $deadline) { continue }
                if (-not $loginId) { throw 'Codex CLI did not answer within a minute. Update it and try again.' }
                throw "Nobody finished the sign-in within $([int]($script:SignInSeconds / 60)) minutes."
            }
            if ($null -eq $line.Result) { throw 'Codex CLI ended before the sign-in was complete. Update it and try again.' }
            $reply = try { $line.Result | ConvertFrom-Json -AsHashtable } catch { $null }
            if ($reply -isnot [Collections.IDictionary]) { continue }
            if ($reply['error'] -and $reply['id']) { throw "Codex CLI refused to start the sign-in: $($reply['error']['message'])" }
            if ($reply['id'] -eq 1) {
                & $send @{ method = 'initialized' }
                & $send @{ id = 2; method = 'account/login/start'; params = @{ type = $kind } }
            }
            elseif ($reply['id'] -eq 2) {
                $loginId = $reply['result']['loginId']
                $deadline = [DateTime]::UtcNow.AddSeconds($script:SignInSeconds)
                $address = [string]$(if ($BrowserExe) { $reply['result']['authUrl'] } else { $reply['result']['verificationUrl'] })
                if ($address -notmatch '\Ahttps://') { throw 'Codex CLI gave no address for the sign-in. Update it and try again.' }
                if ($BrowserExe) { Start-SignInBrowser $View $BrowserExe $address }
                else { Write-Line "Open $address in a browser that is signed in as this member, or as nobody, and enter the code $($reply['result']['userCode'])" }
                Write-Note 'Waiting for the sign-in. Until it is complete, the programs of this profile keep the old one.'
            }
            elseif ($reply['method'] -ceq 'account/login/completed' -and $loginId -and $reply['params']['loginId'] -ceq $loginId) {
                if ($reply['params']['success'] -ne $true) { throw "The sign-in failed: $($reply['params']['error'] ?? 'no reason given')." }
                return
            }
        }
    }
    finally {
        # The end of its input ends the program and the address that it listens on.
        try { $p.StandardInput.Close() } catch [IO.IOException] { Write-Trace 'The sign-in program had already ended.' }
        if (-not $p.WaitForExit(5000)) { $p.Kill($true); [void]$p.WaitForExit(5000) }
        $p.Dispose()
    }
}

function Start-SignInBrowser($View, [string]$BrowserExe, [string]$Address) {
    # In the Codex home, so that a move or a purge of the profile takes it along.
    $data = [IO.Path]::Combine($View.EffectiveCodexDir, $script:SignInBrowserDir)
    if ([IO.File]::Exists([IO.Path]::Combine($data, $script:RefusedMark))) {
        # The last sign-in was refused, so somebody else is signed in there. The mark goes last, with the folder.
        try {
            foreach ($entry in [IO.DirectoryInfo]::new($data).EnumerateFileSystemInfos()) { if ($entry.Name -cne $script:RefusedMark) { Remove-Contained $entry.FullName $data } }
            Remove-Contained $data $View.EffectiveCodexDir
        }
        catch { throw "The browser window of the refused sign-in is still open. Close it and run login again. ($($_.Exception.Message))" }
    }
    [void][IO.Directory]::CreateDirectory($data)
    $psi = [Diagnostics.ProcessStartInfo]::new($BrowserExe)
    $psi.ArgumentList.Add("--user-data-dir=$data")
    foreach ($switch in 'no-first-run', 'no-default-browser-check', 'new-window') { $psi.ArgumentList.Add("--$switch") }
    $psi.ArgumentList.Add($Address)
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    [Diagnostics.Process]::Start($psi).Dispose()
    Write-Line "Sign in as the member for '$($View.Name)' in the browser window that opens. Only this profile uses its data folder."
}

# One user in one workspace. Without a user id the address decides.
function Test-SameMember($A, $B) {
    if (-not $A -or -not $B -or $A.AccountId -ine $B.AccountId) { return $false }
    if ($A.UserId -and $B.UserId) { return $A.UserId -ieq $B.UserId }
    return [bool]($A.Email -and $A.Email -ieq $B.Email)
}

# Why a new sign-in must not become the one of this profile, or nothing.
function Get-SignInProblem($Cfg, $View, $Old, $New) {
    if (-not $New -or -not $New.AccountId -or -not ($New.UserId -or $New.Email)) { return 'The new sign-in names no account.' }
    $who = Format-MaskedEmail $New.Email
    foreach ($other in @(Get-AllProfileViews $Cfg)) {
        if ((Test-PathEqual $other.EffectiveCodexDir $View.EffectiveCodexDir) -or $other.UnmanagedDefault) { continue }
        if (Test-SameMember (Get-DetectedAccount $other) $New) { return "You signed in as $who, the user that profile '$($other.Name)' already has." }
    }
    if ($View.Email -and $New.Email -ine $View.Email) { return "You signed in as $who, but '$($View.Name)' is for $(Format-MaskedEmail $View.Email)." }
    if ($Old -and $Old.AccountId -and -not $Force -and -not (Test-SameMember $Old $New)) {
        return "You signed in as $who, which is another user or workspace than before. If that is what you want, add -Force."
    }
}

# Profiles that hold another seat of the same workspace.
function Get-SeatNeighbor($Cfg, $View, $Member) {
    foreach ($other in @(Get-AllProfileViews $Cfg)) {
        if ((Test-PathEqual $other.EffectiveCodexDir $View.EffectiveCodexDir) -or $other.UnmanagedDefault) { continue }
        $acc = Get-DetectedAccount $other
        if ($acc -and $Member.AccountId -and $acc.AccountId -ieq $Member.AccountId) { $other.Name }
    }
}

function Invoke-Login {
    [CmdletBinding(SupportsShouldProcess)]
    param($Cfg)
    Assert-NoExtraArgs
    $view = Get-SignInView $Cfg $script:Tgt
    $codex = Find-CodexProgram
    $browserExe = if ($DeviceAuth) { $null } else { Find-SignInBrowser }
    $way = if ($browserExe) { "in $([IO.Path]::GetFileNameWithoutExtension($browserExe)) with a data folder of its own" } else { 'with a device code' }
    if (-not $PSCmdlet.ShouldProcess($view.Name, "Sign in $way")) { return }
    $codexDir = $view.EffectiveCodexDir
    $target = [IO.Path]::Combine($codexDir, 'auth.json')
    [void][IO.Directory]::CreateDirectory($codexDir)
    # An interrupted sign-in can leave its folder, and a key in it. The name has the process that made it.
    foreach ($left in [IO.DirectoryInfo]::new($codexDir).EnumerateDirectories("$($script:SignInHomePrefix)*")) {
        $maker = if ($left.Name -match '-home-(\d+)-') { Get-Process -Id $Matches[1] -ErrorAction SilentlyContinue }
        if (-not $maker -or $maker.StartTime.ToUniversalTime() -gt $left.CreationTimeUtc) { Remove-Contained $left.FullName $codexDir }
    }
    # Inside the Codex home: the same rights, and the same drive for the one step that replaces the file.
    $signInHome = [IO.Path]::Combine($codexDir, "$($script:SignInHomePrefix)$PID-$([guid]::NewGuid().ToString('N'))")
    [void][IO.Directory]::CreateDirectory($signInHome)
    try {
        Invoke-CodexSignIn $Cfg $view $codex $signInHome $browserExe
        $new = Get-DetectedAccount ([pscustomobject]@{ EffectiveCodexDir = $signInHome })
        $problem = Get-SignInProblem $Cfg $view (Get-DetectedAccount $view) $new
        if ($problem -and $browserExe) { [IO.File]::WriteAllText([IO.Path]::Combine($codexDir, $script:SignInBrowserDir, $script:RefusedMark), '') }
        if ($problem) { throw "$problem $(if ([IO.File]::Exists($target)) { 'The old sign-in of this profile is unchanged.' } else { 'Nothing was saved.' })" }
        try { Move-FileOver ([IO.Path]::Combine($signInHome, 'auth.json')) $target }
        catch { throw "Cannot replace $target, so the old sign-in of this profile is unchanged. Close the program that holds the file, or allow writing, and run login again. ($($_.Exception.Message))" }
    }
    finally {
        try { Invoke-IoRetry { Remove-Contained $signInHome $codexDir } }
        catch { Write-Warn "Delete $signInHome yourself, because a key can be in it: $($_.Exception.Message)" }
    }
    Write-Ok "'$($view.Name)' is signed in as $(Format-MaskedEmail $new.Email)$(if ($new.Plan) { " ($($new.Plan))" })."
    $neighbors = @(Get-SeatNeighbor $Cfg $view $new)
    if ($neighbors.Count) { Write-Warn "The same workspace: '$($neighbors -join "', '")'. $($script:SeatNote)" }
    if (@(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $view }).Count) {
        Write-Note "ChatGPT Desktop of this profile is open and can still hold the old sign-in. Restart it with 'launch $($view.Name) -Restart'."
    }
}

# The state of one sign-in, from a live quota read by dot_bridge. It reads typed fields only.
function Get-SignInState($View) {
    $state = [ordered]@{ profile = $View.Name; state = 'unknown'; detail = $null }
    if (-not (Test-ProfileSignedIn $View)) {
        $state.state = 'never_signed_in'
        $state.detail = "Sign in: $($script:ToolName) login $($View.Name)"
        return $state
    }
    $prefix = @('--codex-home', $View.EffectiveCodexDir)
    $answer = Invoke-DotBridge ($prefix + @('quota', '--json'))
    $report = try { $answer.Text | ConvertFrom-Json -DateKind String -ErrorAction Stop } catch { $null }
    if ($answer.Code -ne 0 -or -not $report) {
        $code = if ($report) { Get-ObjectProperty $report 'code' } else { $null }
        if ($code -ceq 'reauth_required') {
            $state.state = 'sign_in_again'
        }
        $state.detail = [string]$(if ($report) { Get-ObjectProperty $report 'error' } else { "dot_bridge gave no answer (exit code $($answer.Code))." })
        return $state
    }
    $usage = $report.preflight
    if ($usage.source -cne 'none') {
        if ($usage.limit_reached -eq $true -or $usage.allowed -eq $false) {
            $resets = @(foreach ($w in 'five_hour_window', 'weekly_window') { $window = $usage.$w; if ($window -and $window.used_percent -ge 100) { $window.reset_at } })
            $state.state = 'limit_reached'
            $state.detail = "The sign-in is valid. The limit for Codex credits is reached$(if ($resets.Count) { " until $(@($resets | Sort-Object)[-1])" })."
        }
        else { $state.state = 'ok' }
        return $state
    }
    $reason = Get-ObjectProperty $report 'wham_usage_error'
    $offline = (Get-ObjectProperty $report 'fault_code') -ceq 'upstream_unreachable'
    if (-not $offline -and $reason -ceq 'refresh_failed') {
        # The key expired, or the service refused a good one without a reason. The network and the key itself tell.
        $look = try { (Invoke-DotBridge ($prefix + @('doctor', '--network', '--json'))).Text | ConvertFrom-Json -ErrorAction Stop } catch { $null }
        $network = if ($look) { Get-ObjectProperty $look 'network' } else { $null }
        $reachable = if ($network) { Get-ObjectProperty $network 'upstream_reachable' } else { $null }
        $offline = $reachable -eq $false
        $auth = if ($look) { Get-ObjectProperty $look 'auth' } else { $null }
        $claims = if ($auth) { Get-ObjectProperty $auth 'claims' } else { $null }
        if ($claims -and (Get-ObjectProperty $claims 'expired') -eq $true) {
            if ($reachable) { $state.state = 'sign_in_again' }
            $state.detail = "The key expired and could not be renewed. Sign in again: $($script:ToolName) login $($View.Name)"
        }
        else { $state.detail = 'Something refused a key that is still valid, and gave no reason. A proxy can answer like this. Run dot_bridge doctor --live.' }
    }
    if ($offline) { $state.state = 'no_network'; $state.detail = 'The service did not answer. Nothing is known about the sign-in.' }
    elseif (-not $state.detail) { $state.detail = "The service gave no quota ($reason). Run dot_bridge doctor --live." }
    return $state
}

function Invoke-Check($Cfg) {
    $named = @(@($script:Tgt) + $script:RestArgs | Where-Object { $_ })
    $views = if ($named.Count) { foreach ($id in $named) { Get-SignInView $Cfg $id } }
    else { Get-AllProfileViews $Cfg | Where-Object { $_.IsDefault -or -not $_.SharesCodexHome } | Where-Object { -not $_.UnmanagedDefault } }
    $silent = $null
    $states = @(foreach ($v in $views) {
            if ($silent -and (Test-ProfileSignedIn $v)) {
                # Every profile has the same service, and an answer that does not come takes long.
                [ordered]@{ profile = $v.Name; state = 'no_network'; detail = "Not asked, because the service did not answer for '$silent'." }
                continue
            }
            $one = Get-SignInState $v
            if ($one.state -ceq 'no_network') { $silent = $v.Name }
            $one
        })
    # The first state in this order that any profile has. A profile that never had a sign-in counts only by name.
    foreach ($s in $script:CheckExit.Keys) {
        if ($s -ceq 'never_signed_in' -and -not $named.Count) { continue }
        if (@($states | Where-Object { $_.state -ceq $s }).Count) { $script:ExitCode = $script:CheckExit[$s]; break }
    }
    if ($Json) { [ordered]@{ exit_code = $script:ExitCode; profiles = $states } | ConvertTo-Json -Depth 4; return }
    foreach ($s in $states) {
        $line = "$($s.profile): $($s.state)$(if ($s.detail) { ". $($s.detail)" })"
        if ($s.state -ceq 'ok') { Write-Ok $line } elseif ($s.state -ceq 'never_signed_in' -and -not $named.Count) { Write-Note $line } else { Write-Bad $line }
    }
}

#endregion

#region ---------------------------------------------------------------- commands: seed, shortcuts, discover

function Test-SeedItemBlocked([string]$Item) {
    if ($script:SeedBlocked -contains $Item) { return $true }
    if (Test-WildcardAny $Item $script:SeedBlockedPatterns) { return $true }
    return $false
}

# Copies a file or directory without following symlinks/junctions and enforcing
# Test-SeedItemBlocked at every nested level so credentials cannot escape via links.
function Copy-SeedSafe([IO.FileSystemInfo]$SourceEntry, [string]$DestPath) {
    if (($SourceEntry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        Write-Warn "  skip  $($SourceEntry.FullName) (symlink or junction; never followed during seed)"
        return $false
    }
    if ($SourceEntry -is [IO.FileInfo]) {
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($DestPath))
        [IO.File]::Copy($SourceEntry.FullName, $DestPath, $true)
        return $true
    }
    [void][IO.Directory]::CreateDirectory($DestPath)
    foreach ($child in ([IO.DirectoryInfo]$SourceEntry).EnumerateFileSystemInfos()) {
        if (($child.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            Write-Warn "  skip  $($child.FullName) (symlink or junction; never followed during seed)"
            continue
        }
        if (Test-SeedItemBlocked $child.Name) {
            Write-Warn "  skip  $($child.FullName) (blocked credential, database, lock or session item)"
            continue
        }
        [void](Copy-SeedSafe $child ([IO.Path]::Combine($DestPath, $child.Name)))
    }
    return $true
}

function Invoke-Seed {
    [CmdletBinding(SupportsShouldProcess)]
    param($Cfg, [string]$ProfileId, [string]$From)
    $name = Resolve-ProfileName $Cfg $ProfileId
    # Seed writes into the profile's folder, so a folder the config may not name is
    # refused here, as a launch refuses it.
    Assert-ConfigUsable $Cfg $name
    $v = Get-ProfileView $Cfg $name
    if ($v.SharesCodexHome) { throw "'$name' uses ~/.codex directly; there is nothing to seed." }
    $src = if (-not $From -or $From -ieq 'default') { [IO.Path]::Combine($HOME, '.codex') }
    elseif ($From -match '[\\/:~]') { Get-FullPath $From '-SeedFrom' }
    else { (Get-ProfileView $Cfg (Resolve-ProfileName $Cfg $From)).EffectiveCodexDir }
    if (Test-PathOverlap $src $v.CodexHomeDir) { throw "The source and the destination overlap ('$src' and '$($v.CodexHomeDir)')." }
    if (Test-PathOverlap (Resolve-RealPath $src) (Resolve-RealPath $v.CodexHomeDir)) { throw "The source and the destination resolve to overlapping folders ('$src' and '$($v.CodexHomeDir)')." }
    if (-not [IO.Directory]::Exists($src)) { throw "Source folder '$src' does not exist." }
    $rawItems = if ($Include) { @($Include) } else { $script:SeedDefault }
    $seenItems = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $items = [Collections.Generic.List[string]]::new()
    foreach ($it in $rawItems) { if ($seenItems.Add($it)) { $items.Add($it) } }
    foreach ($item in $items) {
        # Windows drops a trailing dot or space, so "auth.json." opens auth.json.
        # A name is taken only as it is spelled on disk.
        if ($item -match '[\\/:*?"<>|]' -or $item -in '.', '..' -or $item -cne $item.Trim() -or $item.EndsWith('.')) {
            throw "'$item': name a top-level file or folder of the Codex home, exactly as it is spelled."
        }
        if (Test-SeedItemBlocked $item) { throw "'$item' holds account, lock, database or session data and is never copied between profiles." }
    }
    if ($items -contains 'plugins') { Write-Warn "plugins/ stores paths into '$src'; plugins may need reinstalling in '$name'." }
    if ($items -contains 'config.toml') { Write-Warn "config.toml can reference absolute paths under '$src' and MCP server secrets; review config.toml in '$name'." }
    # Items are found by their long names only, so a short 8.3 alias of a refused
    # name, such as AUTH~1.JSO, matches nothing.
    $onDisk = @{}
    foreach ($e in [IO.DirectoryInfo]::new($src).EnumerateFileSystemInfos()) { $onDisk[$e.Name] = $e }
    Write-Line "Seeding '$name' from $(Compress-UserPath $src):"
    if ($PSCmdlet.ShouldProcess($v.CodexHomeDir, 'Create directory')) { [void][IO.Directory]::CreateDirectory($v.CodexHomeDir) }
    $seedBase = '{0}-{1}' -f $name, (Get-FileStamp -Milliseconds)
    $backupRoot = [IO.Path]::Combine($script:BackupDir, 'seed', $seedBase)
    for ($n = 2; [IO.Directory]::Exists($backupRoot); $n++) { $backupRoot = [IO.Path]::Combine($script:BackupDir, 'seed', "$seedBase-$n") }
    foreach ($item in $items) {
        $entry = $onDisk[$item]
        if (-not $entry) { Write-Line "  skip  $item (not in source)" -Color DarkGray; continue }
        if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            Write-Warn "  skip  $($entry.Name) (symlink or junction; never followed during seed)"
            continue
        }
        $s = $entry.FullName
        $d = [IO.Path]::Combine($v.CodexHomeDir, $entry.Name)
        if ([IO.File]::Exists($d) -or [IO.Directory]::Exists($d)) {
            if (-not $Force) { Write-Line "  keep  $($entry.Name) (already present; -Force replaces it)" -Color DarkGray; continue }
            if (-not $PSCmdlet.ShouldProcess($d, 'Replace (old copy is backed up)')) { continue }
            [void][IO.Directory]::CreateDirectory($backupRoot)
            $saved = [IO.Path]::Combine($backupRoot, $entry.Name)
            Copy-Item -LiteralPath $d -Destination $saved -Recurse -Force
            if (-not ([IO.File]::Exists($saved) -or [IO.Directory]::Exists($saved))) { throw "Backing up '$d' failed; nothing was replaced." }
            Remove-Contained $d $v.CodexHomeDir
        }
        elseif (-not $PSCmdlet.ShouldProcess($d, "Copy from $s")) { continue }
        if (Copy-SeedSafe $entry $d) { Write-Line "  copy  $($entry.Name)" -Color Green }
    }
}

function Get-ShortcutDirs([string]$Where) {
    $out = @()
    if ($Where -in 'Desktop', 'Both') { $out += [Environment]::GetFolderPath('Desktop') }
    if ($Where -in 'StartMenu', 'Both') { $out += [IO.Path]::Combine([Environment]::GetFolderPath('Programs'), 'ChatGPT Profiles') }
    return $out
}

function Get-ShortcutPath([string]$Dir, [string]$Name) { return [IO.Path]::Combine($Dir, "ChatGPT ($Name).lnk") }

# The config a shortcut launches with: its -ConfigPath, or ~/.cg_profiles.json when it
# names none. $null for a shortcut this tool did not write; nothing here touches one.
function Get-ShortcutConfig([string]$Lnk) {
    if (-not [IO.File]::Exists($Lnk)) { return $null }
    try {
        $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($Lnk)
        $argv = @(Split-CommandLine $shortcut.Arguments)
        if ($argv -notcontains '-FromShortcut') { return $null }
        $fileIdx = -1
        $cfgIdx = -1
        for ($idx = 0; $idx -lt $argv.Count; $idx++) {
            if ($argv[$idx] -ieq '-File' -and $fileIdx -lt 0) { $fileIdx = $idx }
            if ($argv[$idx] -ieq '-ConfigPath' -and $cfgIdx -lt 0) { $cfgIdx = $idx }
        }
        if ($fileIdx -ge 0 -and $fileIdx + 1 -lt $argv.Count) {
            $leaf = [IO.Path]::GetFileName($argv[$fileIdx + 1])
            if ($leaf -ine "$($script:ToolName).ps1") { return $null }
        }
        elseif ([IO.Path]::GetFileName($shortcut.TargetPath) -ine "$($script:ToolName).exe" -or
                $argv[0] -ine 'launch' -or $cfgIdx -lt 0 -or $cfgIdx + 1 -ge $argv.Count) { return $null }
        return Get-FullPath $(if ($cfgIdx -ge 0 -and $cfgIdx + 1 -lt $argv.Count) { $argv[$cfgIdx + 1] } else { '~/.cg_profiles.json' })
    }
    catch { return $null }
}

# Shortcuts are named for the profile alone, so a profile of the same name in another
# config has a shortcut of the same name. Only this config's are changed or removed.
function Test-ShortcutOwned([string]$Lnk) {
    $c = Get-ShortcutConfig $Lnk
    return [bool]($c -and (Test-PathEqual $c $script:ConfigFile))
}

# pwsh from the Store lives in a versioned folder; its execution alias survives updates.
function Get-StablePwshPath {
    $p = (Get-Process -Id $PID).Path
    if ($p -match '\\WindowsApps\\' -and $env:LOCALAPPDATA) {
        $alias = [IO.Path]::Combine($env:LOCALAPPDATA, 'Microsoft', 'WindowsApps', 'pwsh.exe')
        if ([IO.File]::Exists($alias)) { return $alias }
    }
    return $p
}

function Test-TransientScriptPath {
    $sp = $script:ScriptPath
    $places = @($env:TEMP, $env:TMP) + @(if ($env:APPDATA) { [IO.Path]::Combine($env:APPDATA, 'Codex') }) + @(if ($env:LOCALAPPDATA) { [IO.Path]::Combine($env:LOCALAPPDATA, 'Packages') })
    foreach ($t in $places) {
        if ($t -and (Test-PathWithin $sp ([IO.Path]::GetFullPath($t)))) { return $true }
    }
    return $false
}

# A shortcut runs this script by its path, so a shortcut to a copy in a temporary
# folder breaks when that folder is cleaned.
function Assert-ShortcutScript {
    if ((Test-TransientScriptPath) -and -not $Force) {
        throw "This script runs from a temporary folder ($($script:ScriptPath)), and a shortcut to it would break when that folder is cleaned. Run 'install' and use the installed copy, or add -Force."
    }
}

# Writes the profile's shortcut into each of $Dirs. Every door that writes one comes
# through here (shortcut, rename and install), so the checks are here too.
function Set-ProfileShortcut {
    [CmdletBinding(SupportsShouldProcess)]
    param($View, $App, [string[]]$Dirs)
    Assert-ShortcutScript
    if ($View.Name -ine 'default') {
        $prob = Get-NameProblem $View.Name
        if ($prob -and $View.Name -notin $script:LaterCommands) { throw "Cannot create shortcut: $prob." }
    }
    $links = @()
    foreach ($dir in $Dirs) {
        $dirFull = [IO.Path]::GetFullPath($dir).TrimEnd('\')
        $lnk = [IO.Path]::GetFullPath((Get-ShortcutPath $dirFull $View.Name))
        if (-not (Test-PathWithin $lnk $dirFull)) { throw "Refusing to write shortcut '$lnk' outside '$dirFull'." }
        $links += $lnk
    }
    foreach ($lnk in $links) {
        if ([IO.File]::Exists($lnk) -and -not (Test-ShortcutOwned $lnk)) {
            throw "$lnk is not this configuration's shortcut (another configuration launches it, or $($script:ToolName) did not make it), so nothing was written. Remove it yourself, or rename this profile."
        }
    }
    $target = Get-StablePwshPath
    $icon = if ($WhatIfPreference) { $App.Exe } else { Get-StableIconPath $App }
    # -ConfigPath always: a shortcut that named no config would follow whatever
    # CG_PROFILES_CONFIG holds when it is clicked.
    $argText = 'launch {0} -FromShortcut -ConfigPath {1}' -f (Format-CommandLineArg $View.Name -Always), (Format-CommandLineArg $script:ConfigFile -Always)
    if ($script:BridgeCommand -and [IO.Path]::GetExtension($script:BridgeCommand) -ieq '.exe') {
        $target = Join-Path ([IO.Path]::GetDirectoryName((Get-DotBridgeLauncher))) 'cg_profile.exe'
        if (-not [IO.File]::Exists($target)) { throw 'Missing packaged cg_profile command. Reinstall the uv tool.' }
    }
    else {
        $argText = '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File {0} {1}' -f (Format-CommandLineArg $script:ScriptPath -Always), $argText
    }
    $shell = New-Object -ComObject WScript.Shell
    foreach ($lnk in $links) {
        if (-not $PSCmdlet.ShouldProcess($lnk, 'Create or update shortcut')) { continue }
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($lnk))
        $s = $shell.CreateShortcut($lnk)
        $s.TargetPath = $target
        $s.Arguments = $argText
        $s.WorkingDirectory = [IO.Path]::GetFullPath($HOME)
        $s.IconLocation = "$icon,0"
        $s.WindowStyle = 7
        $s.Description = "ChatGPT Desktop - profile $($View.Name)$(if ($View.Email) { " ($($View.Email))" })"
        $s.Save()
        Write-Ok "Shortcut: $lnk"
    }
}

function Invoke-Shortcut {
    [CmdletBinding(SupportsShouldProcess)]
    param($Cfg)
    Assert-NoExtraArgs
    if (-not $All -and -not $script:Tgt) { throw 'Usage: shortcut PROFILE [-Location Desktop|StartMenu|Both] [-Remove]   or   shortcut -All' }
    $views = if ($All) { @(Get-AllProfileViews $Cfg | Where-Object { -not $_.IsDefault }) } else { @(Get-ProfileView $Cfg (Resolve-ProfileName $Cfg $script:Tgt)) }
    if ($Remove) {
        foreach ($v in $views) {
            foreach ($dir in Get-ShortcutDirs $Location) {
                $lnk = Get-ShortcutPath $dir $v.Name
                if (-not [IO.File]::Exists($lnk)) { continue }
                if (-not (Test-ShortcutOwned $lnk)) { Write-Note "Left $lnk as it is: another configuration launches it, or $($script:ToolName) did not make it."; continue }
                if ($PSCmdlet.ShouldProcess($lnk, 'Remove shortcut')) { Remove-Contained $lnk $dir; Write-Ok "Removed $lnk" }
            }
        }
        return
    }
    # Every refusal before the first shortcut is written, so -All writes all or none.
    Assert-ShortcutScript
    $foreign = @(foreach ($v in $views) {
            foreach ($dir in Get-ShortcutDirs $Location) {
                $lnk = Get-ShortcutPath $dir $v.Name
                if ([IO.File]::Exists($lnk) -and -not (Test-ShortcutOwned $lnk)) { $lnk }
            }
        })
    if ($foreign.Count) { throw "Not this configuration's shortcuts, so nothing was written: $($foreign -join ', '). Remove them yourself, or rename those profiles." }
    $app = Find-ChatGptApp $Cfg
    if (-not $WhatIfPreference) { [void](Get-StableIconPath $app -Refresh) }
    foreach ($v in $views) { Set-ProfileShortcut $v $app (Get-ShortcutDirs $Location) }
}

function Invoke-Discover($Cfg) {
    Assert-NoExtraArgs
    $root = Get-FullPath $Cfg['root'] 'root'
    $views = @(Get-AllProfileViews $Cfg)
    $known = @($views | Where-Object { -not $_.IsDefault } | ForEach-Object { $_.UserDataDir })
    $isKnown = { param($d) [bool]@($known | Where-Object { Test-PathEqual $_ $d }).Count }
    $found = [Collections.Generic.List[object]]::new()
    if ([IO.Directory]::Exists($root)) {
        foreach ($d in Get-ChildItem -LiteralPath $root -Directory -Force | Where-Object { $_.Name -notlike '.*' }) {
            if ((Test-ChatGptProfileDir $d.FullName) -and -not (& $isKnown $d.FullName)) {
                $found.Add([pscustomobject]@{ Dir = $d.FullName; Source = 'folder' })
            }
        }
    }
    foreach ($i in @(Get-ChatGptInstances)) {
        if ($i.UserDataDir -and -not (& $isKnown $i.UserDataDir) -and -not @($found | Where-Object { Test-PathEqual $_.Dir $i.UserDataDir }).Count) {
            $found.Add([pscustomobject]@{ Dir = $i.UserDataDir; Source = "running (pid $($i.Pid))" })
        }
    }
    if (-not $found.Count) { Write-Ok "Nothing unregistered under $(Compress-UserPath $root) or among running instances."; return }
    foreach ($f in $found) { Write-Line "  $(Compress-UserPath $f.Dir)   [$($f.Source)]" }
    if (-not $Register) { Write-Line ''; Write-Line "Register them with: $($script:ToolName) discover -Register   (or add NAME -UserDataDir DIR -Email EMAIL)"; return }
    $res = Update-Config 'register discovered profiles' {
        param($cfg)
        $added = [Collections.Generic.List[string]]::new()
        foreach ($f in $found) {
            $taken = Get-IdentifierMap $cfg
            $base = ([IO.Path]::GetFileName($f.Dir).ToLowerInvariant() -replace '[^a-z0-9._-]', '-').Trim('.', '_', '-')
            # 48 leaves room for the "-99" a taken name gets, inside the 64 a name may have.
            if ($base.Length -gt 48) { $base = $base.Substring(0, 48).Trim('.', '_', '-') }
            if (-not $base) { $base = 'profile' }
            $name = @(@($base) + @(2..99 | ForEach-Object { "$base-$_" }) | Where-Object { -not (Get-NameProblem $_) -and -not $taken.ContainsKey($_) }) | Select-Object -First 1
            if (-not $name) { Write-Warn "Skipping $(Compress-UserPath $f.Dir): no free profile name could be made from its folder name. Add it with: add NAME -UserDataDir DIR"; continue }
            $cfg['profiles'][$name] = [ordered]@{
                aliases = @(); userDataDir = Compress-UserPath $f.Dir
                codexHomeDir = Compress-UserPath ([IO.Path]::Combine($f.Dir, '.codex')); env = [ordered]@{}; args = @()
            }
            # A folder the config may not name, such as one under AppData that an
            # instance started by hand uses, is left out so it does not block the rest.
            $bad = @((Test-Config $cfg).Issues | Where-Object { $_.Level -eq 'error' -and $_.Profiles -contains $name } | ForEach-Object { $_.Message })
            if ($bad.Count) { $cfg['profiles'].Remove($name); Write-Warn "Skipping $(Compress-UserPath $f.Dir): $($bad[0])"; continue }
            $added.Add($name)
        }
        return $added
    }
    if ($res.Changed) {
        Write-Ok "Registered: $(@($res.Result) -join ', '). Add details with: set NAME -Email EMAIL -Alias X"
        Write-Note 'Codex in these profiles now gets its own home dir; copy settings over with: seed NAME'
    }
}

#endregion
#region ---------------------------------------------------------------- commands: doctor & config maintenance

# The app left its files in the profile's folder, or this tool started it for the profile.
function Test-ProfileUsedApp($View) {
    $started = (Read-State)['profiles'][$View.Name]
    if ($started -is [Collections.IDictionary] -and $started['lastLaunched']) { return $true }
    return Test-ChatGptProfileDir $(if ($View.IsDefault) { [IO.Path]::Combine($env:APPDATA, 'Codex') } else { $View.UserDataDir })
}

function Invoke-Doctor($Cfg, $ReadResult) {
    Assert-NoExtraArgs
    $fails = 0
    Write-Line "$($script:ToolName) $($script:ToolVersion) | PowerShell $($PSVersionTable.PSVersion) | $([Environment]::OSVersion.VersionString)" -Color Cyan
    if (-not $ReadResult.Exists) { Write-Note "No config yet at $($script:ConfigFile) (the first 'add' creates it)." }
    else {
        $check = Test-Config $Cfg
        if ($check.Errors.Count) { $fails += $check.Errors.Count; foreach ($e in $check.Errors) { Write-Bad "config: $e" } }
        else { Write-Ok "Config valid: $($script:ConfigFile)" }
        foreach ($w in $check.Warnings) { Write-Warn "config: $w" }
        if (-not $ReadResult.Strict) { Write-Warn 'config: it holds comments or other text that is not strict JSON; a change made by a command refuses until they are taken out, or -Force rewrites it without them.' }
        $nb = if ([IO.Directory]::Exists($script:BackupDir)) { @(Get-ChildItem -LiteralPath $script:BackupDir -Filter 'cg_profiles.*.json' -File).Count } else { 0 }
        Write-Note "$nb config backup(s) in $(Compress-UserPath $script:BackupDir)"
    }

    $cands = @(Find-ChatGptAppCandidates $Cfg)
    if (-not $cands.Count) {
        $users = @(if ($Cfg['app']['exePath']) { 'app.exePath' }; foreach ($v in @(Get-AllProfileViews $Cfg)) { if (Test-ProfileUsedApp $v) { "'$($v.Name)'" } })
        if ($users.Count) { $fails++; Write-Bad "ChatGPT Desktop not found (install it, or set app.exePath). Used by $($users -join ', ')." }
        else { Write-Note 'ChatGPT Desktop is not installed, and no profile has used it. login, check, run and env work without it.' }
    }
    else {
        $a = $cands[0]
        Write-Ok "App: v$($a.Version) via $($a.Source): $($a.Exe)"
        if (-not $a.IsElectron) { Write-Warn "Launching through $($a.Source); the install itself can't be inspected. Launch verification still checks isolation." }
        if ($a.Source -in 'msix', 'msix-registry') {
            Write-Warn 'MSIX execution alias chatgpt-desktop.exe was not found; isolated profiles run without MSIX package identity (enable chatgpt-desktop.exe under App execution aliases for full MSIX runtime support).'
        }
        foreach ($c in @($cands | Select-Object -Skip 1)) { Write-Line "       fallback: $($c.Source): $($c.Exe)" -Color DarkGray }
    }

    if (Test-IsElevated) { Write-Warn 'This shell is elevated; a launch from it is refused without -AllowElevated, so ChatGPT/Codex does not run as administrator.' }
    $leaky = @([Environment]::GetEnvironmentVariables().Keys | ForEach-Object { [string]$_ } | Where-Object { Test-WildcardAny $_ ($script:DefaultScrub + @($Cfg['scrubEnv']) + $script:ManagedEnv) })
    if ($leaky.Count) { Write-Note "This shell has $($leaky.Count) Codex/OpenAI/Electron variable(s) ($((@($leaky | Sort-Object) | Select-Object -First 4) -join ', ')...); launches never pass them on." }

    $views = @(Get-AllProfileViews $Cfg)
    $instances = @(Get-ChatGptInstances)
    $states = Get-ConsoleAttachment @($instances | ForEach-Object { $_.Pid })
    $accountOwners = @{}
    if ($views.Count -gt 1 -and $cands.Count) {
        Write-Warn "When several profiles are open, ChatGPT Desktop may show only one tray icon. Minimize a window to keep it on the taskbar. Use 'launch NAME' to reopen a closed profile window."
    }
    foreach ($v in $views) {
        $tag = "profile '$($v.Name)'"
        try {
            $docs = Invoke-DotBridgeJson @('--codex-home', $v.EffectiveCodexDir, 'doctor', '--docs-only', '--json') 'Skill check' 'Check the bridge install.'
            foreach ($key in $docs.PSObject.Properties.Name) {
                $state = $docs.$key.status
                if ($state -eq 'current') { Write-Ok "$tag $key current" }
                else { Write-Warn "$tag $key $state. Review local edits, run setup and reconnect." }
            }
        }
        catch { Write-Warn "$tag documents unverified. Check the bridge install." }
        $run = @($instances | Where-Object { Test-InstanceMatch $_ $v })
        if ($v.Gateway) {
            $health = Invoke-ProfileGateway $v 'status'
            $backend = Get-ObjectProperty $health 'backend'
            Write-Note "${tag}: backend $(Format-Backend $backend) ('backend $($v.Name) dots|codex' switches it)."
            if ($backend -ceq 'codex') { Write-Ok "${tag}: gateway not used by the codex backend." }
            elseif (-not $health.wired -or ($run.Count -and -not $health.healthy)) {
                $fails++
                Write-Bad "${tag}: gateway unhealthy or provider not wired. Check dot_bridge gateway status."
            }
            elseif ((Get-ObjectProperty $health 'settings_match') -eq $false) { Write-Warn "${tag}: gateway $(Format-GatewayHealth $health)." }
            else { Write-Ok "${tag}: gateway $(Format-GatewayHealth $health)." }
        }
        else {
            try {
                $stale = Get-UnconfiguredGateway $v
                if ($stale) { $fails++; Write-Bad "${tag}: $stale" }
            }
            catch { $fails++; Write-Bad "${tag}: $($_.Exception.Message)" }
        }
        # An instance whose console is attached, or could not be read, is a problem:
        # whether a terminal can end it is the question this tool exists to answer.
        if ($run.Count) { $fails += Write-AttachedInstances $v $run -AsFailure -Probe $states }
        if (-not $v.IsDefault) {
            if (-not [IO.Directory]::Exists($v.UserDataDir)) { Write-Note "${tag}: not launched yet ($(Compress-UserPath $v.UserDataDir) will be created)." }
            if ($v.SharesCodexHome) { Write-Warn "${tag}: shares ~/.codex with the default profile." }
            if ($run.Count) {
                if ($run[0].Started) {
                    $started = ([datetime]$run[0].Started).ToUniversalTime()
                    if ((Get-DirActivityUtc $v.UserDataDir $v.CodexHomeDir) -ge $started.AddSeconds(-5)) { Write-Ok "${tag}: running (pid $($run[0].Pid)) and writing to its own folder." }
                    else { $fails++; Write-Bad "${tag}: running (pid $($run[0].Pid)) but its folder is untouched since start; the app may be ignoring --user-data-dir or CODEX_ELECTRON_USER_DATA_PATH." }
                    if (-not $v.SharesCodexHome) {
                        if ((Get-CodexActivityUtc $v.CodexHomeDir) -ge $started.AddSeconds(-5)) { Write-Ok "${tag}: writing Codex state to $(Compress-UserPath $v.CodexHomeDir)." }
                        else { $fails++; Write-Bad "${tag}: running (pid $($run[0].Pid)) but $(Compress-UserPath $v.CodexHomeDir) is untouched since start; the app may be ignoring CODEX_HOME." }
                    }
                }
                else { Write-Ok "${tag}: running (pid $($run[0].Pid))." }
            }
        }
        elseif ($run.Count) { Write-Ok "${tag}: running (pid $($run[0].Pid))." }
        $acc = Get-DetectedAccount $v
        $det = if ($acc) { $acc.Email } else { $null }
        $planParts = [Collections.Generic.List[string]]::new()
        if ($acc -and $acc.Plan) { $planParts.Add($acc.Plan) }
        if ($acc -and $acc.PlanActiveUntil) { $planParts.Add("plan_active_until $($acc.PlanActiveUntil)") }
        $planText = if ($planParts.Count) { " ($($planParts -join ', '))" } else { '' }
        $sharedNonDefault = $v.SharesCodexHome -and -not $v.IsDefault
        if ($v.Email -and $det -and $v.Email -ine $det) { Write-Warn "${tag}: configured for $($v.Email), but Codex there is signed in as $det$planText." }
        elseif ($det -and -not $sharedNonDefault) { Write-Ok "${tag}: Codex signed in as $det$planText." }
        if ($acc -and $acc.PlanActiveUntil -and -not $sharedNonDefault) {
            $expWarn = Get-PlanExpiryWarning $acc.PlanActiveUntil
            if ($expWarn) { Write-Warn "${tag}: Codex $expWarn." }
        }
        if ($acc -and $acc.AccountId -and -not $sharedNonDefault) {
            $aidKey = $acc.AccountId.ToLowerInvariant()
            if (-not $accountOwners.ContainsKey($aidKey)) { $accountOwners[$aidKey] = [Collections.Generic.List[object]]::new() }
            $accountOwners[$aidKey].Add([pscustomobject]@{ Name = $v.Name; UserId = $acc.UserId })
        }
    }
    foreach ($aid in @($accountOwners.Keys | Sort-Object)) {
        $owners = @($accountOwners[$aid])
        if ($owners.Count -gt 1) {
            $names = ($owners | ForEach-Object { "'$($_.Name)'" }) -join ', '
            $distinctUsers = @($owners | Where-Object { $_.UserId } | ForEach-Object { $_.UserId.ToLowerInvariant() } | Select-Object -Unique)
            $kind = if ($distinctUsers.Count -gt 1) { ' (different members of one workspace share the container fork slot on this Windows user)' } else { ' (same workspace, no distinct members identified)' }
            Write-Warn "profiles $names use the same workspace$kind.$(if ($distinctUsers.Count -gt 1) { " $($script:SeatNote)" })"
        }
    }
    foreach ($i in $instances) {
        if (-not @($views | Where-Object { Test-InstanceMatch $i $_ }).Count) {
            Write-Warn "pid $($i.Pid) runs with an unregistered folder: $($i.UserDataDir) (see 'discover')."
            $c = $states[$i.Pid]
            if ($c -and $c.State -eq 'attached') { Write-Warn "pid $($i.Pid) is also attached to a terminal (shared with $(Format-ProcessList $c.Sharing $i.Pid)), and closing it ends that instance." }
            elseif (-not $c -or $c.State -ne 'none') { Write-Warn "pid $($i.Pid): whether it is attached to a terminal could not be read." }
        }
    }

    # This config's shortcuts only; another config's are that config's business.
    foreach ($dir in Get-ShortcutDirs 'Both') {
        if (-not [IO.Directory]::Exists($dir)) { continue }
        foreach ($lnk in Get-ChildItem -LiteralPath $dir -Filter 'ChatGPT (*).lnk' -File) {
            if (-not (Test-ShortcutOwned $lnk.FullName)) { continue }
            $argv = @(Split-CommandLine (New-Object -ComObject WScript.Shell).CreateShortcut($lnk.FullName).Arguments)
            $f = [array]::IndexOf($argv, '-File')
            $target = if ($f -ge 0 -and $f + 1 -lt $argv.Count) { $argv[$f + 1] } else { $null }
            if (-not $target -or -not [IO.File]::Exists($target)) {
                $fails++; Write-Bad "Shortcut $($lnk.Name) points to a missing script ($target); run 'shortcut -All' from the installed copy."
            }
            $l = [array]::IndexOf($argv, 'launch')
            $pn = if ($l -ge 0 -and $l + 1 -lt $argv.Count) { $argv[$l + 1] } else { $null }
            if ($pn -and $pn -ine 'default' -and -not (Find-ProfileKey $Cfg $pn)) {
                Write-Warn "Shortcut $($lnk.Name) launches profile '$pn', which is not in the config. Delete it, or add the profile back."
            }
        }
    }

    Write-Line ''
    Write-Line 'Shared by every profile (flags cannot separate these):' -Color Cyan
    Write-Line '  - codex:// links and https://chatgpt.com App URI links open the default profile; browser OAuth sign-in returns over http://localhost:1455/auth/callback (sign in one profile at a time).'
    Write-Line '  - Chrome native messaging host (codex-chrome-native-host.exe) pairs with one instance at a time.'
    $svc = Get-Service -Name 'CodexSandboxService.OpenAI.Codex' -ErrorAction SilentlyContinue
    Write-Line "  - Windows sandbox uses one LocalSystem service for all profiles$(if ($svc) { " (CodexSandboxService.OpenAI.Codex: $($svc.Status))" })."
    Write-Line '  - Shared user skills (~/.agents/skills) and runtime caches (~/.cache/codex-runtimes, %LOCALAPPDATA%\OpenAI\Codex) are shared across profiles (workspaces are instance-scoped by CODEX_HOME).'
    Write-Line "  - 'Run at startup' and the pinned taskbar icon start the default profile; use 'shortcut PROFILE' for the others."
    if ($fails) { Write-Line ''; Write-Bad "$fails problem(s) found."; $script:ExitCode = 1 } else { Write-Line ''; Write-Ok 'No problems found.' }
}

# Switches a profile between Dot credits (the dot_bridge gateway as its model provider) and Codex
# credits (the built-in provider). dot_bridge 'use' edits config.toml (backed up, idempotent);
# then dots starts the gateway, and a running app is restarted so it reads the new config.
function Invoke-Backend {
    [CmdletBinding(SupportsShouldProcess)]
    param($Cfg)
    $name = Resolve-ProfileName $Cfg $script:Tgt
    $target = if ($script:RestArgs.Count) { [string]$script:RestArgs[0] } else { 'status' }
    $script:RestArgs = @($script:RestArgs | Select-Object -Skip 1)
    Assert-NoExtraArgs
    if (@('dots', 'codex', 'status') -cnotcontains $target) { throw "Expected 'backend PROFILE dots|codex|status', not '$target'." }
    $view = Get-ProfileView $Cfg $name
    if (-not $view.IsDefault -and $view.SharesCodexHome) { throw "'$name' shares ~/.codex with the default profile; switch the default profile instead." }
    if ($target -ceq 'dots' -and -not $view.Gateway) {
        throw "'$name' has no gateway object, so nothing would serve Dot credits. Add one with 'edit' (for example `"gateway`": { `"mode`": `"worker`", `"port`": 18426 }), then run this again."
    }
    $useArgs = @('--codex-home', $view.EffectiveCodexDir, 'use', $target)
    if ($target -ceq 'dots') { $useArgs += @('--port', [string]$view.Gateway['port']) }
    if ($SignedIn -and $OwnToken) { throw 'Choose either -SignedIn or -OwnToken.' }
    if ($SignedIn -and $target -cne 'dots') { throw '-SignedIn applies to dots only.' }
    if ($OwnToken -and $target -cne 'dots') { throw '-OwnToken applies to dots only.' }
    $preview = $DryRun -or $WhatIfPreference
    if (-not $preview -and $target -cne 'status' -and (Get-ObjectProperty $view 'UnmanagedDefault')) {
        throw 'The other profiles file must include the default profile to manage the default profile home.'
    }
    if ($target -cne 'status' -and -not $DryRun) {
        if (-not $PSCmdlet.ShouldProcess($name, "Switch backend to $target") -and -not $WhatIfPreference) { return }
    }
    $configured = $null
    if ($target -cne 'status') { Assert-ConfigUsable $Cfg $name }
    if ($target -ceq 'dots') {
        if ($SignedIn) { $useArgs += '--signed-in' }
        if (-not $preview) { $configured = Invoke-ProfileGateway $view 'configure' }
        if ($view.Gateway['exposeMaxModels'] -eq $false) { $useArgs += '--no-max-models' }
    }
    if ($preview) { $useArgs += '--dry-run' }
    $result = Invoke-DotBridgeJson ($useArgs + '--json') "dot_bridge use $target" 'Check the profile with dot_bridge doctor.'
    if ($target -ceq 'status') {
        $relay = Get-ObjectProperty $result 'usage_passthrough'
        $active = $relay -and (Get-ObjectProperty $relay 'healthy')
        $enabled = $view.Gateway -and $view.Gateway['usagePassthrough'] -eq $true -and $view.Gateway['mode'] -cne 'subagent' -and
            (Get-ObjectProperty (Get-ObjectProperty $result 'backend') 'auth_mode') -ceq 'signed_in'
        $state = if (-not $enabled) { 'off' } elseif ($active) { 'active' } else { 'enabled, unavailable' }
        $result | Add-Member -NotePropertyName usagePassthrough -NotePropertyValue $state
        $maxModels = $view.Gateway -and $view.Gateway['exposeMaxModels'] -ne $false -and
            (Get-ObjectProperty $result.backend 'backend') -ceq 'dots'
        $result | Add-Member -NotePropertyName exposeMaxModels -NotePropertyValue $maxModels
        if ($Json) { $result | ConvertTo-Json -Depth 8; return }
        Write-Ok "'$name': $($result.summary). usagePassthrough $state. exposeMaxModels $maxModels."
        foreach ($i in @($result.issues)) { if ($i) { Write-Warn $i } }
        return
    }
    if ($target -ceq 'dots' -and -not $preview) {
        $current = Invoke-ProfileGateway $view 'status'
        $mismatch = $current -and $current.running -and (Get-ObjectProperty $current 'settings_match') -eq $false
        if (($configured -and $configured.changed) -or $mismatch) {
            $result.changed = $true
            $result | Add-Member -NotePropertyName restart_required -NotePropertyValue $true -Force
            $result | Add-Member -NotePropertyName gateway_changed -NotePropertyValue $true -Force
        }
    }
    if ($Json) { $result | ConvertTo-Json -Depth 8 }
    $verb = if ($preview) { 'Would switch' } elseif ($result.changed) { 'Switched' } else { 'Already on' }
    Write-Ok "$verb '$name': $($result.before) -> $($result.after)."
    if ($preview) { return }
    $running = @(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $view })
    if ($target -ceq 'dots' -and -not $running.Count -and -not $NoRestart) {
        $health = Start-ProfileGateway $view @()
        if ($health) { Write-Ok "Gateway $(Format-GatewayHealth $health)." }
    }
    if ($running.Count -and $result.changed) {
        if ($NoRestart) { Write-Warn "'$name' is running; restart it ('launch $name -Restart') to apply the new backend."; return }
        Write-Note "Restarting '$name' so the app reads the new backend."
        $script:Restart = $true
        Invoke-Launch $Cfg $name
    }
    elseif (-not $running.Count) { Write-Note "'$name' is not running; the next launch uses the new backend." }
}

function Invoke-Validate {
    Assert-NoExtraArgs
    $rr = Read-Config
    if (-not $rr.Exists) { Write-Note "No config at $($script:ConfigFile); defaults apply."; return }
    $check = Test-Config $rr.Config
    foreach ($w in $check.Warnings) { Write-Warn $w }
    if (-not $rr.Strict) { Write-Warn 'The config holds comments or other text that is not strict JSON; a change made by a command refuses until they are taken out.' }
    if ($check.Errors.Count) { foreach ($e in $check.Errors) { Write-Bad $e }; $script:ExitCode = 1; return }
    Write-Ok "Valid: $($rr.Path) ($(@($rr.Config['profiles'].Keys).Count) profile(s))"
}

# Newest first. Callers wrap the result in @(): PowerShell unrolls an array a function
# returns, and one backup would otherwise arrive as a file with no Count.
function Get-ConfigBackups {
    if (-not [IO.Directory]::Exists($script:BackupDir)) { return @() }
    return @(Get-ChildItem -LiteralPath $script:BackupDir -Filter 'cg_profiles.*.json' -File | Sort-Object LastWriteTimeUtc, Name -Descending)
}

function Invoke-Backup {
    Assert-NoExtraArgs
    $path = Get-ConfigTargetPath
    if (-not [IO.File]::Exists($path)) { throw "No config at $path to back up." }
    $dest = Invoke-WithConfigLock { Backup-ConfigFile $path 'manual' }
    Write-Ok "Backed up to $dest"
}

function Invoke-Restore {
    [CmdletBinding(SupportsShouldProcess)]
    param()
    Assert-NoExtraArgs
    $files = @(Get-ConfigBackups)
    if (-not $script:Tgt) {
        if (-not $files.Count) { Write-Note 'No backups yet.'; return }
        $i = 0
        foreach ($f in $files) {
            $i++
            $summary = try { "$(@((ConvertFrom-JsonText (ConvertFrom-ConfigBytes (Read-SharedBytes $f.FullName)) $f.Name)['profiles'].Keys) -join ', ')" } catch { '(unreadable)' }
            Write-Line ('[{0,2}] {1}  {2}' -f $i, $f.Name, $summary)
        }
        Write-Line ''
        Write-Line "Restore one with: $($script:ToolName) restore NUMBER   (the current config is backed up first)"
        return
    }
    $file = if ($script:Tgt -match '^\d+$') {
        $n = [int]$script:Tgt
        if ($n -lt 1 -or $n -gt $files.Count) { throw "No backup number $n (there are $($files.Count))." }
        $files[$n - 1].FullName
    }
    else { Get-FullPath $script:Tgt 'backup file' }
    if (-not [IO.File]::Exists($file)) { throw "No backup at $file." }
    $text = ConvertFrom-ConfigBytes (Read-SharedBytes $file)
    if (-not $PSCmdlet.ShouldProcess($script:ConfigFile, "Restore from $file")) { return }
    # Save-ConfigText is the gate: it refuses an invalid backup, and one of a newer schema.
    Invoke-WithConfigLock {
        $path = Get-ConfigTargetPath
        $h = if ([IO.File]::Exists($path)) { Get-FileSha256 $path } else { $null }
        Save-ConfigText $text $h 'pre-restore'
    }
    Write-Ok "Restored $($script:ConfigFile) from $([IO.Path]::GetFileName($file))."
}

function Open-Editor([string]$File) {
    $cmd = if ($env:VISUAL) { $env:VISUAL } elseif ($env:EDITOR) { $env:EDITOR } elseif (Get-Command code -CommandType Application -ErrorAction SilentlyContinue) { 'code --wait' } else { 'notepad.exe' }
    $argv = @(Split-CommandLine $cmd)
    if (-not $argv.Count) { throw "Could not parse the editor command '$cmd'." }
    $resolved = Get-Command -Name $argv[0] -CommandType Application -ErrorAction Stop | Select-Object -First 1
    if (-not $resolved) { throw "Editor '$($argv[0])' was not found as an application." }
    $exe = $resolved.Source
    if ($exe -match '\.(?:cmd|bat)\z' -and $File -match '[&|<>^%!"]') {
        throw "Refusing to pass '$File' to batch wrapper '$exe' because the path holds cmd.exe metacharacters. Set EDITOR to an .exe editor instead."
    }
    $editorArgs = @($argv | Select-Object -Skip 1) + @($File)
    $sw = [Diagnostics.Stopwatch]::StartNew()
    & $exe @editorArgs
    # An editor that returns at once (notepad on Windows 11 does) has not been edited in yet.
    if ($sw.Elapsed.TotalSeconds -lt 3) { [void](Read-Host "Edit $File in the editor, save it, then press Enter here") }
}

# visudo-style: edit a copy, validate it, and only then swap it in atomically.
function Invoke-Edit {
    [CmdletBinding(SupportsShouldProcess)]
    param()
    Assert-NoExtraArgs
    $path = Get-ConfigTargetPath
    if ($WhatIfPreference) {
        [void]$PSCmdlet.ShouldProcess($path, 'Edit and save config')
        return
    }
    $exists = [IO.File]::Exists($path)
    # One read gives both the text and the hash the save is checked against.
    $origHash = $null
    $orig = ConvertTo-ConfigJson (New-DefaultConfig)
    if ($exists) {
        $bytes = Read-SharedBytes $path
        $origHash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($bytes))
        $orig = ConvertFrom-ConfigBytes $bytes
    }
    [void][IO.Directory]::CreateDirectory($script:DataDir)
    $tmp = [IO.Path]::Combine($script:DataDir, ('edit-{0}-{1}.json' -f (Get-FileStamp), [guid]::NewGuid().ToString('N').Substring(0, 8)))
    $fs = [IO.FileStream]::new($tmp, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try {
        $b = [Text.UTF8Encoding]::new($false).GetBytes($orig)
        $fs.Write($b, 0, $b.Length)
    }
    finally { $fs.Dispose() }
    while ($true) {
        Open-Editor $tmp
        $new = ConvertFrom-ConfigBytes (Read-SharedBytes $tmp)
        if ($exists -and $new -ceq $orig) { Remove-Contained $tmp $script:DataDir; Write-Ok 'No changes.'; return }
        $errs = @()
        try {
            $c = ConvertFrom-JsonText $new 'your edit'
            if ($c -isnot [Collections.IDictionary]) { $errs = @('The top level must be a JSON object.') }
            else { $errs = @((Test-Config (Add-ConfigDefaults $c)).Errors) }
        }
        catch { $errs = @($_.Exception.Message) }
        if (-not $errs.Count) { break }
        foreach ($e in $errs) { Write-Bad $e }
        $ans = Read-Host 'Re-open the editor to fix it? [Y/n]'
        if ($ans -match '^(n|no)$') { Write-Warn "Not saved. Your edit is kept at $tmp"; return }
    }
    if (-not $PSCmdlet.ShouldProcess($path, 'Save edited config')) {
        Remove-Contained $tmp $script:DataDir
        return
    }
    try { Invoke-WithConfigLock { Save-ConfigText $new $origHash 'pre-edit' } }
    catch { throw "$($_.Exception.Message) Your edit is kept at $tmp." }
    Remove-Contained $tmp $script:DataDir
    Write-Ok "Saved $path"
}

#endregion
#region ---------------------------------------------------------------- install

# Copies bytes, not text, so the installed copy hashes the same as its source.
function Copy-FileAtomic([string]$Source, [string]$Dest) {
    $dir = [IO.Path]::GetDirectoryName($Dest)
    [void][IO.Directory]::CreateDirectory($dir)
    $tmp = [IO.Path]::Combine($dir, ('.{0}.{1}.tmp' -f [IO.Path]::GetFileName($Dest), [guid]::NewGuid().ToString('N')))
    try {
        [IO.File]::Copy($Source, $tmp, $false)
        Move-FileOver $tmp $Dest
    }
    finally {
        # The rollback half of this copy: the temporary it created above, nothing else.
        if ([IO.File]::Exists($tmp)) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
    }
    if ((Get-FileSha256 $Dest) -ne (Get-FileSha256 $Source)) { throw "The copy at $Dest does not match $Source." }
}

# PowerShell text for a single-quoted string holding $Text. EscapeSingleQuotedStringContent
# doubles every quote PowerShell reads as one, including the typographic ones; doubling
# the ASCII quote alone left a path with a typographic quote unterminated.
function ConvertTo-SingleQuoted([string]$Text) {
    return "'" + [Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($Text) + "'"
}

function Get-ProfileBlock([string]$ScriptFile, [string]$AliasName) {
    $quotedPath = ConvertTo-SingleQuoted $ScriptFile
    $fn = $AliasName
    # The command list is read from the dispatch table, so a new command completes too.
    $commandList = (@($script:CommandMap.Keys | Sort-Object -Unique -CaseSensitive) | ForEach-Object { ConvertTo-SingleQuoted $_ }) -join ','
    $completer = @(
        '{'
        '    param($commandName, $parameterName, $wordToComplete)'
        '    $ids = [System.Collections.Generic.List[string]]::new()'
        ('    if ($parameterName -eq ''Command'') { foreach ($c in @(' + $commandList + ')) { $ids.Add($c) } }')
        '    try {'
        '        $f = if ($env:CG_PROFILES_CONFIG) { $env:CG_PROFILES_CONFIG } else { Join-Path $HOME ''.cg_profiles.json'' }'
        '        $j = [System.IO.File]::ReadAllText($f) | ConvertFrom-Json -AsHashtable'
        '        $ids.Add(''default'')'
        '        foreach ($n in $j[''profiles''].Keys) {'
        '            if ($n -ne ''default'') { $ids.Add($n) }'
        '            $p = $j[''profiles''][$n]'
        '            foreach ($a in @($p[''aliases''])) { if ($a) { $ids.Add($a) } }'
        '            if ($p[''email'']) { $ids.Add($p[''email'']) }'
        '        }'
        '    }'
        '    catch { $null = $_ }'
        '    $prefix = [System.Management.Automation.WildcardPattern]::Escape($wordToComplete) + ''*'''
        '    $ids | Select-Object -Unique | Where-Object { $_ -like $prefix } | ForEach-Object {'
        '        $ct = if ($_ -match ''^[A-Za-z0-9._@-]+\z'') { $_ } else { "''" + [System.Management.Automation.Language.CodeGeneration]::EscapeSingleQuotedStringContent($_) + "''" }'
        '        [System.Management.Automation.CompletionResult]::new($ct, $_, ''ParameterValue'', $_)'
        '    }'
        '}'
    ) -join [Environment]::NewLine
    return @(
        "# >>> $($script:ToolName) >>>  (managed by `"$($script:ToolName) install -AddToProfile`"; edits inside are replaced)"
        "Set-Alias -Name $fn -Value $quotedPath -Scope Global"
        "Register-ArgumentCompleter -CommandName $fn, $($script:ToolName), $($script:ToolName).ps1 -ParameterName Command -ScriptBlock $completer"
        "Register-ArgumentCompleter -CommandName $fn, $($script:ToolName), $($script:ToolName).ps1 -ParameterName Target -ScriptBlock $completer"
        "# <<< $($script:ToolName) <<<"
    ) -join [Environment]::NewLine
}

function Get-ParseErrorCount([string]$Text) {
    $tokens = $null; $errors = $null
    [void][Management.Automation.Language.Parser]::ParseInput($Text, [ref]$tokens, [ref]$errors)
    return @($errors).Count
}

# The profile runs in every new shell, so a block that does not parse stops the user's
# whole profile loading. The profile is not written when the new text has more parse
# errors than the old; a profile that already had some keeps working as it did.
function Update-PowerShellProfile {
    [CmdletBinding(SupportsShouldProcess)]
    param([string]$ScriptFile, [string]$ProfilePath = $PROFILE.CurrentUserAllHosts, [string]$AliasName = $FunctionName)
    if ($AliasName -notmatch '^[A-Za-z_][A-Za-z0-9_-]{0,63}\z') { throw "'$AliasName' cannot be an alias name: use letters, digits, '_' and '-'." }
    $pf = $ProfilePath
    $pfi = [IO.FileInfo]::new($pf)
    if ($pfi.Exists -and $pfi.LinkTarget) {
        $resolvedTarget = $pfi.ResolveLinkTarget($true)
        if ($resolvedTarget) { $pf = $resolvedTarget.FullName }
    }
    $block = Get-ProfileBlock $ScriptFile $AliasName
    $text = if ([IO.File]::Exists($pf)) { ConvertFrom-ConfigBytes (Read-SharedBytes $pf) } else { '' }
    $marker = [regex]::Escape($script:ToolName)
    $m = [regex]::Match($text, "(?ms)^# >>> $marker >>>.*?^# <<< $marker <<<[^\r\n]*")
    $new = if ($m.Success) { $text.Substring(0, $m.Index) + $block + $text.Substring($m.Index + $m.Length) }
    elseif ($text.Trim()) { $text.TrimEnd() + [Environment]::NewLine + [Environment]::NewLine + $block + [Environment]::NewLine }
    else { $block + [Environment]::NewLine }
    if ($new -ceq $text) { Write-Ok "PowerShell profile already up to date ($pf)."; return }
    if ((Get-ParseErrorCount $new) -gt (Get-ParseErrorCount $text)) { throw "$pf would not parse after the change; it was not changed." }
    if (-not $PSCmdlet.ShouldProcess($pf, "Add '$AliasName' alias and tab completion")) { return }
    if ($text) {
        [void][IO.Directory]::CreateDirectory($script:BackupDir)
        $saved = [IO.Path]::Combine($script:BackupDir, ('powershell-profile.{0}-{1}.ps1' -f (Get-FileStamp), [guid]::NewGuid().ToString('N').Substring(0, 6)))
        [IO.File]::WriteAllBytes($saved, (Read-SharedBytes $pf))
    }
    Write-FileAtomic $pf $new
    Write-Ok "Updated $pf. Open a new terminal, then try: $AliasName list"
}

function Test-DirOnPath([string]$Dir) {
    $all = @([Environment]::GetEnvironmentVariable('Path', 'User'), [Environment]::GetEnvironmentVariable('Path', 'Machine')) -join ';'
    foreach ($d in $all.Split(';')) {
        if (-not $d.Trim()) { continue }
        try { $full = [IO.Path]::GetFullPath([Environment]::ExpandEnvironmentVariables($d.Trim())) }
        catch {
            # A malformed PATH entry names no directory; it cannot be the one asked about.
            $null = $_
            continue
        }
        if (Test-PathEqual $full $Dir) { return $true }
    }
    return $false
}

# Installs into ~/bin by default: the .ps1, which PowerShell runs by name from PATH,
# and a .cmd beside it for cmd.exe and the Run dialog. PATH itself is never edited.
function Assert-InstallPrerequisites($Cfg) {
    $missing = @(
        if (-not $script:BridgeCommand -and -not (Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue) -and
            -not (Test-Path -LiteralPath "$HOME/.local/bin/uv.exe") -and -not (Test-Path -LiteralPath "$HOME/.cargo/bin/uv.exe")) {
            'uv is missing. Run winget install --id astral-sh.uv'
        }
        if (-not (Get-Command codex -CommandType Application -ErrorAction SilentlyContinue) -and
            -not [IO.File]::Exists("$env:LOCALAPPDATA/DotBridge/tools/codex.exe") -and
            -not @(Find-ChatGptAppCandidates $Cfg).Count) {
            'Codex is missing. Install ChatGPT Desktop from Microsoft Store or run npm install -g @openai/codex'
        }
    )
    if ($missing.Count) { throw ($missing -join [Environment]::NewLine) }
}

# The entry point for cmd.exe. 'run' goes through the raw command line, because pwsh -File refuses '--'.
function Get-ShimText([string]$PwshExe) {
    $start = "`"$PwshExe`" -NoLogo -NoProfile -ExecutionPolicy Bypass"
    $tool = "`"%~dp0$($script:ToolName).ps1`""
    $code = '$r=[Environment]::GetCommandLineArgs();$f=$args[0];$w=@($r|Select-Object -Skip ([array]::IndexOf($r,$f)+1));' +
        '$i=[array]::IndexOf($w,''--'');if($i -ge 0){$env:CG_PROFILE_RUN=ConvertTo-Json -Compress -InputObject @($w|Select-Object -Skip ($i+1));' +
        '$w=@($w|Select-Object -First $i)};& ([Environment]::ProcessPath) -NoLogo -NoProfile -ExecutionPolicy Bypass -File $f @w;exit $LASTEXITCODE'
    return @(
        '@echo off'
        'setlocal DisableDelayedExpansion'
        'if /I "%~1"=="run" goto run'
        "$start -File $tool %*"
        'goto end'
        ':run'
        "$start -CommandWithArgs `"$code`" $tool %*"
        ':end'
        'set "_CG_EC=%ERRORLEVEL%"'
        'endlocal & exit /b %_CG_EC%'
        ''
    ) -join "`r`n"
}

function Test-ProfileSignedIn($View) {
    return [IO.File]::Exists((Join-Path $View.EffectiveCodexDir 'auth.json'))
}

function Get-InstallViews($Cfg) {
    if (-not $script:Bound.ContainsKey('InstallProfile')) { return Get-AllProfileViews $Cfg }
    $names = @(Split-ListValue $InstallProfile)
    if (-not $names.Count) { throw 'Specify at least one profile with -Profile.' }
    $selected = @{}
    foreach ($id in $names) {
        $name = Resolve-ProfileName $Cfg $id
        if ($selected.ContainsKey($name)) { continue }
        $selected[$name] = $true
        $view = Get-ProfileView $Cfg $name
        if (-not $view.IsDefault -and $view.SharesCodexHome) { throw "'$name' shares the default home. Select -Profile default." }
        if ($view.UnmanagedDefault) {
            throw 'The other profiles file must include the default profile to manage the default profile home.'
        }
        $view
    }
}

function Get-SignedInInstallViews($Cfg, [object[]]$Views) {
    foreach ($view in $Views) {
        if (-not $view.IsDefault -and $view.SharesCodexHome) { continue }
        if ($view.UnmanagedDefault) { continue }
        if (-not (Test-ProfileSignedIn $view)) {
            Write-Note "Sign in to '$($view.Name)' once. Setup runs on the next cg_profile launch or install."
            continue
        }
        Assert-ConfigUsable $Cfg $view.Name
        $view
    }
}

function Install-BridgeProfiles($Cfg, [object[]]$Profiles = @(Get-SignedInInstallViews $Cfg @(Get-InstallViews $Cfg))) {
    foreach ($view in $Profiles) {
        $running = @(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $view })
        Invoke-ProfileSetup $view -Automatic -Running $running
    }
}

function Invoke-Install {
    [CmdletBinding(SupportsShouldProcess)]
    param()
    Assert-NoExtraArgs
    if ($script:Tgt) { throw 'Use install -Profile NAME to select profiles.' }
    # -WhatIf can suppress read-only pipelines in the launcher. Use explicit dry runs
    # for the bridge and return before copying files or updating shortcuts.
    $DryRun = $DryRun -or $WhatIfPreference
    $WhatIfPreference = $false
    $destDir = if ($Destination) { Get-FullPath $Destination '-Destination' } else { [IO.Path]::Combine($HOME, 'bin') }
    if ($destDir -match '["%]') { throw "Refusing to install into '$destDir': the path contains a double quote or '%', which corrupts the .cmd wrapper." }
    $dest = [IO.Path]::Combine($destDir, "$($script:ToolName).ps1")
    $shim = [IO.Path]::Combine($destDir, "$($script:ToolName).cmd")
    $src = $script:ScriptPath
    if (-not $src) { Stop-CannotRun 'Cannot determine where this script is running from.' }
    $rr = Read-Config
    Assert-InstallPrerequisites $rr.Config
    $views = @(Get-InstallViews $rr.Config)
    $profiles = @(Get-SignedInInstallViews $rr.Config $views)
    if ($DryRun -or $PSCmdlet.ShouldProcess($destDir, 'Install dot_bridge launchers and set up signed-in profiles')) {
        $bridgeArgs = @('install', '--dest', $destDir, '--json')
        # Hand off only the resolved homes and whether setup manages their provider.
        $plan = [ordered]@{}
        foreach ($view in $profiles) { $plan[$view.EffectiveCodexDir] = [bool]$view.Gateway }
        if ($plan.Count) { $bridgeArgs += @('--setup-plan', (ConvertTo-Json -InputObject $plan -Compress)) }
        if ($DryRun) { $bridgeArgs += '--dry-run' }
        $bridge = Invoke-DotBridgeJson $bridgeArgs 'dot_bridge install' 'Check uv and the checkout.'
        foreach ($move in $bridge.checkout_moves) {
            $action = if ($DryRun) { 'Preview: moving' } else { 'Moving' }
            $noun = if ($move.count -eq 1) { 'profile' } else { 'profiles' }
            $targetType = if ($script:BridgeCommand) { 'tool' } else { 'checkout' }
            Write-Warn "$action $($move.count) $noun from checkout $($move.source) to $targetType $($move.destination). Running clients keep the old path until restarted."
        }
        Write-Ok "dot_bridge $($bridge.status)"
        Install-BridgeProfiles $rr.Config $profiles
    }
    if ($DryRun) {
        Write-Note "Preview only: install $dest and $shim and refresh existing shortcuts for selected profiles."
        if ($AddToProfile) { Write-Note "Would add or refresh '$FunctionName' in your PowerShell profile." }
        return
    }
    $pwshExe = Get-StablePwshPath
    if ($pwshExe -match '["%]') { $pwshExe = 'pwsh' }
    $shimText = Get-ShimText $pwshExe
    Invoke-WithConfigLock {
        if (Test-PathEqual $src $dest) { Write-Ok "Running the installed copy ($dest), no change." }
        elseif ([IO.File]::Exists($dest) -and (Get-FileSha256 $dest) -eq (Get-FileSha256 $src)) { Write-Ok "no change, identical: $dest" }
        elseif ($PSCmdlet.ShouldProcess($dest, "Install from $src")) {
            if ([IO.File]::Exists($dest)) { Copy-FileAtomic $dest "$dest.previous" }
            Copy-FileAtomic $src $dest
            Write-Ok "Installed $dest"
        }
        $shimCurrent = if ([IO.File]::Exists($shim)) { [IO.File]::ReadAllText($shim) } else { $null }
        if ($shimCurrent -ceq $shimText) { Write-Ok "no change, identical: $shim" }
        elseif ($PSCmdlet.ShouldProcess($shim, 'Write the cmd.exe entry point')) { Write-FileAtomic $shim $shimText; Write-Ok "Installed $shim" }
    }

    if (Test-DirOnPath $destDir) { Write-Ok "$destDir is on PATH: '$($script:ToolName)' runs from any new PowerShell or cmd window." }
    else { Write-Warn "$destDir is not on your PATH, so '$($script:ToolName)' will not resolve by name. Add it in Settings, or use -AddToProfile." }

    $script:ScriptPath = $dest
    if ($AddToProfile) { Update-PowerShellProfile $dest }
    else { Write-Note "'$($script:ToolName) install -AddToProfile' also adds a '$FunctionName' alias with tab completion to your PowerShell profile." }
    # This config's existing shortcuts are pointed at the installed copy. Shortcuts of
    # another config, and ones this tool did not make, are left alone.
    $owned = @(foreach ($v in $views) {
            $dirs = @(Get-ShortcutDirs 'Both' | Where-Object { Test-ShortcutOwned (Get-ShortcutPath $_ $v.Name) })
            if ($dirs.Count) { [pscustomobject]@{ View = $v; Dirs = $dirs } }
        })
    if ($owned.Count) {
        $app = Find-ChatGptApp $rr.Config
        foreach ($o in $owned) { Set-ProfileShortcut $o.View $app $o.Dirs }
    }
}

#endregion
#region ---------------------------------------------------------------- help & entry point

function Show-Help {
    $n = $script:ToolName
    $lines = @(
        "$n - isolated profiles for the ChatGPT Desktop (Windows, PowerShell 7.5+)"
        ''
        'USAGE'
        "  $n [COMMAND] [PROFILE] [options]"
        "  $n PROFILE [options]                      launch by name, alias or email"
        ''
        foreach ($name in $script:CommandSpec.Keys) {
            $entry = $script:CommandSpec[$name]
            "  $name $($entry[0])  $($entry[1])"
        }
        '  Launch preview hides argument and environment values.'
        '  -NoSetup skips automatic setup on this launch.'
        '  -Profile selects homes for install. -WhatIf previews changes.'
        '  dots: -OwnToken (default) uses the profile gateway with its own token (ChatGPT Desktop auth mode own_token), usage passthrough off, max model entries on.'
        '  -SignedIn uses the app''s own ChatGPT sign-in (ChatGPT Desktop auth mode signed_in). Usage passthrough is independent and off by default.'
        '  For testing only, use gateway.usagePassthrough = true with -SignedIn outside subagent mode. This experimental relay can block Send.'
        '  run and login need no app. From cmd.exe and other programs, call the cg_profile command. pwsh -File does not accept --.'
        '  check asks the service about every profile that has signed in, or about the profiles that you name.'
        '  backend codex sends app turns to its OpenAI model provider (Codex credits). Dot workers started over MCP still spend Dot credits by default. A switch can restart the app.'
        ''
        'COMMON OPTIONS'
        '  -WhatIf, -Confirm    preview or confirm changes     -ConfigPath FILE   use another config file'
        '  -AppExe PATH         skip app discovery             -Json              machine-readable output (list, show, status, path, setup, backend, env, check)'
        ''
        'FILES'
        '  ~/.cg_profiles.json  your profiles: hand-editable, written atomically, validated, locked'
        '  ~/.cg_profiles.d/    state, backups, icons, launch.log   (CG_PROFILES_CONFIG moves both)'
        ''
        'EXIT CODES'
        '  0 it did it, 1 it refused or found a problem, 2 it could not run on this host'
        '  check: 0 every sign-in is valid, 3 sign in again, 4 limit reached, 5 no network, 1 unknown. The first of 3, 1, 5, 4 that applies.'
        '  run: the exit code of the command'
    )
    Write-Display ($lines -join [Environment]::NewLine)
}

function Invoke-Path($Cfg) {
    Assert-NoExtraArgs
    $v = Get-ProfileView $Cfg (Resolve-ProfileName $Cfg $script:Tgt)
    $o = [pscustomobject]@{ Name = $v.Name; UserDataDir = $v.UserDataDir; CodexHomeDir = $v.EffectiveCodexDir }
    if ($Json) { $o | ConvertTo-Json } else { $o }
}

# The host check, a function of its own so the suite can stand in for a non-Windows host.
function Test-HostIsWindows { return [bool]$IsWindows }

function Invoke-Main {
    if (-not (Test-HostIsWindows)) { Stop-CannotRun "$($script:ToolName) runs on Windows only; this host is $([Runtime.InteropServices.RuntimeInformation]::OSDescription)." }
    Initialize-Locations
    # The parameters are typed [string[]]; an empty pipeline result cannot be cast to
    # one when the script runs in-process, so the result is wrapped and cast first.
    # Under -Json a cmdlet's own verbose line would reach stdout ahead of the value;
    # Write-Trace still sends this script's detail to stderr.
    if ($Json) { $VerbosePreference = 'SilentlyContinue' }
    $script:Alias = [string[]]@(Split-ListValue $Alias)
    $script:RemoveAlias = [string[]]@(Split-ListValue $RemoveAlias)
    $script:UnsetEnv = [string[]]@(Split-ListValue $UnsetEnv)
    $script:Include = [string[]]@(Split-ListValue $Include)
    $script:EnvSettings = ConvertTo-EnvSettings $SetEnv
    $script:RestArgs = @($Rest | Where-Object { $null -ne $_ -and $_ -ne '' })
    $cmd = if ($Command) { $Command.Trim() } else { 'list' }
    $verb = $script:CommandMap[$cmd.ToLowerInvariant()]
    if (-not $verb) {
        $verb = 'launch'
        if ($Target) { $script:RestArgs = @($Target) + $script:RestArgs }
        $script:Tgt = $cmd
    }
    if (-not $script:CommandSpec.Contains($verb)) { throw "Missing command specification for $verb" }
    if ($verb -eq 'run') {
        if (-not $script:CommandWords.Count) { $script:CommandWords = @($Rest | Where-Object { $null -ne $_ }) }
        if (-not $script:CommandWords.Count -or -not $script:CommandWords[0]) {
            if ($script:HasCommand) { throw 'Name a command after --. Nothing was started.' }
            $verb = 'launch'
        }
        else { $script:MachineOutput = $true }
    }
    elseif ($script:CommandWords.Count) { throw "Only 'run' takes a command after --." }
    if ($verb -in 'login', 'check') {
        # PowerShell binds these spellings itself only behind pwsh -File, and only some of them.
        $words = @(@($script:Tgt) + $script:RestArgs | Where-Object { $_ })
        if (@($words -match '\A--json\z').Count) { $script:Json = [switch]$true; $script:MachineOutput = $true }
        if ($verb -eq 'login' -and @($words -match '\A--device-auth\z').Count) { $script:DeviceAuth = [switch]$true }
        $words = @($words -notmatch $(if ($verb -eq 'login') { '\A--(json|device-auth)\z' } else { '\A--json\z' }))
        $script:Tgt = $words | Select-Object -First 1
        $script:RestArgs = @($words | Select-Object -Skip 1)
    }
    if ($script:CommandSpec[$verb][0] -notlike '*-Profile *' -and $script:Bound.ContainsKey('InstallProfile')) { throw '-Profile applies to install only.' }
    switch ($verb) {
        'help' { Show-Help; return }
        'version' { Write-Line "$($script:ToolName) $($script:ToolVersion) (config schema $($script:SchemaVersion))"; return }
        'install' { Invoke-Install; return }
        'edit' { Invoke-Edit; return }
        'restore' { Invoke-Restore; return }
        'backup' { Invoke-Backup; return }
        'validate' { Invoke-Validate; return }
        'add' { Invoke-Add; return }
        'set' { Invoke-Set; return }
        'alias' { Invoke-Alias; return }
        'unalias' { Invoke-Unalias; return }
        'rename' { Invoke-Rename; return }
    }
    $rr = Read-Config
    $cfg = $rr.Config
    switch ($verb) {
        'list' { Invoke-List $cfg $rr }
        'show' { Invoke-Show $cfg }
        'remove' { Invoke-Remove $cfg -Force:$Force }
        'status' { Invoke-Status $cfg }
        'stop' { Invoke-Stop $cfg }
        'doctor' { Invoke-Doctor $cfg $rr }
        'seed' { Assert-NoExtraArgs; Invoke-Seed $cfg $script:Tgt $SeedFrom }
        'shortcut' { Invoke-Shortcut $cfg }
        'discover' { Invoke-Discover $cfg }
        'path' { Invoke-Path $cfg }
        'run' { Invoke-Run $cfg }
        'env' { Invoke-Env $cfg }
        'login' { Invoke-Login $cfg }
        'check' { Invoke-Check $cfg }
        'backend' { Invoke-Backend $cfg }
        'setup' {
            Assert-NoExtraArgs
            $name = Resolve-ProfileName $cfg $script:Tgt
            Assert-ConfigUsable $cfg $name
            Invoke-ProfileSetup (Get-ProfileView $cfg $name)
        }
        'launch' {
            Assert-NoExtraArgs
            $name = Resolve-ProfileName $cfg $script:Tgt
            Assert-ConfigUsable $cfg $name
            Invoke-Launch $cfg $name
        }
    }
}

# Dot-sourcing loads the functions without running a command; the tests use that.
if ($MyInvocation.InvocationName -ne '.') {
    try { Invoke-Main }
    catch {
        $msg = $_.Exception.Message
        $line = "$($script:ToolName): $msg"
        if (-not [Console]::IsErrorRedirected -and -not $env:NO_COLOR) { $line = "$([char]27)[31m$line$([char]27)[0m" }
        [Console]::Error.WriteLine($line)
        if ($VerbosePreference -eq 'Continue') { [Console]::Error.WriteLine($_.ScriptStackTrace) }
        if ($script:DataDir -and -not $DryRun) { Write-LaunchLog "error ($Command $($script:Tgt)): $msg" }
        if ($FromShortcut) {
            try { [void](New-Object -ComObject WScript.Shell).Popup($msg, 0, 'ChatGPT/Codex profile launcher', 16) }
            catch {
                # No desktop to show it on; the launch log above already holds the message.
                $null = $_
            }
        }
        if ($script:ExitCode -ne 2) { $script:ExitCode = 1 }
    }
    exit $script:ExitCode
}

#endregion
