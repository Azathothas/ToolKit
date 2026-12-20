# acceptance.ps1 - drive the wsl-toolkit executable against a real machine.
#
# The defect this exists to catch is a green unit suite over a tool that cannot
# do its job. `go test` proves the pure parts; nothing there
# talks to wsl.exe, to a container engine or to a real distribution, and every
# defect this tool has carried was found by running it. This is part (b) of
# docs/methodology/gate.md, written down so it is a command rather than a memory.
#
# WHAT IT REQUIRES: a Windows host with WSL2, PowerShell 7.2 or later, a
# container engine for the base build, and a network for the image pulls. It
# CREATES the base distribution if there is none, and it leaves it registered.
#
# HARD RULE: IT NEVER TOUCHES podman-machine-default OR ANY OTHER DISTRIBUTION.
# Everything it makes is inside the distribution the tool owns, and the last
# case asserts the machine is back where it started.
#
# HARD RULE: THE CASE COUNT IS ASSERTED. A table that stopped early exits 0 over
# a smaller suite, which is the shape a check takes on its way to reporting
# nothing.
#
# Usage:
#   pwsh -NoProfile -File tools/windows/wsl-toolkit/acceptance.ps1 -Binary PATH
#   pwsh -NoProfile -File tools/windows/wsl-toolkit/acceptance.ps1 -Binary PATH -Quick
#   pwsh -NoProfile -File tools/windows/wsl-toolkit/acceptance.ps1 -Binary PATH -Json
#   pwsh -NoProfile -File tools/windows/wsl-toolkit/acceptance.ps1 -Binary PATH -Quick -Instance NAME
#
# -Instance runs every case against that instance's base and state, and leaves
# the default instance alone. WSL_TOOLKIT_INSTANCE selects the same way. With
# WSL_TOOLKIT_HOME also set, nothing the run writes lands in the operator's own
# state directory.
#
# Exit codes: 0 every case passed, 1 a case failed, 2 could not run.
# Read the exit code from this process, unpiped.
#
# ASCII-ONLY ON PURPOSE. docs/conventions/shell.md section 8: a .ps1 holding any
# non-ASCII byte needs a UTF-8 BOM before Windows PowerShell 5.1 decodes it
# correctly. Staying ASCII removes the requirement rather than depending on it.
[CmdletBinding(PositionalBinding = $false)]
param(
    [string]$Binary = '',
    [switch]$Quick,
    [switch]$Json,
    [string]$Instance = ''
)

Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '../../../scripts/common/process-tree.ps1')
$ErrorActionPreference = 'Stop'

# The instance every case runs against, and the base it names. The children
# inherit the selection through the environment, as a caller's would.
if ($Instance) { $env:WSL_TOOLKIT_INSTANCE = $Instance }
$script:Instance = if ($env:WSL_TOOLKIT_INSTANCE) { $env:WSL_TOOLKIT_INSTANCE.Trim() } else { '' }
# The default base is read from the tool below, once the executable is known:
# wsl-toolkit-jobs on a fresh host, and wsl-toolkit where one was built under that
# older name. WSL-167.
$script:BaseName = if ($script:Instance -and $script:Instance -ne 'default') { 'wsl-toolkit-' + $script:Instance } else { '' }

$script:Cases = @()
$script:Failed = 0

function Write-Line { param([string]$Text) if (-not $Json) { Write-Output $Text } }

function Exit-Cannot {
    param([string]$Reason)
    if ($Json) { Write-Output (@{ schema = 'wsl-toolkit-acceptance/1'; ok = $false; reason = $Reason; cases = @() } | ConvertTo-Json -Depth 5 -Compress) }
    else { [Console]::Error.WriteLine("acceptance: $Reason") }
    exit 2
}

# Get-RunnerRefusal is why this PowerShell cannot run the suite, or empty.
#
# ProcessStartInfo.ArgumentList is .NET Core only, and passing a joined string
# instead is the defect this file already met. Refusing is the honest answer.
# WSL-132: Edit-ConfigKey reads JSON with System.Text.Json.Nodes, which .NET 6
# first shipped, so 7.0 and 7.1 threw inside the marker case. They are refused
# here, before any case runs.
function Get-RunnerRefusal {
    param(
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Edition,
        [Parameter(Mandatory = $true)]$Version
    )
    if ($Edition -ne 'Core') {
        return 'this runner needs PowerShell 7.2 or later, because it passes arguments as a list rather than as a joined string'
    }
    if ($Version.Major -lt 7 -or ($Version.Major -eq 7 -and $Version.Minor -lt 2)) {
        return "this runner needs PowerShell 7.2 or later, because it edits JSON with System.Text.Json.Nodes, which .NET 6 first shipped. This is $Version"
    }
    return ''
}

# Every case is a name, an expectation and a scriptblock returning what actually
# happened. The comparison is here so no case can decide for itself whether it
# passed.
#
# -MaxSeconds is A WALL-TIME CEILING and it is part of the verdict. Every case
# has always been timed and nothing ever compared the number to anything, so a
# twelve second wait for a two second deadline read as a pass for as long as the
# deadline existed. TOOL-17. A case that names no ceiling is unbounded, which is
# the old behaviour and is right for one that pulls every catalog image.
function Test-Case {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Expected,
        [Parameter(Mandatory = $true)][scriptblock]$Body,
        [double]$MaxSeconds = 0
    )
    $actual = ''
    # NOTE: not $error. That is an automatic variable, and a local of the same
    # name IS it, because PowerShell ignores case in variable names.
    $caught = ''
    $started = Get-Date
    try { $actual = [string](& $Body) }
    catch { $caught = $_.Exception.Message; $actual = "THREW: $($_.Exception.Message)" }
    $seconds = [math]::Round(((Get-Date) - $started).TotalSeconds, 2)
    $pass = ($actual -eq $Expected)
    $overrun = ($MaxSeconds -gt 0 -and $seconds -gt $MaxSeconds)
    if ($overrun) { $pass = $false }
    $entry = [ordered]@{
        name = $Name; expected = $Expected; actual = $actual
        pass = $pass; seconds = $seconds
    }
    if ($MaxSeconds -gt 0) { $entry['max_seconds'] = $MaxSeconds }
    $script:Cases += $entry
    if ($pass) { Write-Line ("  ok    {0}" -f $Name) }
    else {
        $script:Failed++
        Write-Line ("  FAIL  {0}" -f $Name)
        if ($overrun) {
            Write-Line ("        wall time: {0}s, and this case allows {1}s" -f $seconds, $MaxSeconds)
        }
        if ($actual -ne $Expected) {
            Write-Line ("        expected: {0}" -f $Expected)
            Write-Line ("        actual  : {0}" -f $actual)
        }
        if ($caught) { Write-Line ("        error   : {0}" -f $caught) }
    }
}

# HARD RULE: ProcessStartInfo.ArgumentList, NOT Start-Process -ArgumentList, and
# not a joined string. Start-Process JOINS the list with spaces and applies its
# own quoting, so `-c 'printf "%s" "$(id -u)"'` reached the tool as several
# arguments and the guest answered "usage: printf FORMAT". Four cases here were
# red for that reason and the tool was correct throughout. ArgumentList passes
# each element as one argument and .NET does the escaping.
#
# NOTE: BOTH STREAMS ARE READ BEFORE THE WAIT. Calling WaitForExit first
# deadlocks any child that fills a pipe buffer: the child blocks on write and
# the parent blocks on the wait. docs/conventions/shell.md section 8.
#
# NOTE: THE EXIT CODE IS READ FROM THE PROCESS, NOT THROUGH A PIPE.
function Invoke-Tool {
    param(
        [Parameter(Mandatory = $true)][string[]]$ToolArgs,
        [string]$WorkingDirectory = ''
    )
    $psi = [Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $script:Binary
    foreach ($a in $ToolArgs) { $null = $psi.ArgumentList.Add($a) }
    if ($WorkingDirectory) { $psi.WorkingDirectory = $WorkingDirectory }
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $p = [Diagnostics.Process]::Start($psi)
    $outTask = $p.StandardOutput.ReadToEndAsync()
    $errTask = $p.StandardError.ReadToEndAsync()
    $p.WaitForExit()
    return [pscustomobject]@{ Code = $p.ExitCode; Out = $outTask.Result; Err = $errTask.Result }
}

# -- the four capabilities the thirteen defects needed -----------------------
# TOOL-17. Each of these exists because a shipped defect was unreachable without
# it, and each is named at the entry that measured it.

# Measure-Tool is Invoke-Tool with THE CLOCK AROUND THE PROCESS. A duration the
# tool reports about itself cannot catch a tool that returns late, because both
# numbers come from the same run and the one that lies is the one being read.
# WSL-45: exit 124 after 12 seconds, reported as 4.4.
function Measure-Tool {
    param([Parameter(Mandatory = $true)][string[]]$ToolArgs)
    $started = [Diagnostics.Stopwatch]::StartNew()
    $r = Invoke-Tool $ToolArgs
    $started.Stop()
    return [pscustomobject]@{
        Code = $r.Code; Out = $r.Out; Err = $r.Err
        Seconds = [math]::Round($started.Elapsed.TotalSeconds, 2)
    }
}

# Show-Bytes renders a string so an EXPECTATION CAN BE WRITTEN BYTE FOR BYTE.
# Every case here asks whether output CONTAINS a marker, and a substring test
# cannot see an invented byte: WSL-46's stray newline survived all 39 of them,
# and this repository is what introduced it. The rendering is reversible by eye
# and safe to put in an -Expected string, which a raw control byte is not.
#
# NOTE: it counts CHARACTERS of a .NET string, which for the ASCII this tool
# emits is the byte count. Non-ASCII is rendered as \uXXXX so a case comparing
# it still compares something exact rather than something that looks equal.
# NOTE: if/elseif rather than a switch. PowerShell's switch IS a loop, so
# `break` and `continue` inside one mean something different from what they mean
# inside the foreach around it, and a renderer that silently skipped a branch
# would produce a plausible wrong answer, which is the class this whole file
# exists to catch.
function Show-Bytes {
    param([Parameter(Mandatory = $true)][AllowEmptyString()][string]$Text)
    $sb = [Text.StringBuilder]::new()
    foreach ($ch in $Text.ToCharArray()) {
        $code = [int]$ch
        if ($code -eq 10) { $null = $sb.Append('\n') }
        elseif ($code -eq 13) { $null = $sb.Append('\r') }
        elseif ($code -eq 9) { $null = $sb.Append('\t') }
        elseif ($code -eq 92) { $null = $sb.Append('\\') }
        elseif ($code -ge 32 -and $code -le 126) { $null = $sb.Append($ch) }
        else { $null = $sb.Append(('\u{0:x4}' -f $code)) }
    }
    return ("len={0} [{1}]" -f $Text.Length, $sb.ToString())
}

# Read-ToolJson parses stdout and REFUSES anything that is not exactly one
# object. WSL-46: `base ensure --json` accepts the flag, writes progress to
# stderr, exits 0 and puts nothing on stdout, and every case that took a
# ConvertFrom-Json result and read one field off it passed by never asking.
#
# It throws rather than returning $null, so a case that forgets to check is
# still a red case. A silent $null is how this blind spot survives a second time.
function Read-ToolJson {
    param([Parameter(Mandatory = $true)][AllowEmptyString()][string]$Stdout, [string]$What = 'the command')
    if ($null -eq $Stdout -or $Stdout.Trim() -eq '') {
        throw "$What advertises --json and put nothing on stdout"
    }
    $obj = $null
    try { $obj = $Stdout | ConvertFrom-Json }
    catch { throw "$What put something on stdout that is not JSON: $(Show-Bytes ($Stdout.Substring(0, [math]::Min(200, $Stdout.Length))))" }
    # ConvertFrom-Json turns a stream of two objects into an ARRAY, so a
    # command emitting two documents is caught here rather than reading as one.
    if ($obj -is [Array]) { throw "$What put $($obj.Count) JSON documents on stdout and an answer is one" }
    if ($null -eq $obj) { throw "$What put a JSON null on stdout" }
    return $obj
}

# New-StateHome and Set-StateConfig are the mid-flight mutation capability.
# WSL-44: a detached helper reads its config once at startup and never again, so
# the defect only appears when something changes AFTER the process is up. Every
# case here built its state before the first invocation, so no case could reach
# it. These make "start it, change it underneath, ask again" a three-line case.
function New-StateHome {
    param([Parameter(Mandatory = $true)][string]$Name)
    $dir = Join-Path $script:Scratch $Name
    $null = New-Item -ItemType Directory -Path $dir -Force
    return $dir
}

# NOTE: the parameter is StateHome and not Home. $Home is an automatic variable
# and PowerShell ignores case in variable names, so a parameter called Home IS
# the user's home directory. docs/conventions/forbidden-patterns.md carries the
# same collision in the tool's own source.
function Set-StateConfig {
    param(
        [Parameter(Mandatory = $true)][string]$StateHome,
        [Parameter(Mandatory = $true)][hashtable]$Config,
        [switch]$Exact
    )
    if (-not $Config.ContainsKey('schema')) { $Config['schema'] = 'wsl-toolkit-config/1' }
    $json = $Config | ConvertTo-Json -Depth 8
    $dir = if ($Exact) { $StateHome } else { Get-StateDir -StateHome $StateHome }
    $null = New-Item -ItemType Directory -Path $dir -Force
    # WriteAllText with an explicit UTF8 encoding that carries no BOM.
    # Set-Content would write the host's default, and the tool decodes bytes.
    [IO.File]::WriteAllText((Join-Path $dir 'config.json'), $json, [Text.UTF8Encoding]::new($false))
    return (Join-Path $dir 'config.json')
}

# Get-StateDir is where the tool keeps the state of a home a case passes with
# --home. Under an instance it is that instance's directory beneath the home,
# which is where the tool reads config.json from. -Exact above skips it for a
# case that names its instance directory itself.
function Get-StateDir {
    param([Parameter(Mandatory = $true)][string]$StateHome)
    if ($script:Instance -and $script:Instance -ne 'default') {
        return (Join-Path $StateHome ('instances\' + $script:Instance))
    }
    return $StateHome
}

# Edit-ConfigKey changes ONE KEY of a configuration's text and keeps every other
# key, its value and its place. WSL-132: the marker case wrote an instance's own
# file whole with three keys, and the ensure it then ran read an instance that
# asked for systemd as asking for none. Empty text is a file that does not exist,
# so the answer carries the schema and the one key.
#
# NOTE: JsonNode, NOT ConvertFrom-Json. ConvertFrom-Json turns a string shaped
# like a date into a date and writes it back in another shape.
# NOTE: each branch assigns $doc itself. A JsonObject is enumerable, and an if
# statement's output assigned whole would arrive as its key-value pairs.
function Edit-ConfigKey {
    param(
        [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Text,
        [Parameter(Mandatory = $true)][string]$Section,
        [Parameter(Mandatory = $true)][string]$Key,
        [Parameter(Mandatory = $true)][string]$Value
    )
    $Text = $Text.TrimStart([char]0xFEFF)
    if ($Text.Trim() -eq '') {
        $doc = [Text.Json.Nodes.JsonObject]::new()
        $doc['schema'] = [Text.Json.Nodes.JsonValue]::Create('wsl-toolkit-config/1')
    }
    else { $doc = [Text.Json.Nodes.JsonNode]::Parse($Text) }
    if ($null -eq $doc[$Section]) { $doc[$Section] = [Text.Json.Nodes.JsonObject]::new() }
    $doc[$Section][$Key] = [Text.Json.Nodes.JsonValue]::Create($Value)
    return $doc.ToJsonString([Text.Json.JsonSerializerOptions]@{ WriteIndented = $true })
}

# Restore-ConfigBytes puts a configuration back as the marker case read it: the
# same bytes, or no file where there was none. WSL-132.
#
# NOTE: bytes, NOT text. ReadAllText and WriteAllText decode and encode, so a
# byte order mark or a byte that is not UTF-8 did not come back.
function Restore-ConfigBytes {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [AllowNull()][byte[]]$Saved
    )
    if ($null -ne $Saved) { [IO.File]::WriteAllBytes($Path, $Saved) }
    elseif (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Force }
}

# Test-ConfigBytes is whether the file at Path holds exactly Saved, or is absent
# where Saved is null. WSL-132: the marker case reads its restore back through
# this, so a restore that changed one byte fails the case.
function Test-ConfigBytes {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [AllowNull()][byte[]]$Saved
    )
    $now = $null
    if (Test-Path -LiteralPath $Path) { $now = [IO.File]::ReadAllBytes($Path) }
    if ($null -eq $Saved) { return ($null -eq $now) }
    return (($null -ne $now) -and ([Convert]::ToBase64String($now) -eq [Convert]::ToBase64String($Saved)))
}

# Get-SuiteBase is the base section of the configuration every case runs under,
# for a scratch home to write as its own. WSL-132: a scratch home with no file
# read an instance that asked for systemd as asking for none. Its helper found
# the base unlike that, and a caller that does not own a base is refused the
# re-provision that follows. The name is left out, so a scratch home still names
# its base the way it did with no file.
#
# WSL-132. A RELATIVE GRANT SOURCE IS WRITTEN RESOLVED. The tool anchors one at
# the directory of the file that names it, so a source copied as written named a
# directory beside the scratch home, and its helper was sent grants the base does
# not hold. Each is anchored here at the suite's own file, as the tool anchors it.
function Get-SuiteBase {
    $r = Invoke-Tool @('config', '--json')
    if ($r.Code -ne 0) { throw "config --json exited $($r.Code): $($r.Err)" }
    $report = Read-ToolJson -Stdout $r.Out -What 'config --json'
    $kept = [ordered]@{}
    foreach ($p in $report.base.PSObject.Properties) {
        if ($p.Name -ne 'name') { $kept[$p.Name] = $p.Value }
    }
    if ($kept.Contains('mounts') -and $null -ne $kept['mounts']) {
        $anchor = Split-Path -Parent ([string]$report.path)
        $kept['mounts'] = @(foreach ($m in $kept['mounts']) {
                $source = [string]$m.source
                if (-not [IO.Path]::IsPathFullyQualified($source)) {
                    $m.source = [IO.Path]::GetFullPath($anchor + [IO.Path]::DirectorySeparatorChar + $source)
                }
                $m
            })
    }
    return $kept
}

# A THROW BEFORE THE FIRST CASE IS "COULD NOT RUN", AND THAT IS EXIT 2. Under
# $ErrorActionPreference = 'Stop' an unhandled throw ends the script with 1, which
# reads as a case that failed. The trap turns a throw during setup into a refusal,
# and lets one after setup through unchanged. TOOL-34.
$script:SettingUp = $true
trap {
    if ($script:SettingUp) { Exit-Cannot "setup failed: $_" }
    break
}

# -- setup -------------------------------------------------------------------
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..')).Path
if (-not $Binary) { $Binary = Join-Path $repoRoot '.tmp\wsl-toolkit.exe' }
if (-not (Test-Path -LiteralPath $Binary -PathType Leaf)) {
    Exit-Cannot "no executable at $Binary. Build one: cd tools/windows/wsl-toolkit; go build -o ../../../.tmp/wsl-toolkit.exe ."
}
$script:Binary = (Resolve-Path -LiteralPath $Binary).Path
$refusal = Get-RunnerRefusal -Edition $PSVersionTable.PSEdition -Version $PSVersionTable.PSVersion
if ($refusal) { Exit-Cannot $refusal }
$script:Scratch = Join-Path $repoRoot ('.tmp\acceptance.' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
$null = New-Item -ItemType Directory -Path $script:Scratch -Force
if (-not $script:BaseName) {
    # base status exits 1 over a base that is not registered, and still answers.
    $script:BaseName = (Read-ToolJson -Stdout (Invoke-Tool @('base', 'status', '--json')).Out -What 'base status').name
}

# What this machine had before anything ran. The last case asserts every one of
# them is still there, which is the operator's constraint stated as a reading
# rather than as a promise.
$script:PreExisting = @()
$before = Invoke-Tool @('doctor', '--json', '--fast')
if ($before.Code -eq 0) {
    $d = $before.Out | ConvertFrom-Json
    if ($null -ne $d.wsl -and $null -ne $d.wsl.distros) {
        $script:PreExisting = @($d.wsl.distros | Where-Object { -not $_.owned } | ForEach-Object { $_.name })
    }
}
$script:SettingUp = $false

try {
    Write-Line "acceptance: $script:Binary"
    Write-Line "scratch:    $script:Scratch"
    Write-Line ("untouched:  {0}" -f (($script:PreExisting -join ', ')))
    Write-Line ''

    # -- the tool answers at all ---------------------------------------------
    Test-Case 'the executable text and JSON surfaces report one native version' 'True' {
        $v = Invoke-Tool @('version')
        $j = (Invoke-Tool @('version', '--json')).Out | ConvertFrom-Json
        (($v.Code -eq 0) -and ($v.Out.Trim() -eq $j.version) -and ($j.schema -eq 'wsl-toolkit-version/1')).ToString()
    }

    Test-Case 'the survey runs, creates nothing, and separates installed from callable' 'True' {
        $r = Invoke-Tool @('doctor', '--json', '--fast')
        $d = $r.Out | ConvertFrom-Json
        (($r.Code -eq 0) -and ($d.schema -eq 'agent-doctor/1') -and ($null -ne $d.wsl) -and ($d.wsl.PSObject.Properties.Name -contains 'callable')).ToString()
    }

    # THE COUNT IS WRITTEN ONCE, HERE. The fleet case reads the catalog rather
    # than repeating the number, so adding a row is one edit and removing one is
    # still a failure.
    Test-Case 'the catalog is thirteen fully qualified references' '13'  {
        $r = Invoke-Tool @('images', '--json')
        $d = $r.Out | ConvertFrom-Json
        $bad = @($d.images | Where-Object { $_.ref -notmatch '^[a-z0-9.-]+\.[a-z]{2,}/' -and $_.ref -notmatch '^localhost/' })
        if ($bad.Count -gt 0) { return "unqualified: $($bad[0].ref)" }
        ([string]$d.images.Count)
    }

    # -- the base ------------------------------------------------------------
    Test-Case 'the base is registered and can actually run a container' 'True' {
        $r = Invoke-Tool @('base', 'ensure')
        if ($r.Code -ne 0) { return "ensure exited $($r.Code): $($r.Err)" }
        $s = Invoke-Tool @('base', 'status', '--probe', '--json')
        $d = $s.Out | ConvertFrom-Json
        (($d.registered -eq $true) -and ($d.healthy -eq $true)).ToString()
    }

    Test-Case 'the presets each carry a measurement or say they carry none' 'True' {
        $r = Invoke-Tool @('base', 'presets', '--json')
        $d = $r.Out | ConvertFrom-Json
        $blank = @($d.presets | Where-Object { -not $_.build })
        (($r.Code -eq 0) -and ($blank.Count -eq 0) -and ($d.presets.Count -ge 3)).ToString()
    }

    # -- a job, as the container's default account and as another one ---------
    Test-Case 'a container job runs as the image default and returns its output' 'uid=0' {
        $r = Invoke-Tool @('run', '--image', 'alpine', '-c', 'printf "uid=%s" "$(id -u)"')
        if ($r.Code -ne 0) { return "exited $($r.Code): $($r.Err)" }
        $r.Out.Trim()
    }

    Test-Case 'a container job runs as another account and can still write /out' 'uid=1000 nonroot' {
        $art = Join-Path $script:Scratch 'art-user'
        $r = Invoke-Tool @('run', '--image', 'alpine', '--user', '1000:1000', '--artifacts', $art,
            '-c', 'printf "uid=%s " "$(id -u)"; printf nonroot > /out/who.txt')
        if ($r.Code -ne 0) { return "exited $($r.Code): $($r.Err)" }
        $written = if (Test-Path -LiteralPath (Join-Path $art 'who.txt')) { [IO.File]::ReadAllText((Join-Path $art 'who.txt')) } else { 'NOT WRITTEN' }
        ($r.Out.Trim() + ' ' + $written)
    }

    Test-Case 'a failing command returns its own exit code, not a flattened one' '37' {
        $r = Invoke-Tool @('run', '--image', 'alpine', '-c', 'exit 37')
        ([string]$r.Code)
    }

    Test-Case 'a command past its deadline is killed and reports 124' '124' {
        $r = Invoke-Tool @('run', '--image', 'alpine', '--timeout', '10s', '-c', 'sleep 600')
        ([string]$r.Code)
    }

    # -- the isolation, which is the whole point -----------------------------
    Test-Case 'a container that destroys its workspace leaves the host copy intact' 'True' {
        $ws = Join-Path $script:Scratch 'ws'
        $null = New-Item -ItemType Directory -Path (Join-Path $ws 'sub') -Force
        [IO.File]::WriteAllText((Join-Path $ws 'keep.txt'), 'PRECIOUS')
        [IO.File]::WriteAllText((Join-Path $ws 'sub\nested.txt'), 'NESTED')
        $before = (Get-ChildItem -LiteralPath $ws -Recurse -File | Sort-Object FullName | ForEach-Object { $_.Name }) -join ','
        $r = Invoke-Tool @('run', '--image', 'alpine', '--workspace', $ws,
            '-c', 'rm -rf /work/* /work/.[!.]* 2>/dev/null; ls -A /work | wc -l')
        $after = (Get-ChildItem -LiteralPath $ws -Recurse -File | Sort-Object FullName | ForEach-Object { $_.Name }) -join ','
        $kept = [IO.File]::ReadAllText((Join-Path $ws 'keep.txt'))
        (($r.Code -eq 0) -and ($before -eq $after) -and ($kept -eq 'PRECIOUS') -and ($r.Out.Trim() -eq '0')).ToString()
    }

    # WSL-47, issue 21. The container writes a real file AND a link out of the
    # tree. It used to be converted to an inert escape.link.txt beside exit 0,
    # so a caller could not tell its deliverables were incomplete; the manual
    # promised a refusal the whole time.
    Test-Case 'an artifact link that leaves the tree fails the job' 'True' {
        $art = Join-Path $script:Scratch 'art-hostile'
        $sentinel = Join-Path $script:Scratch 'ESCAPED.txt'
        if (Test-Path -LiteralPath $sentinel) { Remove-Item -LiteralPath $sentinel -Force }
        $r = Invoke-Tool @('run', '--image', 'alpine', '--artifacts', $art, '--json',
            '-c', 'printf ok > /out/fine.txt; ln -s /etc/hostname /out/escape')
        $d = Read-ToolJson -Stdout $r.Out -What 'run --json'
        $escaped = Test-Path -LiteralPath $sentinel
        $isLink = Test-Path -LiteralPath (Join-Path $art 'escape')
        $converted = Test-Path -LiteralPath (Join-Path $art 'escape.link.txt')
        $said = ($d.artifact_error -match 'absolute path')
        # v1.3.0 exited 0 here and wrote escape.link.txt.
        (($r.Code -eq 1) -and $said -and (-not $escaped) -and (-not $isLink) -and (-not $converted) -and
         ($d.effective_exit -eq 1) -and ($d.retained_kind -eq 'guest')).ToString()
    }

    # AND A LINK THAT STAYS INSIDE IS STILL DELIVERED AS A NOTE. A rule that
    # widened to refuse every link would break the case the sidecar exists for,
    # and a case that only drove the refusal would not notice.
    Test-Case 'an artifact link that stays inside the tree is recorded, not refused' 'True' {
        $art = Join-Path $script:Scratch 'art-internal-link'
        $r = Invoke-Tool @('run', '--image', 'alpine', '--artifacts', $art,
            '-c', 'printf real > /out/real.txt; ln -s real.txt /out/alias')
        if ($r.Code -ne 0) { return "the job exited $($r.Code): $($r.Err)" }
        $note = Join-Path $art 'alias.link.txt'
        $recorded = Test-Path -LiteralPath $note
        $isLink = Test-Path -LiteralPath (Join-Path $art 'alias')
        $names = $false
        if ($recorded) { $names = ([IO.File]::ReadAllText($note) -match 'real\.txt') }
        ($recorded -and $names -and (-not $isLink)).ToString()
    }

    Test-Case 'a workspace over its ceiling is refused rather than truncated' 'True' {
        $ws = Join-Path $script:Scratch 'ws-big'
        $null = New-Item -ItemType Directory -Path $ws -Force
        [IO.File]::WriteAllBytes((Join-Path $ws 'big.bin'), (New-Object byte[] 200000))
        $r = Invoke-Tool @('run', '--image', 'alpine', '--workspace', $ws, '--max-bytes', '1024', '-c', 'true')
        (($r.Code -ne 0) -and (($r.Err + $r.Out) -match 'workspace refused')).ToString()
    }

    # WSL-127: a refusal of a command that answers a job's own code is 125.
    Test-Case 'an unqualified image reference is refused by name' 'True' {
        $r = Invoke-Tool @('run', '--image', 'alpine:latest', '-c', 'true')
        (($r.Code -eq 125) -and (($r.Err + $r.Out) -match 'not fully qualified')).ToString()
    }

    Test-Case 'this tool refuses to act on a distribution it does not own' 'True' {
        # The name is passed as the configured base through the environment, so
        # the refusal comes from the guard rather than from a missing flag.
        $home2 = Join-Path $script:Scratch 'home-protected'
        $null = Set-StateConfig -StateHome $home2 -Config @{
            base = @{ name = 'podman-machine-default'; image = 'docker.io/library/alpine:latest'; user = 'toolkit' }
        }
        $r = Invoke-Tool @('--home', $home2, 'base', 'status', '--json')
        (($r.Code -eq 2) -and (($r.Err + $r.Out) -match 'container runtime')).ToString()
    }

    # -- the fleet -----------------------------------------------------------
    if (-not $Quick) {
        Test-Case 'every catalog image runs the same command and returns an artifact' 'True' {
            $art = Join-Path $script:Scratch 'art-all'
            $tr = Join-Path $script:Scratch 'transcripts'
            $catalog = @((Invoke-Tool @('images', '--json')).Out | ConvertFrom-Json | ForEach-Object { $_.images }).Count
            if ($catalog -lt 1) { return 'the catalog could not be read' }
            $r = Invoke-Tool @('matrix', '--images', 'all', '--timeout', '20m', '--artifacts', $art,
                '--transcripts', $tr, '--json', '-c', '. /etc/os-release 2>/dev/null || true; printf "%s" "${ID:-unknown}" > /out/id.txt')
            $d = $r.Out | ConvertFrom-Json
            $withArtifact = @(Get-ChildItem -LiteralPath $art -Directory -ErrorAction SilentlyContinue |
                Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'id.txt') })
            if (($r.Code -ne 0) -or ($d.ran -ne $catalog) -or ($d.failed -ne 0) -or ($d.unreached -ne 0) -or ($withArtifact.Count -ne $catalog)) {
                return "exit $($r.Code), $($d.ran) of $catalog ran, $($d.failed) failed, $($d.unreached) unreached, $($withArtifact.Count) returned an artifact"
            }
            'True'
        }
    }

    Test-Case 'a selector that matches nothing is a refusal rather than an empty run' 'True' {
        $r = Invoke-Tool @('matrix', '--images', 'nosuchimage', '-c', 'true')
        (($r.Code -eq 2) -and (($r.Err + $r.Out) -match 'not a catalog image')).ToString()
    }

    # -- the second permission path ------------------------------------------
    Test-Case 'a job runs through the local helper and its artifacts come back' 'helper-ok' {
        $start = Invoke-Tool @('helper', 'serve', '--detach', '--json')
        if ($start.Code -ne 0) { return "helper would not start: $($start.Err)" }
        try {
            $art = Join-Path $script:Scratch 'art-helper'
            $ws = Join-Path $script:Scratch 'ws-helper'
            $null = New-Item -ItemType Directory -Path $ws -Force
            [IO.File]::WriteAllText((Join-Path $ws 'marker.txt'), 'from-the-host')
            $r = Invoke-Tool @('run', '--via-helper', '--image', 'alpine', '--workspace', $ws,
                '--artifacts', $art, '-c', 'cat /work/marker.txt > /out/echoed.txt; printf helper-ok')
            if ($r.Code -ne 0) { return "the helper job exited $($r.Code): $($r.Err)" }
            $echoed = if (Test-Path -LiteralPath (Join-Path $art 'echoed.txt')) { [IO.File]::ReadAllText((Join-Path $art 'echoed.txt')) } else { 'NOT RETURNED' }
            if ($echoed -ne 'from-the-host') { return "the workspace did not survive the round trip: $echoed" }
            $r.Out.Trim()
        }
        finally { $null = Invoke-Tool @('helper', 'stop') }
    }

    # A FLAG THE SECOND PATH IGNORES IS A JOB THAT RAN AS SOMEBODY ELSE. This
    # case asks both paths the same question and compares their answers, which
    # is the only shape that catches a field dropped between them.
    Test-Case 'both paths agree about which account a job runs as' 'direct=1000 helper=1000' {
        $start = Invoke-Tool @('helper', 'serve', '--detach', '--json')
        if ($start.Code -ne 0) { return "helper would not start: $($start.Err)" }
        try {
            $ask = @('--image', 'alpine', '--user', '1000:1000', '-c', 'printf "%s" "$(id -u)"')
            $direct = Invoke-Tool (@('run') + $ask)
            $viaHelper = Invoke-Tool (@('run', '--via-helper') + $ask)
            if ($direct.Code -ne 0) { return "the direct job exited $($direct.Code): $($direct.Err)" }
            if ($viaHelper.Code -ne 0) { return "the helper job exited $($viaHelper.Code): $($viaHelper.Err)" }
            "direct=$($direct.Out.Trim()) helper=$($viaHelper.Out.Trim())"
        }
        finally { $null = Invoke-Tool @('helper', 'stop') }
    }

    # WSL-142. THE REFUSAL WAS PROVED BY A CASE ALONE. `base doors` mounts, writes and
    # opens sockets in the base, which the restricted helper protocol must never
    # carry, and this meets the refusal from a helper that is really serving.
    Test-Case 'base doors refuses the helper route while a helper serves' 'refused' {
        $start = Invoke-Tool @('helper', 'serve', '--detach', '--json')
        if ($start.Code -ne 0) { return "helper would not start: $($start.Err)" }
        try {
            $r = Invoke-Tool @('base', 'doors', '--via-helper', '--json')
            if ($r.Code -ne 2) { return "base doors --via-helper exited $($r.Code), want 2: $($r.Err)" }
            if ($r.Err -notmatch 'restricted helper protocol does not accept') { return "the refusal does not say why: $($r.Err)" }
            if ($r.Out.Trim() -ne '') { return "a refused probe wrote a report: $(Show-Bytes $r.Out)" }
            'refused'
        }
        finally { $null = Invoke-Tool @('helper', 'stop') }
    }

    # WSL-58. THE SAME QUESTION DOWN BOTH ROUTES, COMPARED. `inspect` was the one
    # report the helper could not serve, so a restricted client got the host half
    # of the answer and not the machine half while its sibling report had the
    # door. Asserting that the helper answers is not enough: it has to answer the
    # SAME thing, which is what a second implementation would quietly stop doing.
    Test-Case 'inspect through the helper names the engine and the container exit' 'True' {
        $start = Invoke-Tool @('helper', 'serve', '--detach', '--json')
        if ($start.Code -ne 0) { return "helper would not start: $($start.Err)" }
        try {
            $r = Invoke-Tool @('run', '--via-helper', '--image', 'alpine', '--json', '-c', 'exit 37')
            $job = Read-ToolJson -Stdout $r.Out -What 'run --via-helper --json'
            if (-not $job.id) { return 'the job carried no id' }

            $viaHelper = Invoke-Tool @('inspect', $job.id, '--via-helper', '--json')
            if ($viaHelper.Code -ne 0) { return "inspect --via-helper exited $($viaHelper.Code): $($viaHelper.Err)" }
            $h = Read-ToolJson -Stdout $viaHelper.Out -What 'inspect --via-helper --json'

            $direct = Invoke-Tool @('inspect', $job.id, '--json')
            if ($direct.Code -ne 0) { return "inspect exited $($direct.Code): $($direct.Err)" }
            $d = Read-ToolJson -Stdout $direct.Out -What 'inspect --json'

            # The machine half is what the helper route could not reach before.
            if (-not $h.engine.reached) { return "the helper route did not reach the engine: $($h.engine.reason)" }
            if (-not $h.engine.version) { return 'the helper route named no engine version' }
            if ($h.engine.version -ne $d.engine.version) {
                return "engine version: helper says $($h.engine.version) and direct says $($d.engine.version)"
            }
            if ($h.job.exit_code -ne 37) { return "the helper route reports last exit $($h.job.exit_code) and the payload exited 37" }
            if ($h.job.exit_code -ne $d.job.exit_code) {
                return "last exit: helper says $($h.job.exit_code) and direct says $($d.job.exit_code)"
            }
            'True'
        }
        finally { $null = Invoke-Tool @('helper', 'stop') }
    }

    # AN UNKNOWN ID IS A REFUSAL ON BOTH ROUTES, WITH THE SAME CODE. A helper
    # that flattened the typed error into a generic refusal would answer exit 2
    # where the direct path answers exit 1, for one question.
    Test-Case 'an unknown id is the same refusal down both routes' 'direct=1 helper=1' {
        $start = Invoke-Tool @('helper', 'serve', '--detach', '--json')
        if ($start.Code -ne 0) { return "helper would not start: $($start.Err)" }
        try {
            $missing = 'ffffffffffffffff'
            $direct = Invoke-Tool @('inspect', $missing)
            $viaHelper = Invoke-Tool @('inspect', $missing, '--via-helper')
            if (($direct.Err + $direct.Out) -notmatch 'no such job') { return "the direct refusal did not name it: $($direct.Err)" }
            if (($viaHelper.Err + $viaHelper.Out) -notmatch 'no such job') { return "the helper refusal did not name it: $($viaHelper.Err)" }
            "direct=$($direct.Code) helper=$($viaHelper.Code)"
        }
        finally { $null = Invoke-Tool @('helper', 'stop') }
    }

    Test-Case 'the helper is gone once it is stopped' 'True' {
        $r = Invoke-Tool @('helper', 'status', '--json')
        $d = $r.Out | ConvertFrom-Json
        (($r.Code -eq 1) -and ($d.listening -eq $false)).ToString()
    }

    # -- throwaway distributions --------------------------------------------
    # WSL-73. The PowerShell product these replace was deleted, so each case
    # below is a capability it had, driven through the executable on a real
    # distribution that this runner imports into its own state directory and
    # removes again. The two case count lines at the end of this file include
    # these cases.
    $script:TwHome = New-StateHome 'throwaway'
    $script:TwOther = New-StateHome 'throwaway-other'
    $script:TwName = 'eph-acc-' + [Guid]::NewGuid().ToString('N').Substring(0, 6)
    $script:TwLogs = New-StateHome 'throwaway-logs'
    $script:CompareBefore = Join-Path $script:TwLogs 'events.jsonl'
    $script:CompareAfter = Join-Path $script:TwLogs 'events-second.jsonl'

    function Invoke-Throwaway {
        param([Parameter(Mandatory = $true)][string[]]$ToolArgs)
        return Invoke-Tool (@('--home', $script:TwHome, 'distro') + $ToolArgs)
    }

    function ConvertTo-B64 {
        param([Parameter(Mandatory = $true)][AllowEmptyString()][string]$Text)
        return [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Text))
    }

    Test-Case 'a throwaway distribution is imported from an image and answers a command in one call' 'True' {
        $r = Invoke-Throwaway @('new', '--image', 'alpine', '--name', $script:TwName, '--json',
            '--command-base64', (ConvertTo-B64 ". /etc/os-release; printf 'id=%s\n' `"`$ID`"`n"))
        $d = Read-ToolJson -Stdout $r.Out -What 'distro new --json'
        if ($r.Code -ne 0) { return "distro new exited $($r.Code): $($r.Err)" }
        (($d.name -eq $script:TwName) -and ($d.command.exit -eq 0) -and ($d.origin.image -eq 'docker.io/library/alpine:latest') -and
         ($r.Err -match 'id=alpine')).ToString()
    }

    # A dry run that passed what the creation refuses described a different run:
    # measured before the preflight existed, both of these exited 0.
    Test-Case 'a dry run refuses what the creation refuses: a tag nothing holds and a name already taken' 'True' {
        $bad = @()
        foreach ($p in @(
                @{ a = @('new', '--dry-run', '--tarball', 'acc-no-such-tag'); want = 'neither a file nor a snapshot tag' },
                @{ a = @('new', '--dry-run', '--image', 'alpine', '--name', $script:TwName); want = 'already registered' })) {
            $r = Invoke-Throwaway $p.a
            if ($r.Code -ne 2 -or $r.Err -notmatch [regex]::Escape($p.want)) { $bad += "$($p.a -join ' '): exit $($r.Code) $($r.Err)" }
        }
        if ($bad.Count -gt 0) { return ($bad -join ' | ') }
        'True'
    }

    # The refusal is read before anybody is asked, so a session with no console
    # is told why rather than asked a question it cannot answer.
    Test-Case 'removing a name nothing holds is refused before any prompt, with the refusal code' 'True' {
        $r = Invoke-Throwaway @('remove', '--name', 'acc-nothing-here')
        (($r.Code -eq 2) -and ($r.Err -match 'is not registered') -and ($r.Err -notmatch '\[y/N\]')).ToString()
    }

    # The defect the framed channel removes: unframed, `cat` ate every line after
    # it and the run exited 0 over commands that never ran.
    Test-Case 'a command that reads stdin cannot eat the rest of its script' 'exit=7 ran=True' {
        $script = Join-Path $script:TwLogs 'stdin-eater.sh'
        $pad = ('# ' + ('x' * 97) + "`n") * 200
        [IO.File]::WriteAllText($script, "cat >/dev/null`n" + $pad + "echo SECOND-LINE-RAN`nexit 7`n", [Text.UTF8Encoding]::new($false))
        $r = Invoke-Throwaway @('run', '--name', $script:TwName, '--script', $script)
        "exit=$($r.Code) ran=$($r.Out -match 'SECOND-LINE-RAN')"
    }

    Test-Case 'base exec frames its command the same way' 'exit=5 ran=True' {
        $script = Join-Path $script:TwLogs 'stdin-eater-base.sh'
        $pad = ('# ' + ('x' * 97) + "`n") * 200
        [IO.File]::WriteAllText($script, "cat >/dev/null`n" + $pad + "echo BASE-SECOND-LINE-RAN`nexit 5`n", [Text.UTF8Encoding]::new($false))
        $r = Invoke-Tool @('base', 'exec', '--script', $script)
        "exit=$($r.Code) ran=$($r.Out -match 'BASE-SECOND-LINE-RAN')"
    }

    Test-Case 'every hazard in a base64 command arrives byte for byte' 'True' {
        $text = 'printf ''%s|%s|%s|%s\n'' "$HOME" "`uname`" "it''s" "a' + "`t" + 'tab"' + "`n"
        $r = Invoke-Throwaway @('run', '--name', $script:TwName, '--command-base64', (ConvertTo-B64 $text))
        (($r.Code -eq 0) -and ($r.Out.Trim() -eq "/root|Linux|it's|a`ttab")).ToString()
    }

    # A value the caller set wins over what --user-env prepares, and the flags
    # apply after the file, the way a shell would apply them.
    Test-Case 'environment comes from the file then the flags, and the caller wins over --user-env' 'True' {
        $pairs = Join-Path $script:TwLogs 'pairs.env'
        [IO.File]::WriteAllText($pairs, "# a comment`r`nFIRST=from-file`r`nTMPDIR=/caller/tmp`r`nADDR=@hostaddress`r`n", [Text.UTF8Encoding]::new($false))
        $addr = (Invoke-Tool @('hostaddress')).Out.Trim()
        $r = Invoke-Throwaway @('run', '--name', $script:TwName, '--env-file', $pairs, '--env', 'FIRST=from-flag', '--user-env',
            '--command-base64', (ConvertTo-B64 "printf '%s %s %s %s\n' `"`$FIRST`" `"`$TMPDIR`" `"`$ADDR`" `"`$XDG_RUNTIME_DIR`"`n"))
        (($r.Code -eq 0) -and ($r.Out.Trim() -eq "from-flag /caller/tmp $addr /tmp/wsl-toolkit-run-0")).ToString()
    }

    Test-Case 'the relay renders, records, redacts and reads its own record back' 'True' {
        $events = $script:CompareBefore
        $text = Join-Path $script:TwLogs 'stream.log'
        $r = Invoke-Throwaway @('run', '--name', $script:TwName, '--log-profile', 'ci', '--event-log', $events, '--stream-log', $text,
            '--redact', 'hunter[0-9]', '--command-base64', (ConvertTo-B64 "echo secret=hunter2 visible`necho to-stderr >&2`nexit 3`n"))
        if ($r.Code -ne 3) { return "exited $($r.Code): $($r.Err)" }
        if (($r.Out + $r.Err + [IO.File]::ReadAllText($text) + [IO.File]::ReadAllText($events)) -match 'hunter2') { return 'a sink carried the secret' }
        if ($r.Out -notmatch '(?m)^\d\d:\d\d:\d\d\.\d{3} \+\d+\.\d{3} out  secret=\*\*\* visible$') { return "stdout: $($r.Out)" }
        if ($r.Err -notmatch 'err  to-stderr' -or $r.Err -notmatch 'note exit 3 is the command') { return "stderr: $($r.Err)" }
        if ([IO.File]::ReadAllText($text) -match [char]27) { return 'the stream log carries an escape sequence' }
        $c = Invoke-Tool @('distro', 'compare', '--before', $events, '--after', $events, '--json')
        $d = Read-ToolJson -Stdout $c.Out -What 'distro compare --json'
        (($d.before.exit_code -eq 3) -and ($d.before.stdout_lines -eq 1) -and ($d.before.stderr_lines -eq 1)).ToString()
    }

    # The case asserts that a silence is reported, not how the ticks fall. WSL-80.
    #
    # WSL-132. THESE TWO SILENCES OUTLAST THE SLOWEST TICK, AND A SPAN IS READ AS
    # ANY NUMBER. A distribution's tick waits on WSL's answer about it, which may
    # spend its whole budget on a loaded machine, so one tick may land late and
    # name a long silence. Ten and three silent seconds, and spans of one digit,
    # held only while that answer was quick. observe_test.go holds each silence
    # to the flush, the escalation, the interval, the poll and the budget.
    Test-Case 'an unterminated line is shown early and a silence is reported with the distribution state' 'True' {
        $r = Invoke-Throwaway @('run', '--name', $script:TwName, '--log-profile', 'ci', '--tick', '1s', '--tick-escalate', '3s',
            '--command-base64', (ConvertTo-B64 "printf 'Password: '`nsleep 25`necho`necho done`n"))
        if ($r.Code -ne 0) { return "exited $($r.Code): $($r.Err)" }
        # The escalation names the silence its tick measured, not its 3s step.
        (($r.Out -match 'out~ Password: ') -and ($r.Err -match 'tick \d+s silent .*\| distro running \| disk') -and
         ($r.Err -match 'after \d+s of silence: ') -and ($r.Err -match 'output resumed after')).ToString()
    }

    Test-Case 'a consumed progress line is carried on the heartbeat and not relayed' 'True' {
        $r = Invoke-Throwaway @('run', '--name', $script:TwName, '--log-profile', 'human', '--progress-prefix', 'WTK', '--tick', '1s',
            '--command-base64', (ConvertTo-B64 "echo WTK 40 unpacking`nsleep 20`necho WTK 100`necho done`n"))
        (($r.Code -eq 0) -and ($r.Out -notmatch 'WTK') -and ($r.Out -match 'out  done') -and
         ($r.Err -match 'progress 40% unpacking \(\d+s ago\)')).ToString()
    }

    Test-Case 'a deadline answers 124 inside its bound and leaves the distribution stopped' 'True' -MaxSeconds 25 {
        $r = Invoke-Throwaway @('run', '--name', $script:TwName, '--timeout', '3s', '--log-profile', 'human', '-c', 'echo started; sleep 60')
        $l = Invoke-Throwaway @('list', '--json')
        $d = Read-ToolJson -Stdout $l.Out -What 'distro list --json'
        $me = @($d.owned | Where-Object { $_.name -eq $script:TwName })
        (($r.Code -eq 124) -and ($r.Err -match 'TIMED OUT after') -and ($me.Count -eq 1) -and (-not $me[0].running)).ToString()
    }

    # An appended event log holds one run per command, and a replay or a
    # comparison that read them as one would measure a run that never happened.
    Test-Case 'a second run appended to a log is a second run to replay and to compare' 'True' {
        $r = Invoke-Throwaway @('run', '--name', $script:TwName, '--event-log', $script:CompareBefore, '-c', 'echo second; exit 0')
        if ($r.Code -ne 0) { return "exited $($r.Code): $($r.Err)" }
        Copy-Item -LiteralPath $script:CompareBefore -Destination $script:CompareAfter
        $p = Invoke-Tool @('distro', 'replay', '--from', $script:CompareBefore, '--color', 'never')
        if ($p.Code -ne 0 -or $p.Err -notmatch '==> run 2 of 2' -or $p.Out -notmatch 'out  second') { return "replay: $($p.Code) $($p.Err)" }
        $c = Invoke-Tool @('distro', 'compare', '--before', $script:CompareBefore, '--before-run', '1', '--after', $script:CompareAfter, '--json')
        $d = Read-ToolJson -Stdout $c.Out -What 'distro compare --json'
        (($d.before.run -eq 1) -and ($d.after.run -eq 2) -and ($d.after.runs -eq 2) -and ($d.delta.exit_code -eq -3)).ToString()
    }

    Test-Case 'a dry run of every mutating distro command changes nothing and repeats no secret' 'True' {
        # NOTE: what this state directory holds, and not the whole report. Another
        # distribution on the machine may start or stop while the case runs.
        # What a dry run could make or remove: which rows exist, and where. NOT
        # whether one is running or how big its disk is, which WSL changes on
        # its own when a distribution idles between the two readings.
        $held = {
            $o = (Invoke-Throwaway @('list', '--json')).Out | ConvertFrom-Json
            @((@($o.owned) + @($o.leftovers) + @($o.snapshots)) | Where-Object { $_ } | ForEach-Object {
                $props = $_.PSObject.Properties.Name
                $n = if ($props -contains 'name') { $_.name } else { '' }
                $p = if ($props -contains 'disk') { $_.disk } elseif ($props -contains 'path') { $_.path } else { '' }
                "$n|$p"
            }) -join ';'
        }
        $before = & $held
        $sink = Join-Path $script:TwLogs 'dry\never.jsonl'
        $plans = @(
            @('new', '--image', 'alpine', '--dry-run', '--json', '--env', 'TOKEN=hunter3', '-c', 'echo hunter3', '--event-log', $sink, '--ephemeral'),
            @('run', '--name', $script:TwName, '--dry-run', '--json', '--env', 'TOKEN=hunter3', '-c', 'echo hunter3'),
            @('remove', '--name', $script:TwName, '--dry-run', '--json'),
            @('snapshot', '--name', $script:TwName, '--tag', 'acc-dry', '--dry-run', '--json'),
            @('enter', '--name', $script:TwName, '--dry-run', '--json')
        )
        foreach ($p in $plans) {
            $r = Invoke-Throwaway $p
            if ($r.Code -ne 0) { return "$($p[0]) --dry-run exited $($r.Code): $($r.Err)" }
            $d = Read-ToolJson -Stdout $r.Out -What "distro $($p[0]) --dry-run --json"
            if (-not $d.dry_run -or $r.Out -match 'hunter3') { return "$($p[0]): the plan is not a dry run, or repeats a secret" }
        }
        $after = & $held
        # NAMES, not a bare False: which half failed decides where to look.
        if ($before -ne $after) { return "what this state directory holds changed: before $before after $after" }
        if (Test-Path -LiteralPath (Split-Path -Parent $sink)) { return "a dry run created $(Split-Path -Parent $sink)" }
        'True'
    }

    Test-Case 'distro run --json puts one document on stdout and the command output on stderr' 'True' {
        $r = Invoke-Throwaway @('run', '--name', $script:TwName, '--json', '-c', 'echo to-stderr-under-json; exit 4')
        $d = Read-ToolJson -Stdout $r.Out -What 'distro run --json'
        (($r.Code -eq 4) -and ($d.schema -eq 'wsl-toolkit-distro-run/1') -and ($d.exit -eq 4) -and ($r.Err -match 'to-stderr-under-json')).ToString()
    }

    Test-Case 'reuse runs in the distribution already built from the same image and says so' 'True' {
        $r = Invoke-Throwaway @('new', '--image', 'alpine', '--reuse', '--json', '-c', 'echo reused-ok')
        $d = Read-ToolJson -Stdout $r.Out -What 'distro new --reuse --json'
        (($r.Code -eq 0) -and $d.reused -and ($d.name -eq $script:TwName) -and ($r.Err -match "reusing $($script:TwName)")).ToString()
    }

    Test-Case 'a snapshot imports again by its tag, and an ephemeral distribution leaves nothing' 'True' {
        $s = Invoke-Throwaway @('snapshot', '--name', $script:TwName, '--tag', 'acc-snap', '--json')
        $snap = Read-ToolJson -Stdout $s.Out -What 'distro snapshot --json'
        if ($s.Code -ne 0 -or -not (Test-Path -LiteralPath $snap.path)) { return "snapshot exited $($s.Code): $($s.Err)" }
        $n = Invoke-Throwaway @('new', '--tarball', 'acc-snap', '--ephemeral', '--json', '-c', 'cat /etc/alpine-release')
        $d = Read-ToolJson -Stdout $n.Out -What 'distro new --tarball --json'
        $l = Read-ToolJson -Stdout (Invoke-Throwaway @('list', '--json')).Out -What 'distro list --json'
        $left = @($l.owned | Where-Object { $_.name -eq $d.name })
        (($n.Code -eq 0) -and $d.removed -and ($d.origin.snapshot -eq 'acc-snap') -and ($left.Count -eq 0)).ToString()
    }

    Test-Case 'a snapshot under a tag already held is refused without --force and replaced with it' 'True' {
        $path = Join-Path (Get-StateDir -StateHome $script:TwHome) 'distros\snapshots\acc-snap.tar'
        $before = (Get-Item -LiteralPath $path).LastWriteTimeUtc
        $r = Invoke-Throwaway @('snapshot', '--name', $script:TwName, '--tag', 'acc-snap')
        if ($r.Code -ne 2 -or $r.Err -notmatch 'already exists') { return "without --force: exit $($r.Code) $($r.Err)" }
        if ((Get-Item -LiteralPath $path).LastWriteTimeUtc -ne $before) { return 'the refused snapshot changed the archive under its tag' }
        $f = Invoke-Throwaway @('snapshot', '--name', $script:TwName, '--tag', 'acc-snap', '--force', '--json')
        $d = Read-ToolJson -Stdout $f.Out -What 'distro snapshot --force --json'
        (($f.Code -eq 0) -and $d.replaced -and ((Get-Item -LiteralPath $path).LastWriteTimeUtc -ne $before)).ToString()
    }

    Test-Case 'a distribution another state directory made is refused by every command that acts on it' 'True' {
        $bad = @()
        foreach ($p in @(@('run', '--name', $script:TwName, '-c', 'true'), @('remove', '--name', $script:TwName, '--yes'),
                         @('snapshot', '--name', $script:TwName, '--tag', 'stolen'), @('remove', '--name', $script:TwName, '--dry-run'))) {
            $r = Invoke-Tool (@('--home', $script:TwOther, 'distro') + $p)
            # WSL-127: distro run answers its command's code, so its refusal is 125.
            $want = if ($p[0] -eq 'run') { 125 } else { 2 }
            if ($r.Code -ne $want -or $r.Err -notmatch 'another run or another tool made it') { $bad += "$($p[0]): $($r.Code) $($r.Err)" }
        }
        if ($bad.Count -gt 0) { return ($bad -join ' | ') }
        'True'
    }

    Test-Case 'distro enter --dry-run --json is the plan of an interactive shell' 'True' {
        $r = Invoke-Throwaway @('enter', '--name', $script:TwName, '--dry-run', '--json')
        $d = Read-ToolJson -Stdout $r.Out -What 'distro enter --dry-run --json'
        $refused = Invoke-Throwaway @('enter', '--name', $script:TwName, '--json')
        # WSL-127: distro enter answers its shell's code, so its refusal is 125.
        (($r.Code -eq 0) -and ($d.action -eq 'enter') -and ($refused.Code -eq 125)).ToString()
    }

    Test-Case 'doctor reports what a throwaway distribution would meet' 'True' {
        $r = Invoke-Tool @('--home', $script:TwHome, 'doctor', '--json', '--fast')
        $d = Read-ToolJson -Stdout $r.Out -What 'doctor --json'
        (($null -ne $d.throwaway) -and ($d.throwaway.owned -eq 1) -and ($d.throwaway.snapshots -eq 1) -and
         ($null -ne $d.throwaway.free_bytes) -and ($d.throwaway.engine_error -eq 'not asked under --fast')).ToString()
    }

    # NOTE: --include-live, because WSL keeps a distribution running for some
    # seconds after its last process. Sparing a running one is a unit case.
    Test-Case 'purge removes the distribution and keeps the snapshot, and the counts return to zero' 'True' {
        $p = Invoke-Throwaway @('purge', '--apply', '--include-live', '--json')
        $plan = Read-ToolJson -Stdout $p.Out -What 'distro purge --apply --json'
        $l = Read-ToolJson -Stdout (Invoke-Throwaway @('list', '--json')).Out -What 'distro list --json'
        (($p.Code -eq 0) -and (@($plan.removed) -contains $script:TwName) -and (@($l.owned).Count -eq 0) -and
         (@($l.snapshots).Count -eq 1)).ToString()
    }

    # -- the eight defects a consumer found in wsl-toolkit-v1.1.0 ------------
    # Each of these fails against v1.1.0 and passes here. They are grouped so a
    # reader can see which issue a red case belongs to.

    # issue 9: two names that are one file on the destination.
    Test-Case 'artifact names that collide on this host are refused, not merged' 'True' {
        $art = Join-Path $script:Scratch 'art-case'
        $r = Invoke-Tool @('run', '--image', 'alpine', '--artifacts', $art,
            '-c', 'printf upper > /out/Result; printf lower > /out/result')
        $said = (($r.Err + $r.Out) -match 'name one file')
        # v1.1.0 exited 0 here and delivered a single five-byte file.
        (($r.Code -ne 0) -and $said).ToString()
    }

    # issue 9: an NTFS alternate data stream is not a file name.
    Test-Case 'an artifact naming an alternate data stream is refused' 'True' {
        $art = Join-Path $script:Scratch 'art-ads'
        $r = Invoke-Tool @('run', '--image', 'alpine', '--artifacts', $art,
            '-c', 'printf hidden > /out/normal.txt:stream')
        $said = (($r.Err + $r.Out) -match 'alternate data stream')
        $empty = -not (Test-Path -LiteralPath (Join-Path $art 'normal.txt'))
        (($r.Code -ne 0) -and $said -and $empty).ToString()
    }

    # issue 8: a transfer that failed is not a job that passed, and its output
    # survives.
    Test-Case 'a job whose artifacts are refused exits nonzero and keeps the guest copy' 'True' {
        $art = Join-Path $script:Scratch 'art-refused'
        $r = Invoke-Tool @('run', '--image', 'alpine', '--artifacts', $art, '--json',
            '-c', 'printf real > /out/good.txt; printf forbidden > /out/NUL.txt')
        $d = $r.Out | ConvertFrom-Json
        $kept = ($null -ne $d.guest_dir) -and ($d.guest_dir -ne '')
        $named = ($null -ne $d.artifact_error) -and ($d.artifact_error -ne '')
        # v1.1.0 exited 0 with artifacts: 0 and then removed the guest copy.
        (($r.Code -eq 1) -and $named -and $kept).ToString()
    }

    # issue 8: the container's own code still wins.
    Test-Case 'a container that failed AND lost its artifacts reports the container code' '37' {
        $art = Join-Path $script:Scratch 'art-both'
        $r = Invoke-Tool @('run', '--image', 'alpine', '--artifacts', $art,
            '-c', 'printf forbidden > /out/NUL.txt; exit 37')
        ([string]$r.Code)
    }

    # issue 14: an image that was never pulled did not run.
    Test-Case 'an image the registry does not have is unreached, not a failed job' 'True' {
        $r = Invoke-Tool @('run', '--json', '--image',
            'docker.io/library/alpine:wsl-toolkit-no-such-tag-20260909', '-c', 'echo must-not-run')
        $d = $r.Out | ConvertFrom-Json
        $ranAnyway = ($r.Out -match 'must-not-run')
        # v1.1.0 answered exit 125 with unreached false. WSL-127: 125 is now this
        # tool's own, and job_started says nothing started.
        (($r.Code -eq 125) -and ($d.unreached -eq $true) -and ($d.job_started -eq $false) -and (-not $ranAnyway)).ToString()
    }

    # issue 14: and a payload that itself exits 125 is NOT unreached. WSL-127:
    # the code is the same, so job_started is what tells the two apart.
    Test-Case 'a payload that exits 125 is a job that ran' 'True' {
        $r = Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'exit 125')
        $d = $r.Out | ConvertFrom-Json
        (($r.Code -eq 125) -and ($d.unreached -eq $false) -and ($d.job_started -eq $true)).ToString()
    }

    # WSL-127: a payload's own 2 is forwarded, and --tool-exit moves only the
    # tool's own code.
    Test-Case 'a payload that exits 2 answers 2, and --tool-exit moves only a refusal' 'True' {
        $two = Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'exit 2')
        $d = $two.Out | ConvertFrom-Json
        $moved = Invoke-Tool @('--tool-exit', '7', 'run', '--image', 'alpine:latest', '-c', 'true')
        (($two.Code -eq 2) -and ($d.job_started -eq $true) -and ($moved.Code -eq 7)).ToString()
    }

    # issue 10: output is complete, and the answer says when its copy is not.
    Test-Case 'output past the capture limit keeps its last byte in the transcript' 'True' {
        $r = Invoke-Tool @('run', '--json', '--image', 'alpine', '--max-output', '4096',
            '-c', 'head -c 20000 /dev/zero | tr "\000" x; printf END-MARKER')
        $d = $r.Out | ConvertFrom-Json
        $cut = ($d.stdout_truncated -eq $true)
        $counted = ($d.stdout_bytes -ge 20010)
        $whole = $false
        if ($null -ne $d.transcript -and $d.transcript -ne '') {
            $log = Join-Path $d.transcript 'stdout.log'
            if (Test-Path -LiteralPath $log) {
                $whole = ([IO.File]::ReadAllText($log)).EndsWith('END-MARKER')
            }
        }
        # v1.1.0 cut at 8 MiB with no field and no transcript.
        (($r.Code -eq 0) -and $cut -and $counted -and $whole).ToString()
    }

    # issue 10: and logs reads it back.
    Test-Case 'logs writes a job transcript back, complete' 'True' {
        $r = Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'printf READ-ME-BACK')
        $d = $r.Out | ConvertFrom-Json
        $l = Invoke-Tool @('logs', $d.id)
        (($l.Code -eq 0) -and ($l.Out -match 'READ-ME-BACK')).ToString()
    }

    # THE CLIENT'S OWN COPY, which the case above does not reach. A job run
    # through the helper has its transcript written by the HELPER, under the
    # helper's state directory, so where the two do not share WSL_TOOLKIT_HOME the
    # result named a path that did not exist on the machine the caller was sitting
    # at. This asks for a job through the helper and reads it back with the CLIENT,
    # which is what a restricted caller actually does.
    Test-Case 'a helper job leaves its transcript on the machine that asked for it' 'True' {
        $start = Invoke-Tool @('helper', 'serve', '--detach', '--json')
        if ($start.Code -ne 0) { return "helper would not start: $($start.Err)" }
        try {
            $r = Invoke-Tool @('run', '--via-helper', '--json', '--image', 'alpine', '-c', 'printf HELPER-TRANSCRIPT')
            if ($r.Code -ne 0) { return "the helper job exited $($r.Code): $($r.Err)" }
            $d = $r.Out | ConvertFrom-Json
            $l = Invoke-Tool @('logs', $d.id)
            (($l.Code -eq 0) -and ($l.Out -match 'HELPER-TRANSCRIPT')).ToString()
        }
        finally { $null = Invoke-Tool @('helper', 'stop') }
    }

    # A FEATURE NOBODY CAN FIND IS ONE THAT WAS NOT SHIPPED. v1.2.0 printed
    # the image label and the exit code and nothing else, so the id `logs` takes
    # could not be typed without first running `logs` bare to go hunting for it.
    Test-Case 'a run says the command that reads its output back' 'True' {
        $r = Invoke-Tool @('run', '--image', 'alpine', '-c', 'printf FIND-ME')
        if ($r.Code -ne 0) { return "the job exited $($r.Code): $($r.Err)" }
        # WSL-116: under a named instance the command names it, so it reaches the
        # same jobs when it is run as printed.
        $prefix = 'wsl-toolkit '
        if ($script:Instance -and $script:Instance -ne 'default') {
            $prefix = 'wsl-toolkit --instance ' + [regex]::Escape($script:Instance) + ' '
        }
        (($r.Err + $r.Out) -match ($prefix + 'logs [0-9a-f]{16}')).ToString()
    }

    # issue 13: the refusals the CLI was not making.
    Test-Case 'a stray word and the options after it are refused, not ignored' 'True' {
        $r = Invoke-Tool @('run', '--image', 'alpine', '-c', 'echo SHOULD-NOT-RUN', 'stray', '--no-such-option')
        $ran = ($r.Out -match 'SHOULD-NOT-RUN')
        $said = (($r.Err + $r.Out) -match 'positional')
        # v1.1.0 printed SHOULD-NOT-RUN and exited 0. WSL-127: a refusal of run is 125.
        (($r.Code -eq 125) -and (-not $ran) -and $said).ToString()
    }

    Test-Case 'an unusable environment name is refused where it was typed' 'True' {
        $r = Invoke-Tool @('run', '--image', 'alpine', '--env', 'BAD-NAME=must-not-drop', '-c', 'env')
        (($r.Code -eq 125) -and (($r.Err + $r.Out) -match 'BAD-NAME')).ToString()
    }

    Test-Case 'a negative timeout is refused rather than meaning unlimited' 'True' {
        $r = Invoke-Tool @('run', '--image', 'alpine', '--timeout', '-1s', '-c', 'echo ran-unbounded')
        $ran = ($r.Out -match 'ran-unbounded')
        (($r.Code -eq 125) -and (-not $ran) -and (($r.Err + $r.Out) -match 'negative')).ToString()
    }

    # issue 11: cleanup does not kill work that is running.
    Test-Case 'gc --apply leaves a job that is running right now alone' 'True' {
        # A real job, started in the background, and a real gc beside it. The
        # wait is on the CONDITION - the container appearing in resources - and
        # never on a duration, because a sleep long enough here is a race there.
        $psi = [Diagnostics.ProcessStartInfo]::new()
        $psi.FileName = $script:Binary
        foreach ($a in @('run', '--image', 'alpine', '--json', '-c', 'echo live-job-started; sleep 45; echo live-job-finished')) {
            $null = $psi.ArgumentList.Add($a)
        }
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $live = [Diagnostics.Process]::Start($psi)
        $liveOut = $live.StandardOutput.ReadToEndAsync()
        $liveErr = $live.StandardError.ReadToEndAsync()
        try {
            $seen = $false
            $deadline = (Get-Date).AddMinutes(3)
            while ((Get-Date) -lt $deadline) {
                $res = Invoke-Tool @('resources', '--json')
                if ($res.Code -eq 0) {
                    $rd = $res.Out | ConvertFrom-Json
                    if ($null -ne $rd.owned.containers -and @($rd.owned.containers).Count -gt 0) { $seen = $true; break }
                }
                if ($live.HasExited) { break }
                Start-Sleep -Milliseconds 500
            }
            if (-not $seen) { return 'the live job never showed a container, so this case proved nothing' }
            $plan = Invoke-Tool @('gc', '--json', '--older-than', '24h')
            $apply = Invoke-Tool @('gc', '--apply', '--json', '--older-than', '24h')
            $live.WaitForExit()
            $out = $liveOut.Result
            $finished = ($out -match 'live-job-finished')
            $pd = $plan.Out | ConvertFrom-Json
            $spared = $false
            if ($null -ne $pd.kept) { $spared = (@($pd.kept) | Where-Object { $_ -match 'in use' }).Count -gt 0 }
            # v1.1.0 killed it: exit 137, no live-job-finished, gc exit 0.
            (($live.ExitCode -eq 0) -and $finished -and ($apply.Code -eq 0) -and $spared).ToString()
        }
        finally {
            if (-not $live.HasExited) { $live.Kill() }
            $null = $liveErr.Result
        }
    }

    # issue 12: the helper releases what it staged.
    # WSL-132: its home asks for the base the suite runs on. Get-SuiteBase says why.
    Test-Case 'a helper job leaves no uploaded workspace or artifact set behind' 'True' {
        $home3 = Join-Path $script:Scratch 'home-helper-life'
        $null = New-Item -ItemType Directory -Path $home3 -Force
        $null = Set-StateConfig -StateHome $home3 -Config @{ base = (Get-SuiteBase) }
        $null = Invoke-Tool @('--home', $home3, 'helper', 'serve', '--detach')
        try {
            $ws = Join-Path $script:Scratch 'ws-life'
            $null = New-Item -ItemType Directory -Path $ws -Force
            [IO.File]::WriteAllText((Join-Path $ws 'input.txt'), 'LIFECYCLE')
            $art = Join-Path $script:Scratch 'art-life'
            $r = Invoke-Tool @('--home', $home3, 'run', '--via-helper', '--image', 'alpine',
                '--workspace', $ws, '--artifacts', $art, '-c', 'cp /work/input.txt /out/result.txt')
            $delivered = $false
            if (Test-Path -LiteralPath (Join-Path $art 'result.txt')) {
                $delivered = ([IO.File]::ReadAllText((Join-Path $art 'result.txt')) -eq 'LIFECYCLE')
            }
            $uploads = @()
            $artifacts = @()
            if (Test-Path -LiteralPath (Join-Path (Get-StateDir -StateHome $home3) 'uploads')) {
                $uploads = @(Get-ChildItem -LiteralPath (Join-Path (Get-StateDir -StateHome $home3) 'uploads') -Directory -ErrorAction SilentlyContinue)
            }
            if (Test-Path -LiteralPath (Join-Path (Get-StateDir -StateHome $home3) 'artifacts')) {
                $artifacts = @(Get-ChildItem -LiteralPath (Join-Path (Get-StateDir -StateHome $home3) 'artifacts') -Directory -ErrorAction SilentlyContinue)
            }
            # v1.1.0 left both behind and gc could not see either.
            (($r.Code -eq 0) -and $delivered -and ($uploads.Count -eq 0) -and ($artifacts.Count -eq 0)).ToString()
        }
        finally {
            $null = Invoke-Tool @('--home', $home3, 'helper', 'stop')
        }
    }

    # issue 7: the route is decided by asking WSL, not by finding wsl.exe.
    Test-Case 'a process that can reach wsl.exe keeps the direct route' 'True' {
        # The positive half of the routing rule, which is the half a machine
        # with working WSL can prove. The denial half needs a restricted
        # process and is covered by TestRouting in the Go suite.
        $r = Invoke-Tool @('run', '--image', 'alpine', '-c', 'true')
        $usedHelper = (($r.Err + $r.Out) -match 'using the helper')
        (($r.Code -eq 0) -and (-not $usedHelper)).ToString()
    }

    # -- the four capabilities, each proving a defect the suite could not see -
    # TOOL-17. A capability that cannot reproduce a known defect is not a
    # capability, so each of these was written against the binary that HAS the
    # defect and watched to fail before the fix existed. The entry carries that
    # output.

    # WSL-46, issue 22. Every surface that advertises --json, asked the same
    # question by one assertion rather than by fifteen cases. The old shape read
    # one field off a ConvertFrom-Json result, so a command that printed NOTHING
    # passed by never being asked.
    Test-Case 'every surface that advertises --json puts exactly one object on stdout' 'True' {
        # Each row is a name and the arguments. Read-only where it can be:
        # `base ensure` is here because it is idempotent and the base is already
        # up by this point, and `gc` without --apply only plans. `wait` and
        # `stop` are asked about a job that has ended, which changes nothing.
        $ended = Read-ToolJson -Stdout (Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'true')).Out -What 'run --json'
        $surfaces = @(
            @{ n = 'version';       a = @('version', '--json') }
            @{ n = 'doctor';        a = @('doctor', '--json', '--fast') }
            @{ n = 'images';        a = @('images', '--json') }
            @{ n = 'config';        a = @('config', '--json') }
            @{ n = 'base status';   a = @('base', 'status', '--json') }
            @{ n = 'base presets';  a = @('base', 'presets', '--json') }
            @{ n = 'base doors';    a = @('base', 'doors', '--json') }
            @{ n = 'shipped list';  a = @('shipped', 'list', '--json') }
            @{ n = 'base attach';   a = @('base', 'attach', '--json') }
            @{ n = 'base ensure';   a = @('base', 'ensure', '--json') }
            @{ n = 'resources';     a = @('resources', '--json') }
            @{ n = 'gc';            a = @('gc', '--json') }
            @{ n = 'logs';          a = @('logs', '--json') }
            @{ n = 'helper status'; a = @('helper', 'status', '--json') }
            @{ n = 'run';           a = @('run', '--json', '--image', 'alpine', '-c', 'true') }
            @{ n = 'inspect';       a = @('inspect', '--json') }
            @{ n = 'bsd status';    a = @('bsd', 'status', '--json') }
            @{ n = 'distro list';   a = @('distro', 'list', '--json') }
            @{ n = 'distro purge';  a = @('distro', 'purge', '--json') }
            @{ n = 'distro compare'; a = @('distro', 'compare', '--before', $script:CompareBefore, '--after', $script:CompareAfter, '--json') }
            @{ n = 'hostaddress';   a = @('hostaddress', '--json') }
            @{ n = 'wait';          a = @('wait', $ended.id, '--json') }
            @{ n = 'stop';          a = @('stop', $ended.id, '--json') }
            @{ n = 'base exec';     a = @('base', 'exec', '--detach', '--json', '-c', 'true') }
        )
        $bad = @()
        foreach ($s in $surfaces) {
            $r = Invoke-Tool $s.a
            try { $null = Read-ToolJson -Stdout $r.Out -What $s.n }
            catch { $bad += ("{0}: {1}" -f $s.n, $_.Exception.Message) }
        }
        if ($bad.Count -gt 0) { return ($bad -join ' | ') }
        'True'
    }

    # WSL-46, issue 23. THE BYTE THIS REPOSITORY INVENTED. The container wrapper
    # prints its completion token as printf '\n%s\n' and the stripper writes the
    # leading newline back, so a payload that writes no stderr is reported as
    # having written one byte. Every case above asks whether output CONTAINS
    # something, and none of them can see an extra byte.
    Test-Case 'a payload that writes no error output is reported as writing none' 'stderr=len=0 [] bytes=0' {
        $r = Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'true')
        $d = Read-ToolJson -Stdout $r.Out -What 'run --json'
        $stderr = ''
        if ($d.PSObject.Properties.Name -contains 'stderr') { $stderr = [string]$d.stderr }
        ("stderr={0} bytes={1}" -f (Show-Bytes $stderr), $d.stderr_bytes)
    }

    # WSL-45, issue 20. A DEADLINE THAT DOES NOT BOUND WAITING IS NOT A DEADLINE.
    # Measured on this machine on 2026-09-10 against the binary that has the
    # defect: a 2s deadline over sleep 8 returned after 10.6s, over sleep 20
    # after 16.0s and over sleep 30 after 15.8s, each reporting about 4.4s.
    # The ceiling is the deadline plus the grace the manual states, and the
    # clock is around the process because the number inside it is the one that
    # was wrong.
    Test-Case 'a deadline bounds the caller and the reported duration is the one it waited' 'True' -MaxSeconds 10 {
        $m = Measure-Tool @('run', '--json', '--image', 'alpine', '--timeout', '2s', '-c', 'sleep 60')
        $d = Read-ToolJson -Stdout $m.Out -What 'run --json'
        $reported = [math]::Round($d.duration_ns / 1e9, 2)
        if ($m.Code -ne 124) { return "exited $($m.Code) rather than 124" }
        # The two clocks must agree to within a second. A duration measured from
        # a different clock than the caller's is two numbers that disagree,
        # which is worse than one that is approximate.
        if ([math]::Abs($reported - $m.Seconds) -gt 1.0) {
            return ("it waited {0}s and reported {1}s" -f $m.Seconds, $reported)
        }
        'True'
    }

    # WSL-44, issue 17. A HELPER FREEZES ITS CONFIG AT STARTUP. Nothing here has
    # ever changed state a running process had already read: every case builds,
    # acts and asserts. This one starts a helper against a catalog, replaces the
    # catalog underneath it, and asks the helper to resolve an id only the new
    # one has.
    #
    # WSL-132: the new file asks for the base the suite runs on, because a request
    # carries its client's file. Get-SuiteBase says why.
    Test-Case 'a helper resolves a catalog id against the config as it is now' 'True' {
        $h = New-StateHome 'home-midflight'
        $null = Invoke-Tool @('--home', $h, 'helper', 'serve', '--detach')
        try {
            $null = Set-StateConfig -StateHome $h -Config @{
                base   = (Get-SuiteBase)
                images = @(
                    @{ id = 'midflight'; ref = 'docker.io/library/alpine:latest'
                       libc = 'musl'; family = 'apk'; kind = 'musl' }
                )
            }
            # The CLIENT resolves this against the file just written, so it is a
            # valid selection; the helper resolves the id it is sent against the
            # catalog it read at startup, which has no such row.
            $r = Invoke-Tool @('--home', $h, 'matrix', '--via-helper', '--json',
                '--images', 'midflight', '--timeout', '2m', '-c', 'printf MIDFLIGHT')
            if ($r.Code -ne 0) {
                $why = @(($r.Err + $r.Out).Split("`n") | Where-Object { $_.Trim() -ne '' })
                $last = if ($why.Count -gt 0) { $why[-1].Trim() } else { 'it said nothing' }
                return "the fleet exited $($r.Code): $last"
            }
            $d = Read-ToolJson -Stdout $r.Out -What 'matrix --json'
            (($d.ran -eq 1) -and ($d.failed -eq 0) -and ($d.unreached -eq 0)).ToString()
        }
        finally { $null = Invoke-Tool @('--home', $h, 'helper', 'stop') }
    }

    # WSL-47, issue 26. A Windows junction pointing outside a workspace was
    # skipped by the walker and the job exited 0 having never seen it, so a
    # build ran against a tree missing something and reported on it as the real
    # one. It is COUNTED and NAMED rather than refused: a junction somewhere in
    # a large tree is a normal thing to have.
    Test-Case 'a junction in a workspace is left out, counted and named' 'True' {
        $ws = Join-Path $script:Scratch 'ws-junction'
        $outside = Join-Path $script:Scratch 'outside-target'
        $null = New-Item -ItemType Directory -Path $ws -Force
        $null = New-Item -ItemType Directory -Path $outside -Force
        [IO.File]::WriteAllText((Join-Path $outside 'secret.txt'), 'ELSEWHERE')
        [IO.File]::WriteAllText((Join-Path $ws 'real.txt'), 'CARRIED')
        # mklink /J needs no privilege, unlike a symlink, which is why the
        # reporter could make one and could not make the other.
        $mk = Start-Process -FilePath $env:ComSpec -ArgumentList @('/d', '/s', '/c',
            ('mklink /J "{0}" "{1}"' -f (Join-Path $ws 'link'), $outside)) `
            -Wait -PassThru -WindowStyle Hidden
        if ($mk.ExitCode -ne 0) { return 'this host would not create a junction, so this case proved nothing' }
        $r = Invoke-Tool @('run', '--json', '--image', 'alpine', '--workspace', $ws,
            '-c', 'ls -A /work | while read -r n; do printf "[%s]" "$n"; done')
        if ($r.Code -ne 0) { return "the job exited $($r.Code): $($r.Err)" }
        $d = Read-ToolJson -Stdout $r.Out -What 'run --json'
        $named = $false
        if ($d.PSObject.Properties.Name -contains 'workspace_omission') {
            $named = (@($d.workspace_omission | Where-Object { $_.path -eq 'link' }).Count -eq 1)
        }
        $carried = ($d.stdout -match 'real\.txt')
        $didNotTravel = ($d.stdout -notmatch 'link')
        # v1.3.0 answered omitted 0 and said nothing at all.
        (($d.workspace_omitted -eq 1) -and $named -and $carried -and $didNotTravel).ToString()
    }

    # -- what this tool owns, and how it proves it ---------------------------
    # WSL-42, issues 16 and 18. WSL-43 and WSL-51 are the same ruling read from
    # the other two sides.

    # issue 16: base.name was editable and the guard compared it against itself.
    Test-Case 'a configured name outside the prefix is refused by name' 'True' {
        $h = New-StateHome 'home-foreign'
        $null = Set-StateConfig -StateHome $h -Config @{
            base = @{ name = 'my-distro'; image = 'docker.io/library/alpine:latest'; user = 'toolkit' }
        }
        $r = Invoke-Tool @('--home', $h, 'base', 'status', '--json')
        # v1.3.0 accepted this, would have CREATED it on `base ensure`, and
        # would have unregistered it on `base remove --yes`.
        (($r.Code -eq 2) -and (($r.Err + $r.Out) -match 'base\.name')).ToString()
    }

    # WSL-43: and an instance name INSIDE the prefix is accepted, which is the
    # half the reporter did not ask for and a fixed single name would forbid.
    Test-Case 'an instance name inside the prefix is accepted' 'True' {
        $h = New-StateHome 'home-instance-name'
        # WSL-74: the name belongs to the instance that owns it, so its file is
        # that instance's own and the instance is selected.
        $instanceHome = Join-Path $h 'instances\two'
        $null = New-Item -ItemType Directory -Path $instanceHome -Force
        $null = Set-StateConfig -StateHome $instanceHome -Exact -Config @{
            base = @{ name = 'wsl-toolkit-two'; image = 'docker.io/library/alpine:latest'; user = 'toolkit' }
        }
        $r = Invoke-Tool @('--home', $h, '--instance', 'two', 'base', 'status', '--json')
        $d = Read-ToolJson -Stdout $r.Out -What 'base status --json'
        # Not registered, which is correct: nothing built it. What matters is
        # that the NAME was not refused.
        (($d.name -eq 'wsl-toolkit-two') -and ($d.registered -eq $false)).ToString()
    }

    # WSL-74: an instance is a distribution and a state directory together, so a
    # file naming another instance's distribution is refused in both directions
    # and one naming the selected instance's own loads.
    Test-Case 'a configuration naming another instance distribution is refused both ways' 'True' {
        $h = New-StateHome 'home-instance-mismatch'
        $dir = Join-Path $script:Scratch 'cfg-instance-mismatch'
        $null = New-Item -ItemType Directory -Path $dir -Force
        $file = Join-Path $dir 'wsl-toolkit.json'
        $noBom = [Text.UTF8Encoding]::new($false)
        [IO.File]::WriteAllText($file, '{"schema":"wsl-toolkit-config/1","base":{"name":"wsl-toolkit"}}', $noBom)
        $selected = Invoke-Tool -ToolArgs @('--home', $h, '--instance', 'two', 'config', '--json') -WorkingDirectory $dir
        $selectedSaid = ($selected.Err.Contains($file) -and $selected.Err.Contains('"wsl-toolkit"') -and
            $selected.Err.Contains('"wsl-toolkit-two"'))
        [IO.File]::WriteAllText($file, '{"schema":"wsl-toolkit-config/1","base":{"name":"wsl-toolkit-two"}}', $noBom)
        $unselected = Invoke-Tool -ToolArgs @('--home', $h, 'config', '--json') -WorkingDirectory $dir
        $unselectedSaid = $unselected.Err.Contains('pass --instance two')
        $agrees = Invoke-Tool -ToolArgs @('--home', $h, '--instance', 'two', 'config', '--json') -WorkingDirectory $dir
        (($selected.Code -eq 2) -and $selectedSaid -and ($unselected.Code -eq 2) -and $unselectedSaid -and
            ($agrees.Code -eq 0)).ToString()
    }

    # issue 18: a health probe identifies the ENGINE and not the rootfs, so
    # `ensure` relabelled an Arch base as Alpine because an Alpine CONTAINER ran.
    #
    # WSL-132. ONE KEY CHANGES, AND THE FILE COMES BACK BYTE FOR BYTE. This wrote
    # the configuration whole with three keys, so the ensure below read an instance
    # that asked for systemd as asking for none, and took it away. Every other key
    # keeps its value now. The bytes are restored whether the case passes, fails or
    # throws, and the restore is read back as part of the verdict.
    Test-Case 'the guest own marker decides what the base was built from' 'True' {
        $probe = Invoke-Tool @('base', 'status', '--probe', '--json')
        $before = Read-ToolJson -Stdout $probe.Out -What 'base status --probe --json'
        if (-not $before.identity) { return 'the base carries no identity marker' }
        $real = [string]$before.identity.image
        $cfgPath = (Invoke-Tool @('config')).Out.Trim()
        # NOTE: assigned, not taken from an if statement, which would unroll the
        # bytes and read an empty file as no file.
        $saved = $null
        if (Test-Path -LiteralPath $cfgPath) { $saved = [IO.File]::ReadAllBytes($cfgPath) }
        $verdict = & {
            try {
                # Change the CONFIGURED image without rebuilding anything.
                $lie = if ($real -match 'alpine') { 'ghcr.io/pkgforge-dev/archlinux:latest' } else { 'docker.io/library/alpine:latest' }
                $text = if ($null -ne $saved) { [Text.UTF8Encoding]::new($false).GetString($saved) } else { '' }
                $null = New-Item -ItemType Directory -Path (Split-Path -Parent $cfgPath) -Force
                [IO.File]::WriteAllText($cfgPath, (Edit-ConfigKey -Text $text -Section 'base' -Key 'image' -Value $lie),
                    [Text.UTF8Encoding]::new($false))
                $e = Invoke-Tool @('base', 'ensure')
                # EXIT 1, AND THAT IS THE POINT. `ensure` was asked to bring the
                # machine to the state the configuration describes and it could not,
                # short of a rebuild it must not perform on its own. 1 means "it ran
                # and it disagreed". v1.3.0 exited 0 here, because relabelling the
                # record was what made the disagreement disappear.
                if ($e.Code -ne 1) { return "base ensure exited $($e.Code) rather than 1 over a drifted base" }
                $after = Read-ToolJson -Stdout (Invoke-Tool @('base', 'status', '--probe', '--json')).Out -What 'base status --probe --json'
                $said = (($e.Err + $e.Out) -match 'was built from')
                $rebuild = (($e.Err + $e.Out) -match 'base recreate')
                # v1.3.0 rewrote the record to $lie here and reported no drift.
                (($after.identity.image -eq $real) -and ($after.built_from -eq $real) -and $said -and $rebuild).ToString()
            }
            finally { Restore-ConfigBytes -Path $cfgPath -Saved $saved }
        }
        $restored = Test-ConfigBytes -Path $cfgPath -Saved $saved
        if (-not $restored) { return "the configuration at $cfgPath was not restored byte for byte" }
        $verdict
    }

    # WSL-51: the nearest configuration wins WHOLE, and `config` says which file
    # it resolved and everything it looked at on the way.
    #
    # WSL-132. A NAMED INSTANCE'S OWN FILE OUTRANKS THE WORKING DIRECTORY, so under
    # an instance that has one this case read that file and failed. An empty home
    # holds no file for the instance, so the search reaches the ones written here.
    Test-Case 'the nearer configuration wins whole and config names the order' 'True' {
        $outer = Join-Path $script:Scratch 'cfg-outer'
        $inner = Join-Path $outer 'inner'
        $null = New-Item -ItemType Directory -Path $inner -Force
        $empty = New-StateHome 'home-search-order'
        $write = {
            param($dir, $image)
            [IO.File]::WriteAllText((Join-Path $dir 'wsl-toolkit.json'), (@{
                schema = 'wsl-toolkit-config/1'
                base   = @{ name = $script:BaseName; image = $image; user = 'toolkit' }
            } | ConvertTo-Json -Depth 6), [Text.UTF8Encoding]::new($false))
        }
        & $write $outer 'docker.io/library/debian:latest'
        & $write $inner 'docker.io/library/alpine:latest'
        $psi = [Diagnostics.ProcessStartInfo]::new()
        $psi.FileName = $script:Binary
        foreach ($a in @('--home', $empty, 'config', '--json')) { $null = $psi.ArgumentList.Add($a) }
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.WorkingDirectory = $inner
        $p = [Diagnostics.Process]::Start($psi)
        $o = $p.StandardOutput.ReadToEndAsync(); $e = $p.StandardError.ReadToEndAsync()
        $p.WaitForExit()
        $null = $e.Result
        $d = Read-ToolJson -Stdout $o.Result -What 'config --json'
        $nearest = ($d.base.image -eq 'docker.io/library/alpine:latest')
        $named = ($d.path -eq (Join-Path $inner 'wsl-toolkit.json'))
        # Among the project files the nearest comes first. A named instance's own
        # config.json comes before all of them, so it is not counted here.
        $projectFiles = @($d.searched | Where-Object { $_ -like '*wsl-toolkit.json' })
        $ordered = ($projectFiles.Count -gt 0 -and $projectFiles[0] -eq (Join-Path $inner 'wsl-toolkit.json'))
        (($p.ExitCode -eq 0) -and $nearest -and $named -and $ordered).ToString()
    }

    # WSL-51: a spelling this tool does not read is REFUSED rather than skipped.
    # WSL-132: from an empty home, for the reason the case above gives.
    Test-Case 'a configuration this tool does not read is refused by name' 'True' {
        $dir = Join-Path $script:Scratch 'cfg-toml'
        $null = New-Item -ItemType Directory -Path $dir -Force
        $bare = New-StateHome 'home-refused-spelling'
        [IO.File]::WriteAllText((Join-Path $dir 'wsl-toolkit.toml'), "[base]`nname = '$($script:BaseName)'`n")
        $psi = [Diagnostics.ProcessStartInfo]::new()
        $psi.FileName = $script:Binary
        foreach ($a in @('--home', $bare, 'config', '--json')) { $null = $psi.ArgumentList.Add($a) }
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.WorkingDirectory = $dir
        $p = [Diagnostics.Process]::Start($psi)
        $o = $p.StandardOutput.ReadToEndAsync(); $e = $p.StandardError.ReadToEndAsync()
        $p.WaitForExit()
        $said = (($e.Result + $o.Result) -match 'wsl-toolkit\.toml')
        (($p.ExitCode -eq 2) -and $said).ToString()
    }

    # WSL-43: TWO INSTANCES, BUILT IN ONE RUN. It is behind -Quick because it
    # builds a second distribution, which is minutes of pulling and importing.
    if (-not $Quick) {
        Test-Case 'two instances share no distribution, state, transcript or artifact' 'True' {
            $art = Join-Path $script:Scratch 'art-instances'
            try {
                $e = Invoke-Tool @('--instance', 'acc', 'base', 'ensure')
                if ($e.Code -ne 0) { return "the second instance would not build: $($e.Err)" }

                # Each runs a job that writes its own instance name.
                $one = Invoke-Tool @('run', '--json', '--image', 'alpine', '--artifacts', (Join-Path $art 'default'),
                    '-c', 'printf default > /out/who.txt; printf default')
                $two = Invoke-Tool @('--instance', 'acc', 'run', '--json', '--image', 'alpine', '--artifacts', (Join-Path $art 'acc'),
                    '-c', 'printf acc > /out/who.txt; printf acc')
                if ($one.Code -ne 0 -or $two.Code -ne 0) { return "a job failed: $($one.Code)/$($two.Code)" }
                $d1 = Read-ToolJson -Stdout $one.Out -What 'run --json'
                $d2 = Read-ToolJson -Stdout $two.Out -What 'run --json'

                # The artifacts came back to the right place.
                $w1 = [IO.File]::ReadAllText((Join-Path $art 'default\who.txt'))
                $w2 = [IO.File]::ReadAllText((Join-Path $art 'acc\who.txt'))
                if ($w1 -ne 'default' -or $w2 -ne 'acc') { return "artifacts crossed: $w1 / $w2" }

                # Neither transcript is in the other's state directory.
                if ($d1.transcript -eq $d2.transcript) { return 'both jobs wrote one transcript directory' }
                if ($d2.transcript -notmatch 'instances') { return "the second instance wrote to $($d2.transcript)" }

                # Each sees exactly its own distribution.
                $s1 = Read-ToolJson -Stdout (Invoke-Tool @('base', 'status', '--json')).Out -What 'base status'
                $s2 = Read-ToolJson -Stdout (Invoke-Tool @('--instance', 'acc', 'base', 'status', '--json')).Out -What 'base status'
                if ($s1.name -ne $script:BaseName -or $s2.name -ne 'wsl-toolkit-acc') { return "names: $($s1.name) / $($s2.name)" }

                # And gc on one leaves the other whole.
                $g = Invoke-Tool @('--instance', 'acc', 'gc', '--apply', '--json')
                if ($g.Code -ne 0) { return "gc on the second instance exited $($g.Code)" }
                $stillThere = Read-ToolJson -Stdout (Invoke-Tool @('logs', '--json')).Out -What 'logs --json'
                $kept = @($stillThere.transcripts | Where-Object { $_.id -eq $d1.id })
                ($kept.Count -eq 1).ToString()
            }
            finally {
                # TORN DOWN WHATEVER HAPPENED. A second distribution left
                # registered is exactly what the last case in this file exists
                # to catch, and leaving one would make this case fail that one
                # rather than itself.
                $null = Invoke-Tool @('--instance', 'acc', 'gc', '--apply')
                $null = Invoke-Tool @('--instance', 'acc', 'base', 'remove', '--yes')
            }
        }
    }

    # -- a provider's base: one checkout, grants taken away, a grant made live -
    # WSL-67. The two profiles in examples/common/access-profiles.md, driven on a
    # distribution this runner builds under its own state directory, granting a
    # checkout under this repository's .tmp as the operator ruled. WSL-85 is the
    # sudo taken away and WSL-75 the live grant. Every case reads the guest as its
    # account and never reads the configuration back. It is behind -Quick because
    # it builds a distribution.
    if (-not $Quick) {
        $script:ProfileHome = New-StateHome 'profile-home'
        $script:ProfileProject = New-StateHome 'profile-project'
        $script:ProfileFile = Join-Path $script:ProfileProject 'wsl-toolkit.json'
        $script:ProfileProbe = Join-Path $script:Scratch 'profile-probe.sh'
        $script:ProfileBack = Join-Path $script:ProfileProject 'from-guest.txt'
        $noBom = [Text.UTF8Encoding]::new($false)
        [IO.File]::WriteAllText((Join-Path $script:ProfileProject 'sentinel.txt'), 'FROM-WINDOWS', $noBom)
        # A Windows program in the checkout, so the interop line below is an attempt to
        # run one. WSL-207.
        Copy-Item -LiteralPath (Join-Path $env:SystemRoot 'System32\whoami.exe') -Destination (Join-Path $script:ProfileProject 'tk-win.exe')
        # Each line is one fact about what the account can reach. The DrvFS mounts
        # leave out WSL's own read-only /usr/lib/wsl/drivers, which is not a grant.
        # The interop line is an attempt, never a reading of binfmt_misc. That table is
        # the kernel's, shared by every distribution in WSL's VM, so this runner's own
        # base with interop on filled it for the profile base too. The manual says the
        # handler does not follow a base's setting. WSL-207.
        [IO.File]::WriteAllText($script:ProfileProbe, ((@(
                    'set -u'
                    'awk ''($3 == "9p" && $4 ~ /aname=drvfs/) || $3 == "drvfs" { printf "grant=%s %s\n", $2, substr($4, 1, 2) }'' /proc/mounts'
                    'for d in /mnt/?; do if [ -e "$d" ]; then printf ''drive=%s\n'' "$d"; fi; done'
                    'printf ''sentinel=%s\n'' "$(cat /workspaces/project/sentinel.txt 2>/dev/null)"'
                    'if ( printf FROM-GUEST > /workspaces/project/from-guest.txt ) 2>/dev/null; then echo wrote=yes; else echo wrote=no; fi'
                    'if [ -n "${WSL_INTEROP:-}" ]; then echo interop=present; elif [ -e /workspaces/project/tk-win.exe ] && timeout 30 /workspaces/project/tk-win.exe >/dev/null 2>&1; then echo interop=present; else echo interop=absent; fi'
                    'printf ''pid1=%s\n'' "$(cat /proc/1/comm)"'
                    'for t in bash cc c++ curl git jq make node npm rg ssh tmux unzip; do command -v "$t" >/dev/null 2>&1 || printf ''missing=%s\n'' "$t"; done'
                    'mkdir -p /tmp/tk-profile-c'
                    'if mount -t drvfs C: /tmp/tk-profile-c 2>/dev/null; then echo mountc=mounted; umount /tmp/tk-profile-c; else echo mountc=refused; fi'
                    'if sudo -n true 2>/dev/null; then echo sudo=granted; else echo sudo=refused; fi'
                ) -join "`n") + "`n"), $noBom)

        function Invoke-Profile {
            param([Parameter(Mandatory = $true)][string[]]$ToolArgs)
            return Invoke-Tool (@('--home', $script:ProfileHome, '--instance', 'accp', '--config', $script:ProfileFile) + $ToolArgs)
        }

        # Set-Profile writes the one-checkout profile, with its grant and its sudo
        # each kept or taken away.
        function Set-Profile {
            param([bool]$Grant, [bool]$Sudo)
            $base = [ordered]@{
                name = 'wsl-toolkit-accp'; image = 'ghcr.io/pkgforge-dev/archlinux:latest'; user = 'agent'
                automount = 'off'; interop = 'off'; systemd = $true; toolset = 'developer'
            }
            if ($Sudo) { $base['passwordless_sudo'] = $true }
            if ($Grant) { $base['mounts'] = @([ordered]@{ source = '.'; target = '/workspaces/project'; mode = 'rw' }) }
            $cfg = [ordered]@{ schema = 'wsl-toolkit-config/1'; base = $base; jobs = [ordered]@{ container_lifecycle = 'persistent' } }
            [IO.File]::WriteAllText($script:ProfileFile, ($cfg | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($false))
        }

        # NOTE: an index past the end THROWS under Set-StrictMode, so an empty stream
        # is answered rather than indexed.
        function Get-LastLine {
            param([AllowEmptyString()][string]$Text)
            $lines = @(($Text -split "`n") | Where-Object { $_.Trim() -ne '' })
            if ($lines.Count -eq 0) { return 'it said nothing' }
            return $lines[$lines.Count - 1].Trim()
        }

        # Read-Profile runs the probe as the account and answers its lines.
        function Read-Profile {
            $r = Invoke-Profile @('base', 'exec', '--script', $script:ProfileProbe)
            if ($r.Code -ne 0) { throw "the probe exited $($r.Code): $(Get-LastLine $r.Err)" }
            return (($r.Out -replace "`r", '').Trim())
        }

        # Read-ProfileStatus is the verifier's answer, with the lists an answer
        # omits when they are empty read as empty.
        function Read-ProfileStatus {
            $s = Invoke-Profile @('base', 'status', '--probe', '--json')
            $d = Read-ToolJson -Stdout $s.Out -What 'base status --probe --json'
            $problems = @()
            if ($d.PSObject.Properties.Name -contains 'problems') { $problems = @($d.problems) }
            $mounts = @()
            if ($d.access.PSObject.Properties.Name -contains 'mounts') { $mounts = @($d.access.mounts | ForEach-Object { "$($_.mode) $($_.target)" }) }
            return [pscustomobject]@{ Code = $s.Code; Problems = $problems; Mounts = $mounts; Access = $d.access }
        }

        # PID 1's start, in clock ticks since the kernel booted. A restart of the
        # distribution starts a new PID 1 and the number moves; WSL's kernel does not.
        function Read-InitStart {
            $r = Invoke-Profile @('base', 'exec', '-c', 'cut -d " " -f 22 /proc/1/stat')
            if ($r.Code -ne 0) { throw "PID 1's start could not be read: $(Get-LastLine $r.Err)" }
            return $r.Out.Trim()
        }

        try {
            Test-Case 'a provider profile mounts its one checkout read-write and nothing else of Windows' 'True' {
                Set-Profile -Grant $true -Sudo $true
                $e = Invoke-Profile @('base', 'ensure')
                if ($e.Code -ne 0) { return "base ensure exited $($e.Code): $(Get-LastLine $e.Err)" }
                $st = Read-ProfileStatus
                if ($st.Code -ne 0 -or $st.Problems.Count -ne 0) { return "the probe exited $($st.Code): $($st.Problems -join ' | ')" }
                $a = $st.Access
                if ($a.automount_guest -ne 'off' -or $a.interop -ne 'off' -or $a.systemd -ne $true -or
                    $a.passwordless_sudo -ne $true -or ($st.Mounts -join ',') -ne 'rw /workspaces/project') {
                    return "the probe reported $($a | ConvertTo-Json -Compress -Depth 5)"
                }
                $seen = Read-Profile
                $want = @('grant=/workspaces/project rw', 'sentinel=FROM-WINDOWS', 'wrote=yes', 'interop=absent',
                    'pid1=systemd', 'mountc=refused', 'sudo=granted') -join "`n"
                if ($seen -ne $want) { return "the account read $(Show-Bytes $seen)" }
                ((Test-Path -LiteralPath $script:ProfileBack) -and ([IO.File]::ReadAllText($script:ProfileBack) -eq 'FROM-GUEST')).ToString()
            }

            Test-Case 'a grant taken out of the profile is refused, then unmounted by base ensure' 'True' {
                Set-Profile -Grant $false -Sudo $true
                $before = Read-ProfileStatus
                $named = @($before.Problems | Where-Object { $_ -match 'unconfigured Windows directory is mounted at /workspaces/project' }).Count -eq 1
                if ($before.Code -ne 1 -or -not $named) { return "before ensure the probe exited $($before.Code): $($before.Problems -join ' | ')" }
                $e = Invoke-Profile @('base', 'ensure')
                if ($e.Code -ne 0) { return "base ensure exited $($e.Code): $(Get-LastLine $e.Err)" }
                $after = Read-ProfileStatus
                if ($after.Code -ne 0 -or $after.Mounts.Count -ne 0) { return "after ensure the probe exited $($after.Code) with grants [$($after.Mounts -join ',')]" }
                $seen = Read-Profile
                $want = @('sentinel=', 'wrote=no', 'interop=absent', 'pid1=systemd', 'mountc=refused', 'sudo=granted') -join "`n"
                if ($seen -ne $want) { return "the account read $(Show-Bytes $seen)" }
                'True'
            }

            Test-Case 'passwordless sudo taken out of the profile is refused, then removed by base ensure' 'True' {
                Set-Profile -Grant $false -Sudo $false
                $before = Read-ProfileStatus
                $named = @($before.Problems | Where-Object { $_ -match 'can use sudo without a password, and passwordless sudo is off' }).Count -eq 1
                if ($before.Code -ne 1 -or -not $named) { return "before ensure the probe exited $($before.Code): $($before.Problems -join ' | ')" }
                $e = Invoke-Profile @('base', 'ensure')
                if ($e.Code -ne 0) { return "base ensure exited $($e.Code): $(Get-LastLine $e.Err)" }
                $after = Read-ProfileStatus
                if ($after.Code -ne 0 -or $after.Problems.Count -ne 0) { return "after ensure the probe exited $($after.Code): $($after.Problems -join ' | ')" }
                $seen = Read-Profile
                $want = @('sentinel=', 'wrote=no', 'interop=absent', 'pid1=systemd', 'mountc=refused', 'sudo=refused') -join "`n"
                if ($seen -ne $want) { return "the account read $(Show-Bytes $seen)" }
                'True'
            }

            Test-Case 'a live grant mounts the checkout without a restart, and a revoke unmounts it' 'True' {
                if (Test-Path -LiteralPath $script:ProfileBack) { Remove-Item -LiteralPath $script:ProfileBack -Force }
                $started = Read-InitStart
                $g = Invoke-Profile @('base', 'grant', '--source', $script:ProfileProject, '--target', '/workspaces/project', '--mode', 'rw', '--json')
                if ($g.Code -ne 0) { return "base grant exited $($g.Code): $(Get-LastLine $g.Err)" }
                $gd = Read-ToolJson -Stdout $g.Out -What 'base grant --json'
                if ($gd.live -ne $true) { return 'the grant did not answer that it is live' }
                $granted = Read-Profile
                $wantGranted = @('grant=/workspaces/project rw', 'sentinel=FROM-WINDOWS', 'wrote=yes', 'interop=absent',
                    'pid1=systemd', 'mountc=refused', 'sudo=refused') -join "`n"
                if ($granted -ne $wantGranted) { return "after the grant the account read $(Show-Bytes $granted)" }
                if (-not (Test-Path -LiteralPath $script:ProfileBack)) { return 'the write through the live grant did not arrive on Windows' }
                $v = Invoke-Profile @('base', 'revoke', '--target', '/workspaces/project', '--json')
                if ($v.Code -ne 0) { return "base revoke exited $($v.Code): $(Get-LastLine $v.Err)" }
                $revoked = Read-Profile
                $wantRevoked = @('sentinel=', 'wrote=no', 'interop=absent', 'pid1=systemd', 'mountc=refused', 'sudo=refused') -join "`n"
                if ($revoked -ne $wantRevoked) { return "after the revoke the account read $(Show-Bytes $revoked)" }
                $ended = Read-InitStart
                if ($ended -ne $started) { return "PID 1 started at tick $started before the grant and at $ended after the revoke" }
                $st = Read-ProfileStatus
                (($st.Code -eq 0) -and ($st.Mounts.Count -eq 0)).ToString()
            }

            Test-Case 'the profile base is removed with its disk' 'True' {
                $r = Invoke-Profile @('base', 'remove', '--yes')
                if ($r.Code -ne 0) { return "base remove exited $($r.Code): $(Get-LastLine $r.Err)" }
                $s = Read-ToolJson -Stdout (Invoke-Profile @('base', 'status', '--json')).Out -What 'base status --json'
                $disk = Join-Path $script:ProfileHome 'instances\accp\base\ext4.vhdx'
                (($s.registered -eq $false) -and -not (Test-Path -LiteralPath $disk)).ToString()
            }
        }
        finally {
            # TORN DOWN WHATEVER HAPPENED, as the two instances case is. Over a base
            # the last case removed, this is a refusal and changes nothing.
            $null = Invoke-Profile @('base', 'remove', '--yes')
        }
    }

    # -- one command to readiness, and the one that moves off this version ---
    # WSL-49 and WSL-53.

    Test-Case 'ready proves the whole path with one command and one object' 'True' {
        $r = Invoke-Tool @('ready', '--smoke', '--json')
        $d = Read-ToolJson -Stdout $r.Out -What 'ready --json'
        if ($r.Code -ne 0) { return "ready exited $($r.Code): verdict $($d.verdict), problems $((@($d.problems) -join '; '))" }
        # Six facts, and the case asserts each rather than the verdict alone: a
        # verdict computed from six booleans is satisfied by a bug in the
        # computation as easily as by a machine that works.
        $s = $d.smoke
        $facts = @(
            $s.ran, ($s.uid -ne ''), ($s.kernel -ne ''),
            $s.work_writable, $s.artifact_returned, $s.transcript_readable, $s.no_host_mount)
        if (@($facts | Where-Object { -not $_ }).Count -gt 0) { return "smoke: $($s | ConvertTo-Json -Compress)" }
        (($d.ready -eq $true) -and ($d.verdict -eq 'ready') -and
         ($d.route.selected -eq 'direct') -and ($d.base.healthy -eq $true) -and
         ($d.base.identified -eq $true) -and ($d.catalog -ge 3)).ToString()
    }

    # A READINESS CHECK THAT BUILDS A DISTRIBUTION HAS CHANGED THE THING IT
    # WAS ASKED TO MEASURE. Without --ensure it reports and creates nothing, and
    # a second run is a fast no-op.
    Test-Case 'ready reports without building, and rerunning it changes nothing' 'True' -MaxSeconds 90 {
        $before = Read-ToolJson -Stdout (Invoke-Tool @('resources', '--json')).Out -What 'resources'
        $a = Read-ToolJson -Stdout (Invoke-Tool @('ready', '--json')).Out -What 'ready --json'
        $b = Read-ToolJson -Stdout (Invoke-Tool @('ready', '--json')).Out -What 'ready --json'
        $after = Read-ToolJson -Stdout (Invoke-Tool @('resources', '--json')).Out -What 'resources'
        $jobsBefore = @($before.owned.guest_jobs | Where-Object { $_ }).Count
        $jobsAfter = @($after.owned.guest_jobs | Where-Object { $_ }).Count
        (($a.verdict -eq $b.verdict) -and ($a.config.fingerprint -eq $b.config.fingerprint) -and
         ($jobsBefore -eq $jobsAfter)).ToString()
    }

    # An instance with no base is the first-run case, and the one an agent
    # actually meets.
    #
    # NOTE: an instance and NOT a bare --home. A fresh --home moves the STATE and
    # leaves the distribution at the default, which is registered here, so that
    # spelling answers `ready` and proves nothing. The first draft of this case
    # did exactly that and passed for the wrong reason until it was run.
    Test-Case 'ready answers for an instance whose base does not exist yet' 'True' {
        $r = Invoke-Tool @('--instance', 'nobase', 'ready', '--json')
        $d = Read-ToolJson -Stdout $r.Out -What 'ready --json'
        # What matters is that it ANSWERED, and named one exact command rather
        # than a subsystem.
        (($r.Code -eq 1) -and ($d.ready -eq $false) -and ($d.verdict -eq 'no-base') -and
         ($d.base.name -eq 'wsl-toolkit-nobase') -and
         (@($d.remediation).Count -ge 1) -and (@($d.remediation)[0] -match 'base ensure')).ToString()
    }

    Test-Case 'selfupdate --check names the running version and changes nothing' 'True' {
        $before = (Get-FileHash -LiteralPath $script:Binary -Algorithm SHA256).Hash
        $r = Invoke-Tool @('selfupdate', '--check', '--json')
        $d = Read-ToolJson -Stdout $r.Out -What 'selfupdate --check --json'
        $after = (Get-FileHash -LiteralPath $script:Binary -Algorithm SHA256).Hash
        $version = (Invoke-Tool @('version')).Out.Trim()
        # 0 current or ahead, 1 a newer release exists, 2 the question could
        # not be asked. All three are correct answers here; what is asserted is
        # that it said which, named the running version, and did not touch the
        # executable.
        #
        # AND A BUILD FROM THE WORKING TREE IS NOT OFFERED AN UPDATE.
        # The first version compared the two version strings for inequality, so
        # a tree bumped past the newest release was told to downgrade itself.
        # A suite that runs against a build from this tree would otherwise be
        # the one place that defect is invisible.
        $ahead = $false
        if ($d.PSObject.Properties.Name -contains 'latest' -and $d.latest) {
            $ahead = ([version]$version -gt [version]$d.latest)
        }
        if ($ahead -and $r.Code -ne 0) { return "a build ahead of $($d.latest) was told to update, exit $($r.Code)" }
        (($r.Code -in @(0, 1, 2)) -and ($d.checked_only -eq $true) -and
         ($d.running -eq $version) -and ($before -eq $after)).ToString()
    }

    # -- a heartbeat, and the six commands behind an answer -------------------
    # WSL-50 and WSL-52.

    # The heartbeat speaks during a silence and only then. The payload writes one
    # line, then is silent, then writes another.
    #
    # WSL-132. WHAT A LOADED MACHINE STILL GUARANTEES, AND NOTHING MORE. A tick
    # waits on one probe of the container, and the probe may spend its whole
    # budget, so how many ticks land in a silence is the load's to decide: two in
    # seven seconds failed beside mutation rows and passed idle. This silence
    # outlasts the interval, the relay's poll and the probe's budget, so one tick
    # lands however long the probe takes. observe_test.go holds the two together.
    Test-Case 'a job that outlives the tick interval says so, and stops saying it' 'True' {
        $r = Invoke-Tool @('run', '--tick', '2s', '--timeout', '2m', '--image', 'alpine',
            '-c', 'echo first; sleep 30; echo second')
        if ($r.Code -ne 0) { return "the job exited $($r.Code): $($r.Err)" }
        $ticks = @(($r.Err -split "`n") | Where-Object { $_ -match '^\d+s silent \| elapsed ' })
        if ($ticks.Count -lt 1) { return "no tick over thirty silent seconds at 2s: $($r.Err)" }
        # A tick speaks only once the interval has passed in silence, whatever the
        # load, because the relay asks again after the probe answers.
        $early = @($ticks | Where-Object { [int]($_ -replace '^(\d+)s silent .*$', '$1') -lt 2 })
        if ($early.Count -gt 0) { return "a tick spoke before two silent seconds: $($early[0])" }
        # The counts are what had arrived: one line of six bytes, not a timer.
        $counted = @($ticks | Where-Object { $_ -match '\| out 1 lines 6 B \|' })
        if ($counted.Count -lt 1) { return "no tick counted the line before the silence: $($ticks -join ' / ')" }
        # And nothing ticks after the answer: the last line of stderr is the
        # job's own summary.
        $lastReal = @(($r.Err -split "`n") | Where-Object { $_.Trim() -ne '' })[-1]
        ($lastReal -notmatch ' silent \| elapsed ').ToString()
    }

    Test-Case 'nothing ticks unless it is asked to' 'True' {
        $r = Invoke-Tool @('run', '--image', 'alpine', '-c', 'sleep 3')
        if ($r.Code -ne 0) { return "the job exited $($r.Code): $($r.Err)" }
        (($r.Err -notmatch '^\s+~ ')).ToString()
    }

    Test-Case 'config validate refuses what the loader refuses and writes nothing' 'True' {
        $dir = Join-Path $script:Scratch 'cfg-validate'
        $null = New-Item -ItemType Directory -Path $dir -Force
        $bad = Join-Path $dir 'bad.json'
        [IO.File]::WriteAllText($bad, (@{
            schema = 'wsl-toolkit-config/1'
            base   = @{ name = 'Ubuntu'; image = 'docker.io/library/alpine:latest'; user = 'toolkit' }
        } | ConvertTo-Json -Depth 6), [Text.UTF8Encoding]::new($false))
        $good = Join-Path $dir 'good.json'
        [IO.File]::WriteAllText($good, (@{
            schema = 'wsl-toolkit-config/1'
            base   = @{ name = $script:BaseName; image = 'docker.io/library/alpine:latest'; user = 'toolkit' }
        } | ConvertTo-Json -Depth 6), [Text.UTF8Encoding]::new($false))
        $h = New-StateHome 'home-validate'
        $before = @(Get-ChildItem -LiteralPath $h -Force -ErrorAction SilentlyContinue).Count
        $r1 = Invoke-Tool @('--home', $h, 'config', 'validate', '--path', $bad, '--json')
        $d1 = Read-ToolJson -Stdout $r1.Out -What 'config validate --json'
        $r2 = Invoke-Tool @('--home', $h, 'config', 'validate', '--path', $good, '--json')
        $d2 = Read-ToolJson -Stdout $r2.Out -What 'config validate --json'
        $after = @(Get-ChildItem -LiteralPath $h -Force -ErrorAction SilentlyContinue).Count
        # It WRITES NOTHING, which is the whole point of it existing beside
        # config --write.
        (($r1.Code -eq 1) -and ($d1.valid -eq $false) -and ($d1.reason -match 'base\.name') -and
         ($r2.Code -eq 0) -and ($d2.valid -eq $true) -and ($before -eq $after)).ToString()
    }

    Test-Case 'config --effective prints a configuration that can be handed back' 'True' {
        $r = Invoke-Tool @('config', '--effective')
        if ($r.Code -ne 0) { return "config --effective exited $($r.Code): $($r.Err)" }
        $d = Read-ToolJson -Stdout $r.Out -What 'config --effective'
        # The round trip is the assertion: what it printed has to be a file this
        # tool accepts, or "can be handed back" is a claim rather than a fact.
        $round = Join-Path $script:Scratch 'effective.json'
        [IO.File]::WriteAllText($round, $r.Out, [Text.UTF8Encoding]::new($false))
        $v = Invoke-Tool @('config', 'validate', '--path', $round, '--json')
        $vd = Read-ToolJson -Stdout $v.Out -What 'config validate'
        (($d.schema -eq 'wsl-toolkit-config/1') -and (@($d.images).Count -ge 3) -and
         ($v.Code -eq 0) -and ($vd.valid -eq $true)).ToString()
    }

    Test-Case 'artifacts retry says so when nothing was retained, and never re-runs' 'True' {
        $r = Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'printf NOT-RETAINED')
        $d = Read-ToolJson -Stdout $r.Out -What 'run --json'
        $to = Join-Path $script:Scratch 'retry-nothing'
        $a = Invoke-Tool @('artifacts', 'retry', $d.id, '--to', $to, '--json')
        $ad = Read-ToolJson -Stdout $a.Out -What 'artifacts retry --json'
        $ranAgain = ($a.Out + $a.Err) -match 'NOT-RETAINED'
        # A clean job keeps nothing, so this is the "nothing was retained" path
        # and it must not offer to produce the output again.
        (($a.Code -eq 1) -and ($ad.retained_kind -eq '') -and ($ad.reason -ne '') -and
         (-not $ranAgain)).ToString()
    }

    Test-Case 'artifacts retry fetches the copy a failed transfer kept' 'True' {
        $art = Join-Path $script:Scratch 'art-retry-fail'
        $r = Invoke-Tool @('run', '--json', '--image', 'alpine', '--artifacts', $art,
            '-c', 'printf recovered > /out/kept.txt; printf forbidden > /out/NUL.txt')
        $d = Read-ToolJson -Stdout $r.Out -What 'run --json'
        if ($d.retained_kind -ne 'guest') { return "the job retained nothing: $($d.artifact_error)" }
        $to = Join-Path $script:Scratch 'retry-recovered'
        $a = Invoke-Tool @('artifacts', 'retry', $d.id, '--to', $to, '--json')
        $ad = Read-ToolJson -Stdout $a.Out -What 'artifacts retry --json'
        # NUL.txt is still refused on the way out, so the retry fails the same
        # way and delivers nothing. What is asserted is that it FOUND the copy
        # and said so, rather than reporting there was none -- and that it put
        # an object on stdout while doing it, which the first version did not.
        (($ad.retained_kind -eq 'guest') -and ($ad.reason -ne '') -and
         ($ad.id -eq $d.id)).ToString()
    }

    Test-Case 'gc --job leaves every other job alone' 'True' {
        $one = Read-ToolJson -Stdout (Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'true')).Out -What 'run'
        $two = Read-ToolJson -Stdout (Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'true')).Out -What 'run'
        $g = Invoke-Tool @('gc', '--job', $one.id, '--apply', '--json')
        if ($g.Code -ne 0) { return "gc --job exited $($g.Code): $($g.Err)" }
        $plan = Read-ToolJson -Stdout $g.Out -What 'gc --json'
        $named = @($plan.removed | Where-Object { "$_" -match $one.id })
        $other = @($plan.removed | Where-Object { "$_" -match $two.id })
        # Both transcripts survive either way: gc removes guest state, and the
        # host transcript is what `logs` reads. What is asserted is that the
        # plan touched one job AND not the other.
        #
        # BOTH HALVES, and only the second was asserted until 2026-09-17: $named
        # was computed and dropped, so a `gc --job` that removed NOTHING passed a
        # case named for leaving other jobs alone. PSScriptAnalyzer names it
        # PSUseDeclaredVarsMoreThanAssignments, and the gate did not analyse this
        # directory. Measured here: the plan names the job asked for 3 times.
        (($named.Count -gt 0) -and ($other.Count -eq 0)).ToString()
    }

    Test-Case 'images warm says what is here without going to a registry' 'True' -MaxSeconds 120 {
        $r = Invoke-Tool @('images', 'warm', '--select', 'alpine', '--json')
        $d = Read-ToolJson -Stdout $r.Out -What 'images warm --json'
        $row = @($d.images)[0]
        (($r.Code -eq 0) -and ($row.id -eq 'alpine') -and ($row.cached -eq $true) -and
         ($row.pulled -eq $false) -and ($d.unreachable -eq 0)).ToString()
    }

    Test-Case 'images pull reports an unreachable reference differently' 'True' {
        $h = New-StateHome 'home-unreachable'
        $null = Set-StateConfig -StateHome $h -Config @{
            images = @(
                @{ id = 'nosuch'; ref = 'docker.io/library/alpine:wsl-toolkit-no-such-tag-20260910'
                   libc = 'musl'; family = 'apk'; kind = 'musl' }
            )
        }
        $r = Invoke-Tool @('--home', $h, 'images', 'pull', '--json')
        $d = Read-ToolJson -Stdout $r.Out -What 'images pull --json'
        $row = @($d.images)[0]
        (($r.Code -eq 1) -and ($d.unreachable -eq 1) -and ($row.reachable -eq $false) -and
         ($row.reason -ne '')).ToString()
    }

    Test-Case 'examples names every command it teaches, and each parses as one' 'True' {
        $r = Invoke-Tool @('examples', '--json')
        $d = Read-ToolJson -Stdout $r.Out -What 'examples --json'
        $rows = @($d.examples)
        if ($rows.Count -lt 8) { return "only $($rows.Count) example(s)" }
        # Every example has to START with this tool's name, or it is teaching
        # something other than a call to it.
        $bad = @($rows | Where-Object { $_.command -notmatch '^wsl-toolkit ' })
        (($r.Code -eq 0) -and ($bad.Count -eq 0)).ToString()
    }

    Test-Case 'helper status says whose configuration the helper is running' 'True' {
        $start = Invoke-Tool @('helper', 'serve', '--detach', '--json')
        if ($start.Code -ne 0) { return "helper would not start: $($start.Err)" }
        try {
            $r = Invoke-Tool @('helper', 'status', '--json')
            $d = Read-ToolJson -Stdout $r.Out -What 'helper status --json'
            (($r.Code -eq 0) -and ($d.config_fingerprint -ne '') -and
             ($d.client_config_fingerprint -eq $d.config_fingerprint) -and
             ($d.config_matches_client -eq $true)).ToString()
        }
        finally { $null = Invoke-Tool @('helper', 'stop') }
    }

    # WSL-55. paths.go states the rule in the function it is about: a report that
    # creates a directory on a machine it is only describing has changed the
    # thing it was asked to measure. Every read-only command reached EnsureHome
    # through NewBase, NewRunner or OpenLedger, so every one of them broke it.
    Test-Case 'no read-only command creates the state directory it describes' 'True' {
        $created = @()
        foreach ($call in @(
                @('base', 'status', '--json'),
                @('ready', '--json'),
                @('resources', '--json'),
                @('logs', '--json'),
                @('config', '--json'),
                @('images', '--json'))) {
            $h = Join-Path $script:Scratch ('ro-' + ($call -join '-'))
            if (Test-Path -LiteralPath $h) { Remove-Item -LiteralPath $h -Recurse -Force }
            $null = Invoke-Tool (@('--home', $h) + $call)
            if (Test-Path -LiteralPath $h) { $created += ($call -join ' ') }
        }
        if ($created.Count -gt 0) { return "created a state directory: $($created -join '; ')" }
        # BOTH HALVES. A tool that stopped answering would pass the half above,
        # so a command that WRITES must still bring the directory into existence.
        $w = Join-Path $script:Scratch 'ro-writes'
        if (Test-Path -LiteralPath $w) { Remove-Item -LiteralPath $w -Recurse -Force }
        $r = Invoke-Tool @('--home', $w, 'config', '--write')
        (($r.Code -eq 0) -and (Test-Path -LiteralPath (Join-Path (Get-StateDir -StateHome $w) 'config.json'))).ToString()
    }

    # WSL-56. What a failed job leaves a reader to ask the machine by hand. The
    # obstacle the entry named -- `run --rm` removes the container before
    # anything can read its last state -- was measured and does not hold: the
    # engine's event journal outlives the container and carries its exit code.
    Test-Case 'inspect answers what a failed job ran on, and the engine agrees about its exit' 'True' {
        $r = Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'exit 37')
        $job = Read-ToolJson -Stdout $r.Out -What 'run --json'
        if ($r.Code -ne 37) { return "the run reported $($r.Code), and the payload exited 37" }
        $i = Invoke-Tool @('inspect', $job.id, '--json')
        if ($i.Code -ne 0) { return "inspect exited $($i.Code): $($i.Err)" }
        $d = Read-ToolJson -Stdout $i.Out -What 'inspect --json'
        if ($d.schema -ne 'wsl-toolkit-inspect/1') { return "schema is $($d.schema)" }
        if (-not $d.engine.reached) { return "the engine was not reached: $($d.engine.reason)" }
        # THE THREE THINGS THE ENTRY ASKS FOR BY NAME, plus the one that makes
        # them worth having: the engine's own verdict on the container, read
        # after the container was removed.
        if (-not $d.engine.version) { return 'the engine version is missing' }
        if (-not $d.engine.storage_driver) { return 'the storage driver is missing' }
        if ($null -eq $d.job.exit_code) { return 'the container last exit is missing, which is the half --rm was supposed to have destroyed' }
        if ($d.job.exit_code -ne 37) { return "the journal says $($d.job.exit_code) and the payload exited 37" }
        # AND IT IS THIS JOB'S. podman's name filter is a substring match.
        if ($d.job.container -ne ('wtk-' + $job.id)) { return "the report names container $($d.job.container)" }
        (($d.job.id -eq $job.id) -and (@($d.job.known).Count -gt 0) -and
         ($null -ne $d.guest.disk)).ToString()
    }

    # An inspection surface that answers an empty document for an unknown id is
    # the "refusal rendered as a successful empty result" class this tool has
    # now paid for three times.
    Test-Case 'inspect refuses an id that never existed rather than answering an empty object' 'True' {
        $i = Invoke-Tool @('inspect', 'deadbeefdeadbeef', '--json')
        if ($i.Code -eq 0) { return "an id that never existed exited 0 with: $($i.Out)" }
        # NOT exit 2 either: the command ran and reached the machine. It is a
        # verdict about the id, and the message has to name the id.
        (($i.Code -eq 1) -and ($i.Err -match 'deadbeefdeadbeef') -and
         ($i.Out.Trim() -eq '')).ToString()
    }

    # -- issue 34: what a consumer wrapped this tool to get -------------------
    # WSL-94 to WSL-102. Each case drives one capability through the executable
    # on the real base, and each asserts the answer a caller reads.

    Test-Case 'run --detach answers with an id at once, and follow and wait answer the job exit' 'True' -MaxSeconds 120 {
        $m = Measure-Tool @('run', '--detach', '--image', 'alpine', '-c', 'echo DETACHED-OUT; sleep 3; echo DETACHED-ERR >&2; exit 5')
        $id = $m.Out.Trim()
        if ($m.Code -ne 0 -or $id -notmatch '^[0-9a-f]{16}$') { return "run --detach exited $($m.Code) with stdout $(Show-Bytes $m.Out): $($m.Err)" }
        # The answer comes before the job ends, which is the whole capability.
        if ($m.Seconds -ge 3) { return "the id came back after $($m.Seconds)s, after the job itself" }
        $f = Invoke-Tool @('logs', $id, '--follow')
        if ($f.Code -ne 5 -or $f.Out -notmatch 'DETACHED-OUT' -or $f.Err -notmatch 'DETACHED-ERR') {
            return "logs --follow exited $($f.Code): out $(Show-Bytes $f.Out) err $(Show-Bytes $f.Err)"
        }
        $w = Invoke-Tool @('wait', $id, '--json')
        $wd = Read-ToolJson -Stdout $w.Out -What 'wait --json'
        (($w.Code -eq 5) -and ($wd.kind -eq 'job') -and ($wd.result.exit -eq 5)).ToString()
    }

    Test-Case 'stop ends a detached job, and wait answers 130' 'True' -MaxSeconds 180 {
        $id = (Invoke-Tool @('run', '--detach', '--image', 'alpine', '-c', 'echo STOP-ME; sleep 300')).Out.Trim()
        if ($id -notmatch '^[0-9a-f]{16}$') { return "no id: $id" }
        $s = Invoke-Tool @('stop', $id, '--json')
        $sd = Read-ToolJson -Stdout $s.Out -What 'stop --json'
        if ($s.Code -ne 0 -or -not $sd.stopped) { return "stop exited $($s.Code): $($s.Out) $($s.Err)" }
        $w = Invoke-Tool @('wait', $id, '--json')
        $wd = Read-ToolJson -Stdout $w.Out -What 'wait --json'
        (($w.Code -eq 130) -and ($wd.result.stopped -eq $true) -and ($wd.result.exit -eq 130)).ToString()
    }

    # The owner is killed with its whole tree. Its container runs on, so wait
    # answers from the engine and says that no owner recorded the end.
    Test-Case 'a job whose owner was killed is still waited to its end' 'True' -MaxSeconds 240 {
        $psi = [Diagnostics.ProcessStartInfo]::new()
        $psi.FileName = $script:Binary
        foreach ($a in @('run', '--container-lifecycle', 'persistent', '--image', 'alpine', '-c', 'sleep 10; echo ORPHAN-END; exit 6')) {
            $null = $psi.ArgumentList.Add($a)
        }
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $owner = [Diagnostics.Process]::Start($psi)
        $null = $owner.StandardOutput.ReadToEndAsync()
        $null = $owner.StandardError.ReadToEndAsync()
        try {
            $row = $null
            $deadline = (Get-Date).AddMinutes(2)
            while ((Get-Date) -lt $deadline -and $null -eq $row) {
                $l = Invoke-Tool @('logs', '--json')
                if ($l.Code -eq 0) {
                    $row = @(($l.Out | ConvertFrom-Json).transcripts | Where-Object { $_.state -eq 'running' -and $_.kind -eq 'job' }) | Select-Object -First 1
                }
                if ($owner.HasExited) { break }
                if ($null -eq $row) { Start-Sleep -Milliseconds 500 }
            }
            if ($null -eq $row) { return 'the job never showed as running, so this case proved nothing' }
            # The container must exist before the owner goes, or there is no
            # orphan to wait on.
            $deadline = (Get-Date).AddMinutes(2)
            $up = $false
            while ((Get-Date) -lt $deadline -and -not $up) {
                $res = Read-ToolJson -Stdout (Invoke-Tool @('resources', '--json')).Out -What 'resources --json'
                $up = @($res.owned.containers | Where-Object { $_ -and $_.name -eq ('wtk-' + $row.id) }).Count -gt 0
                if (-not $up) { Start-Sleep -Milliseconds 500 }
            }
            if (-not $up) { return 'the container never appeared' }
            Stop-StartedTree $owner
            $owner.WaitForExit()
            $w = Invoke-Tool @('wait', $row.id, '--json')
            $wd = Read-ToolJson -Stdout $w.Out -What 'wait --json'
            (($w.Code -eq 6) -and ($wd.orphaned -eq $true) -and ($wd.result.exit -eq 6)).ToString()
        }
        finally {
            if (-not $owner.HasExited) { Stop-StartedTree $owner }
        }
    }

    Test-Case 'base exec --detach runs apart from its client and answers through logs and wait' 'True' -MaxSeconds 90 {
        $s = Invoke-Tool @('base', 'exec', '--detach', '--json', '-c', 'echo SESSION-OUT; sleep 2; echo SESSION-ERR >&2; exit 7')
        $sd = Read-ToolJson -Stdout $s.Out -What 'base exec --detach --json'
        if ($s.Code -ne 0 -or $sd.kind -ne 'session') { return "base exec --detach exited $($s.Code): $($s.Err)" }
        $f = Invoke-Tool @('logs', $sd.id, '--follow')
        if ($f.Code -ne 7 -or $f.Out -notmatch 'SESSION-OUT' -or $f.Err -notmatch 'SESSION-ERR') {
            return "logs --follow exited $($f.Code): out $(Show-Bytes $f.Out) err $(Show-Bytes $f.Err)"
        }
        $w = Invoke-Tool @('wait', $sd.id, '--json')
        $wd = Read-ToolJson -Stdout $w.Out -What 'wait --json'
        $row = @(((Invoke-Tool @('logs', '--json')).Out | ConvertFrom-Json).transcripts | Where-Object { $_.id -eq $sd.id })
        # logs ID reads a session's stream from the base, and resources lists it.
        $l = Invoke-Tool @('logs', $sd.id, '--stderr')
        $held = @((Read-ToolJson -Stdout (Invoke-Tool @('resources', '--json')).Out -What 'resources --json').owned.sessions |
            Where-Object { $_ -and $_.id -eq $sd.id })
        (($w.Code -eq 7) -and ($wd.kind -eq 'session') -and ($wd.session.exit -eq 7) -and
         ($row.Count -eq 1) -and ($row[0].kind -eq 'session') -and ($l.Code -eq 0) -and ($l.Out -match 'SESSION-ERR') -and
         ($held.Count -eq 1) -and ($held[0].state -eq 'ended') -and ($held[0].exit -eq 7)).ToString()
    }

    Test-Case 'stop ends a detached session, and gc --job removes it' 'True' -MaxSeconds 120 {
        $id = (Invoke-Tool @('base', 'exec', '--detach', '-c', 'sleep 300 & sleep 300')).Out.Trim()
        if ($id -notmatch '^[0-9a-f]{16}$') { return "no id: $id" }
        # The client has exited by now. A session still running here is the
        # capability: nothing on Windows holds it open.
        $s = Invoke-Tool @('stop', $id, '--json')
        $sd = Read-ToolJson -Stdout $s.Out -What 'stop --json'
        if ($s.Code -ne 0 -or $sd.before -ne 'running' -or -not $sd.stopped -or $sd.exit -ne 130) { return "stop answered $($s.Code): $($s.Out)" }
        $w = Invoke-Tool @('wait', $id)
        $g = Invoke-Tool @('gc', '--job', $id, '--apply', '--json')
        $gd = Read-ToolJson -Stdout $g.Out -What 'gc --json'
        $named = @($gd.removed | Where-Object { "$_" -match "session $id" })
        $left = Invoke-Tool @('wait', $id)
        # WSL-127: wait answers a job's code, so its refusal of an id gc took is 125.
        (($w.Code -eq 130) -and ($g.Code -eq 0) -and ($named.Count -eq 1) -and ($left.Code -eq 125)).ToString()
    }

    Test-Case 'run --device passes a node the base has and refuses one it does not' 'True' {
        $ok = Invoke-Tool @('run', '--image', 'alpine', '--device', '/dev/null', '-c', 'test -c /dev/null && echo DEV-OK')
        if ($ok.Code -ne 0 -or $ok.Out -notmatch 'DEV-OK') { return "a present node: exit $($ok.Code): $($ok.Err)" }
        $no = Invoke-Tool @('run', '--json', '--image', 'alpine', '--device', '/dev/wsl-toolkit-absent', '-c', 'echo MUST-NOT-RUN')
        $nd = Read-ToolJson -Stdout $no.Out -What 'run --json'
        if ($no.Code -ne 125 -or -not $nd.unreached -or $nd.error -notmatch '/dev/wsl-toolkit-absent' -or $no.Out -match 'MUST-NOT-RUN') {
            return "an absent node: exit $($no.Code): $($nd.error)"
        }
        # /dev/kvm is the node issue 34 names. Where the base has it, it passes.
        $kvm = Invoke-Tool @('base', 'exec', '-c', 'test -c /dev/kvm && test -r /dev/kvm && test -w /dev/kvm')
        if ($kvm.Code -eq 0) {
            $k = Invoke-Tool @('run', '--image', 'alpine', '--device', '/dev/kvm', '-c', 'test -c /dev/kvm && echo KVM-OK')
            if ($k.Code -ne 0 -or $k.Out -notmatch 'KVM-OK') { return "/dev/kvm: exit $($k.Code): $($k.Err)" }
        }
        'True'
    }

    Test-Case 'run --input places each file read-only at /in in the job' 'True' {
        $dir = New-StateHome 'inputs'
        [IO.File]::WriteAllText((Join-Path $dir 'payload.txt'), "PAYLOAD-ONE`n", [Text.UTF8Encoding]::new($false))
        [IO.File]::WriteAllText((Join-Path $dir 'second.txt'), "PAYLOAD-TWO`n", [Text.UTF8Encoding]::new($false))
        $r = Invoke-Tool @('run', '--image', 'alpine', '--input', ('one.txt=' + (Join-Path $dir 'payload.txt')),
            '--input', ('conf/two.txt=' + (Join-Path $dir 'second.txt')),
            '-c', 'cat /in/one.txt /in/conf/two.txt; if touch /in/x 2>/dev/null; then echo WRITABLE; else echo READ-ONLY; fi')
        $twice = Invoke-Tool @('run', '--image', 'alpine', '--input', ('a=' + (Join-Path $dir 'payload.txt')),
            '--input', ('a=' + (Join-Path $dir 'second.txt')), '-c', 'echo MUST-NOT-RUN')
        (($r.Code -eq 0) -and ($r.Out -match 'PAYLOAD-ONE') -and ($r.Out -match 'PAYLOAD-TWO') -and ($r.Out -match 'READ-ONLY') -and
         ($twice.Code -eq 125) -and ($twice.Out -notmatch 'MUST-NOT-RUN')).ToString()
    }

    Test-Case 'a redaction reaches the answer, the transcript and logs' 'True' {
        $r = Invoke-Tool @('run', '--json', '--image', 'alpine', '--redact', 'hunter[0-9]', '-c', 'echo token=hunter2; echo err-hunter3 >&2')
        $d = Read-ToolJson -Stdout $r.Out -What 'run --json'
        $l = Invoke-Tool @('logs', $d.id, '--both')
        $all = $r.Out + $r.Err + $l.Out + $l.Err
        (($r.Code -eq 0) -and ($all -notmatch 'hunter[23]') -and ($d.stdout -match 'token=\*\*\*') -and
         ($l.Out -match 'err-\*\*\*')).ToString()
    }

    # A name Win32 reserves opens the device instead of the file unless the
    # path is given whole, so the file is written here through \\?\.
    Test-Case 'a workspace file named like a Windows device travels with its bytes' 'True' {
        $ws = New-StateHome 'device-names'
        [IO.File]::WriteAllText('\\?\' + (Join-Path $ws 'aux.txt'), "DEVICE-NAMED`n", [Text.UTF8Encoding]::new($false))
        $r = Invoke-Tool @('run', '--image', 'alpine', '--workspace', $ws, '-c', 'cat aux.txt')
        (($r.Code -eq 0) -and ($r.Out -match 'DEVICE-NAMED')).ToString()
    }

    Test-Case 'base exec and run take a base64 command byte for byte' 'True' {
        $text = 'printf ''%s|%s|%s\n'' "`uname`" "it''s" "a' + "`t" + 'tab"' + "`n"
        $b = Invoke-Tool @('base', 'exec', '--command-base64', (ConvertTo-B64 $text))
        $r = Invoke-Tool @('run', '--image', 'alpine', '--command-base64', (ConvertTo-B64 $text))
        $want = "Linux|it's|a`ttab"
        (($b.Code -eq 0) -and ($b.Out.Trim() -eq $want) -and ($r.Code -eq 0) -and ($r.Out.Trim() -eq $want)).ToString()
    }

    Test-Case 'a base subcommand refuses a flag it does not read, and ensure keeps --probe' 'True' {
        $bad = Invoke-Tool @('base', 'status', '--repair')
        $ensure = Invoke-Tool @('base', 'ensure', '--probe', '--json')
        (($bad.Code -eq 2) -and ($bad.Err -match 'does not read --repair') -and ($ensure.Code -eq 0)).ToString()
    }

    # `helper serve --json` is not called here: without its refusal it would
    # start a helper in the foreground, and Invoke-Tool has no deadline.
    Test-Case 'help names only the flags a subcommand reads, and helper and config refuse the rest' 'True' {
        $help = Invoke-Tool @('base', 'remove', '--help')
        $revoke = Invoke-Tool @('base', 'revoke', '--help')
        $stop = Invoke-Tool @('helper', 'stop', '--detach')
        $status = Invoke-Tool @('helper', 'status', '--detach')
        $path = Invoke-Tool @('config', '--path', 'wsl-toolkit.json')
        $effective = Invoke-Tool @('config', 'validate', '--effective')
        (($help.Code -eq 0) -and ($help.Err -match '-yes') -and ($help.Err -notmatch '-root|-probe|-json') -and
         ($revoke.Code -eq 0) -and ($revoke.Err -match '-target') -and ($revoke.Err -notmatch '-source|-mode') -and
         ($stop.Code -eq 2) -and ($stop.Err -match 'helper stop does not read --detach') -and
         ($status.Code -eq 2) -and ($status.Err -match 'It is read by helper serve') -and
         ($path.Code -eq 2) -and ($path.Err -match 'It is read by config validate') -and
         ($effective.Code -eq 2) -and ($effective.Err -match 'config validate does not read --effective')).ToString()
    }

    Test-Case 'gc --job through the helper leaves every other job alone' 'True' {
        $start = Invoke-Tool @('helper', 'serve', '--detach', '--json')
        if ($start.Code -ne 0) { return "helper would not start: $($start.Err)" }
        try {
            $one = Read-ToolJson -Stdout (Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'true')).Out -What 'run'
            $two = Read-ToolJson -Stdout (Invoke-Tool @('run', '--json', '--image', 'alpine', '-c', 'true')).Out -What 'run'
            $g = Invoke-Tool @('gc', '--via-helper', '--job', $one.id, '--apply', '--json')
            if ($g.Code -ne 0) { return "gc --via-helper --job exited $($g.Code): $($g.Err)" }
            $plan = Read-ToolJson -Stdout $g.Out -What 'gc --json'
            $named = @($plan.removed | Where-Object { "$_" -match $one.id })
            $other = @($plan.removed | Where-Object { "$_" -match $two.id })
            (($named.Count -gt 0) -and ($other.Count -eq 0)).ToString()
        }
        finally { $null = Invoke-Tool @('helper', 'stop') }
    }

    # -- cleanup, counted rather than remembered -----------------------------
    Test-Case 'cleanup removes what this tool made and the counts return to zero' 'True' {
        $g = Invoke-Tool @('gc', '--apply', '--json')
        if ($g.Code -ne 0) { return "gc exited $($g.Code): $($g.Err)" }
        $r = Invoke-Tool @('resources', '--json')
        $d = $r.Out | ConvertFrom-Json
        $jobs = @($d.owned.guest_jobs | Where-Object { $_ } | ForEach-Object { $_.path })
        $open = @($d.owned.open_records | Where-Object { $_ } | ForEach-Object { $_.id })
        $containers = @($d.owned.containers | Where-Object { $_ } | ForEach-Object { $_.name })
        if ($jobs.Count -ne 0 -or $open.Count -ne 0 -or $containers.Count -ne 0) {
            # NAMES, not counts. A count says cleanup missed something; a name
            # says which command made the thing it missed.
            # NOTE: the plan omits an empty list, and Set-StrictMode makes
            # reading an absent property THROW. A diagnostic that throws
            # reports its own bug instead of the failure it was written for,
            # which is what happened the first time this case went red.
            $plan = $g.Out | ConvertFrom-Json
            $gcRemoved = 0
            $gcFailed = ''
            $gcKept = ''
            if ($plan.PSObject.Properties.Name -contains 'removed') { $gcRemoved = @($plan.removed).Count }
            if ($plan.PSObject.Properties.Name -contains 'failed') { $gcFailed = (@($plan.failed) -join ',') }
            if ($plan.PSObject.Properties.Name -contains 'kept') { $gcKept = (@($plan.kept) -join ',') }
            return ("left behind -- jobs: [{0}] records: [{1}] containers: [{2}] gc removed {3}, gc failed [{4}], gc kept [{5}]" -f `
                ($jobs -join ','), ($open -join ','), ($containers -join ','), `
                $gcRemoved, $gcFailed, $gcKept)
        }
        'True'
    }

    Test-Case 'every distribution registered before the run is still registered' 'True' {
        $r = Invoke-Tool @('doctor', '--json', '--fast')
        $d = $r.Out | ConvertFrom-Json
        $names = @($d.wsl.distros | ForEach-Object { $_.name })
        # NOTE: A machine without them is not a failure of this tool. The case
        # asserts that whatever was there before is there now, which is what the
        # operator's constraint actually says.
        $missing = @($script:PreExisting | Where-Object { $names -notcontains $_ })
        if ($missing.Count -gt 0) { return "gone: $($missing -join ',')" }
        'True'
    }
}
finally {
    if (Test-Path -LiteralPath $script:Scratch) {
        Remove-Item -LiteralPath $script:Scratch -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# -- the report --------------------------------------------------------------
# HARD RULE: THE COUNT IS ASSERTED. A table that stopped early exits 0 over a
# smaller suite, and this is what makes that impossible.
$expected = if ($Quick) { 104 } else { 111 }
$ran = $script:Cases.Count
if ($ran -ne $expected) {
    $script:Failed++
    Write-Line ''
    Write-Line ("  FAIL  {0} case(s) ran and this file carries {1}" -f $ran, $expected)
}

if ($Json) {
    Write-Output (@{
        schema = 'wsl-toolkit-acceptance/1'
        ok     = ($script:Failed -eq 0)
        cases  = $ran
        failed = $script:Failed
        quick  = [bool]$Quick
        detail = $script:Cases
    } | ConvertTo-Json -Depth 5 -Compress)
}
else {
    Write-Line ''
    if ($script:Failed -eq 0) { Write-Line ("acceptance: {0} case(s) passed against a real machine." -f $ran) }
    else { [Console]::Error.WriteLine("acceptance FAILED: $script:Failed of $ran case(s).") }
}

if ($script:Failed -ne 0) { exit 1 }
exit 0
