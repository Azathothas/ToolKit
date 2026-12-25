#Requires -Version 5.1
<#
.SYNOPSIS
    StormWatch: a resident watchdog that finds what keeps Microsoft Defender busy,
    says exactly what to stop, and checks that it is still safe to stop it.

.DESCRIPTION
    WHAT GOES WRONG WITHOUT IT. Defender inspects every process that starts, and a
    folder exclusion or a scan CPU limit does not change that. A script loop that
    forks hundreds of short processes a second (Git Bash, MSYS2 and Cygwin make
    every `$(...)` and pipe stage a new process) holds MsMpEng at several cores,
    and Task Manager names only Defender. A loop restarted without stopping the old
    copy keeps running with nobody reading it, and survives every reboot that
    restarts whatever launched it.

    It watches, cheaply: Defender's CPU, a periodic sample of process starts, leaked
    copies of one interpreter command line whose parent is gone, and trace sessions
    left recording. When one trips it writes a report (Markdown, and JSON beside it),
    shows a Windows notification that opens the report, writes an Application event
    (source StormWatch), and can POST to an ntfy URL.

    It never kills anything on its own unless AutoKillOrphans is set. `verify`
    re-checks a report against the live system, and `mitigate` kills only what
    `verify` calls safe.

    README.md beside this script is the whole reference.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File stormwatch.ps1 install

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File stormwatch.ps1 verify latest

.NOTES
    Commands: run, install, uninstall, status, diagnose, verify, mitigate, test-toast, help.
    Exit codes: 0 done, or nothing is left to act on; 1 failed, or a finding is still
    live; 2 could not run (bad arguments, not Windows, not elevated where it must be).
    Windows only. Windows PowerShell 5.1 for the notification; the rest also runs
    under PowerShell 7.

    SPDX-License-Identifier: 0BSD
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(Position = 0)][string]$Command = 'help',
    [Parameter(Position = 1)][string]$Report,
    [string]$Destination,
    [switch]$IncludeOwned,
    [switch]$IncludeOrphaned,
    [switch]$NoToast,
    [switch]$Json
)

$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'

# The parameters, read once here, so that every function reads one name.
$script:Cmd = $Command
$script:ReportArg = $Report
$script:KillOwned = $IncludeOwned.IsPresent
$script:KillOrphaned = $IncludeOrphaned.IsPresent
$script:SkipToast = $NoToast.IsPresent
$script:JsonOut = $Json.IsPresent

$script:ToolName = 'stormwatch'
$script:SchemaVersion = 1
$script:TaskName = 'StormWatch'
$script:InstallDir = if ($Destination) { $Destination } else { Join-Path $env:ProgramFiles 'StormWatch' }
$script:ScriptPath = $PSCommandPath
$script:HomeDir = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).Path }
# Data lives beside the installed copy (admin-only). A copy run from anywhere else
# writes to the installed folder if there is one, or to the temp folder.
$script:DataDir = if (Test-Path -LiteralPath (Join-Path $script:HomeDir 'config.json')) { $script:HomeDir }
elseif (Test-Path -LiteralPath (Join-Path $script:InstallDir 'stormwatch.ps1')) { $script:InstallDir }
else { Join-Path ([IO.Path]::GetTempPath()) 'StormWatch' }
$script:Reports = Join-Path $script:DataDir 'reports'
$script:StateFile = Join-Path $script:DataDir 'state.json'
$script:LogFile = Join-Path $script:DataDir 'stormwatch.log'
$script:ExitCode = 0

$script:Defaults = [ordered]@{
    IntervalSec         = 15     # how often Defender's CPU is sampled
    DefenderCpuPct      = 100    # alert when MsMpEng averages more than this, in percent of ONE core ...
    DefenderWindowSec   = 180    # ... over this window
    SpawnRatePerSec     = 60     # a spawn storm: more process starts a second than this
    SpawnSampleSec      = 15     # one spawn sample inside a diagnosis
    SpawnCheckEveryMin  = 10     # a 10 s spawn sample this often, even when Defender is calm
    OrphanCheckEveryMin = 2
    OrphanMinCopies     = 2      # identical orphaned interpreter command lines that make a leak
    OrphanMinAgeMin     = 10     # ignore orphans younger than this
    OrphanIgnore        = @()    # regular expressions on a command line that is never flagged
    TraceCheckEveryMin  = 15
    DefenderTraceSec    = 30     # Defender's own scan trace, when nothing else explains the load
    CooldownMin         = 30     # one finding alerts at most once in this many minutes
    AutoKillOrphans     = $false # true: kill leaked copies instead of only reporting them
    NtfyUrl             = ''     # optional, for example https://ntfy.sh/A-PRIVATE-TOPIC
    ReportRetentionDays = 14
}
$script:Cfg = [ordered]@{}
foreach ($k in $script:Defaults.Keys) { $script:Cfg[$k] = $script:Defaults[$k] }

$script:Interpreters = @('bash.exe', 'sh.exe', 'dash.exe', 'zsh.exe', 'fish.exe', 'node.exe', 'bun.exe', 'deno.exe',
    'python.exe', 'python3.exe', 'pythonw.exe', 'py.exe', 'pwsh.exe', 'powershell.exe', 'cmd.exe', 'ruby.exe',
    'perl.exe', 'make.exe', 'uv.exe')

#region helpers

function Write-StormLog([string]$Message) {
    $line = '{0:yyyy-MM-dd HH:mm:ss} {1}' -f (Get-Date), $Message
    try {
        if ((Test-Path -LiteralPath $script:LogFile) -and (Get-Item -LiteralPath $script:LogFile).Length -gt 5MB) {
            Move-Item -LiteralPath $script:LogFile -Destination "$($script:LogFile).1" -Force
        }
        Add-Content -LiteralPath $script:LogFile -Value $line -Encoding UTF8
    }
    catch { $null = $_ }   # a log that cannot be written must not stop the watchdog
}

function Write-Err([string]$Message) { [Console]::Error.WriteLine("$($script:ToolName): $Message") }

function Read-Config {
    $path = Join-Path $script:DataDir 'config.json'
    if (-not (Test-Path -LiteralPath $path)) { return }
    try {
        $j = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        foreach ($p in $j.PSObject.Properties) { if ($script:Cfg.Contains($p.Name)) { $script:Cfg[$p.Name] = $p.Value } }
    }
    catch { Write-StormLog "config.json not read, defaults used: $_" }
}

function Test-Elevated {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    ([Security.Principal.WindowsPrincipal]$id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-ShortText([string]$Text, [int]$Max = 160) {
    if (-not $Text) { return '' }
    $t = $Text -replace '\s+', ' '
    if ($t.Length -gt $Max) { return $t.Substring(0, $Max) + '...' }
    $t
}

function Get-Signature([string]$Text) {
    $h = [Security.Cryptography.SHA1]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($Text))
    -join ($h[0..5] | ForEach-Object { $_.ToString('x2') })
}

function Read-State {
    $h = @{}
    if (Test-Path -LiteralPath $script:StateFile) {
        try { (Get-Content -LiteralPath $script:StateFile -Raw | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $h[$_.Name] = [datetime]$_.Value } }
        catch { $null = $_ }   # a damaged state file only resets the cooldowns
    }
    $h
}

function Save-State($State) {
    $o = @{}
    foreach ($k in $State.Keys) { $o[$k] = $State[$k].ToString('o') }
    try { $o | ConvertTo-Json | Set-Content -LiteralPath $script:StateFile -Encoding UTF8 } catch { $null = $_ }
}

# True when the same finding alerted less than CooldownMin ago; otherwise records it now.
function Test-Cooldown([string]$Sig) {
    $s = Read-State
    $now = Get-Date
    if ($s.ContainsKey($Sig) -and ($now - $s[$Sig]).TotalMinutes -lt $script:Cfg.CooldownMin) { return $true }
    $s[$Sig] = $now
    foreach ($k in @($s.Keys)) { if (($now - $s[$k]).TotalDays -gt 2) { $s.Remove($k) } }
    Save-State $s
    $false
}

#endregion

#region the process model

# One snapshot of every process, by pid.
function Get-Snap {
    $h = @{}
    Get-CimInstance Win32_Process -Property ProcessId, ParentProcessId, Name, CommandLine, CreationDate, ExecutablePath -ErrorAction SilentlyContinue |
        ForEach-Object { $h[[int]$_.ProcessId] = $_ }
    $h
}

function Test-IsInterp($Proc) { $Proc -and $Proc.Name -and ($script:Interpreters -contains $Proc.Name.ToLower()) }

function Test-ParentAlive($Snap, $Proc) {
    $par = $Snap[[int]$Proc.ParentProcessId]
    # A pid is reused: a "parent" younger than its child is not its parent.
    [bool]($par -and $par.CreationDate -le $Proc.CreationDate)
}

# MSYS2, Git Bash and Cygwin: Windows' ParentProcessId is wrong for them, because an
# exec goes through a short-lived stub, so most look orphaned. Their own process
# table (ps.exe -el beside bash.exe) holds the real parent. PPID 1 means "started by
# a native process"; a PPID missing from the table means the parent is gone.
# Returns: Windows pid -> @{ E = the row; T = that table, msys pid -> row }.
function Get-MsysTable($Snap) {
    $byWin = @{}
    $dirs = $Snap.Values | Where-Object { $_.ExecutablePath -match '\\usr\\bin\\[^\\]+$' } |
        ForEach-Object { Split-Path -Parent $_.ExecutablePath } | Select-Object -Unique
    foreach ($d in $dirs) {
        $ps = Join-Path $d 'ps.exe'
        if (-not (Test-Path -LiteralPath $ps)) { continue }
        $rows = New-Object System.Collections.Generic.List[object]
        & $ps -el 2>$null | Select-Object -Skip 1 | ForEach-Object {
            $c = @(-split $_)
            if ($c.Count -and $c[0] -notmatch '^\d+$') { $c = @($c | Select-Object -Skip 1) }   # a status letter
            if ($c.Count -ge 4 -and $c[0] -match '^\d+$') { $rows.Add([pscustomobject]@{ Pid = [int]$c[0]; Ppid = [int]$c[1]; Win = [int]$c[3] }) }
        }
        $byPid = @{}
        foreach ($r in $rows) { $byPid[$r.Pid] = $r }
        foreach ($r in $rows) { $byWin[$r.Win] = [pscustomobject]@{ E = $r; T = $byPid } }
    }
    $byWin
}

function Test-Orphan($Snap, $Proc, $Msys) {
    $x = $Msys[[int]$Proc.ProcessId]
    if ($x) {
        if ($x.E.Ppid -eq 1) { return -not (Test-ParentAlive $Snap $Proc) }
        return -not $x.T.ContainsKey($x.E.Ppid)
    }
    if ($Proc.ExecutablePath -match '\\usr\\bin\\') { return $false }   # an MSYS stub not in the table: unknown, so not flagged
    -not (Test-ParentAlive $Snap $Proc)
}

# Windows pids of Proc and of its MSYS descendants. taskkill /T misses those,
# because their Windows parents are dead exec stubs.
function Get-KillPids($Proc, $Msys, $Snap) {
    $pids = New-Object System.Collections.Generic.List[int]
    $pids.Add([int]$Proc.ProcessId)
    $x = $Msys[[int]$Proc.ProcessId]
    if ($x) {
        foreach ($e in $x.T.Values) {
            $cur = $e; $n = 0
            while ($cur -and $cur.Ppid -ne 1 -and $n -lt 64) {
                $parent = $x.T[$cur.Ppid]
                if (-not $parent -or -not $Snap[$parent.Win].CreationDate -or
                    $Snap[$cur.Win].CreationDate -le $Snap[$parent.Win].CreationDate) { break }
                if ($cur.Ppid -eq $x.E.Pid) { $pids.Add([int]$e.Win); break }
                $cur = $x.T[$cur.Ppid]; $n++
            }
        }
    }
    @($pids | Select-Object -Unique)
}

# The topmost script process above Proc (the loop to stop), the program above it,
# whether it is orphaned, and every pid to kill to stop it.
function Get-ScriptRoot($Snap, $Proc, $Msys) {
    $cur = $Proc; $hops = 0; $anchor = $null   # anchor: the topmost MSYS process seen
    while ($hops -lt 32) {
        $hops++
        $x = $Msys[[int]$cur.ProcessId]
        if ($x) { $anchor = $cur }
        if ($x -and $x.E.Ppid -ne 1) {
            $pe = $x.T[$x.E.Ppid]
            if ($pe -and $Snap[$pe.Win].CreationDate -and $Snap[$pe.Win].CreationDate -lt $cur.CreationDate) { $cur = $Snap[$pe.Win]; continue }
            break
        }
        $par = $Snap[[int]$cur.ParentProcessId]
        if (-not $par.CreationDate -or $par.CreationDate -ge $cur.CreationDate -or -not (Test-IsInterp $par)) { break }
        $cur = $par
    }
    $app = $null
    $par = $Snap[[int]$cur.ParentProcessId]
    if ($par -and $par.CreationDate -le $cur.CreationDate) { $app = $par }
    $kill = @([int]$cur.ProcessId)
    if ($anchor) { $kill += @(Get-KillPids $anchor $Msys $Snap) }
    [pscustomobject]@{ Root = $cur; App = $app; Orphan = [bool](Test-Orphan $Snap $cur $Msys); Kill = @($kill | Select-Object -Unique) }
}

# Groups of identical orphaned interpreter command lines: the leaked copies of a loop.
function Find-OrphanLoops($Snap, $Msys) {
    $now = Get-Date
    $Snap.Values | Where-Object {
        (Test-IsInterp $_) -and $_.CommandLine -and ($now - $_.CreationDate).TotalMinutes -ge $script:Cfg.OrphanMinAgeMin -and
        (Test-Orphan $Snap $_ $Msys)
    } | Where-Object {
        $cl = $_.CommandLine
        -not ($script:Cfg.OrphanIgnore | Where-Object { $cl -match $_ })
    } | Group-Object { ($_.CommandLine -replace '\s+', ' ').Trim() } |
        Where-Object { $_.Count -ge $script:Cfg.OrphanMinCopies } |
        ForEach-Object {
            $g = @($_.Group | Sort-Object CreationDate)
            [pscustomobject]@{ CommandLine = $_.Name; Procs = $g; Kill = @($g | ForEach-Object { Get-KillPids $_ $Msys $Snap } | Select-Object -Unique) }
        }
}

# One process, as a report records it so that verify can tell it from a later
# process that reused its pid.
function ConvertTo-Target($Snap, [int]$ProcessId, [string]$Role) {
    $p = $Snap[$ProcessId]
    if (-not $p) { return $null }
    [pscustomobject]@{
        pid         = $ProcessId
        created     = $p.CreationDate.ToUniversalTime().ToString('o')
        name        = [string]$p.Name
        commandLine = [string]$p.CommandLine
        role        = $Role
    }
}

#endregion

#region measurements

function Get-DefenderCpuTotal {
    $p = Get-Process -Name MsMpEng -ErrorAction SilentlyContinue
    if ($p) { return $p.CPU }
    $null
}

$script:LastCpu = $null
$script:LastAt = $null
# MsMpEng's CPU since the previous call, in percent of one core.
function Get-DefenderPct {
    $c = Get-DefenderCpuTotal
    $t = Get-Date
    $pct = 0
    if ($null -ne $c -and $null -ne $script:LastCpu -and $c -ge $script:LastCpu) {
        $pct = [math]::Round(($c - $script:LastCpu) / ($t - $script:LastAt).TotalSeconds * 100, 0)
    }
    $script:LastCpu = $c
    $script:LastAt = $t
    $pct
}

function Get-TopCpu([int]$Seconds = 5) {
    $a = @{}
    Get-Process | ForEach-Object { if ($_.CPU) { $a[$_.Id] = $_.CPU } }
    Start-Sleep -Seconds $Seconds
    $svc = @{}
    Get-CimInstance Win32_Service -Filter 'ProcessId > 0' -ErrorAction SilentlyContinue | ForEach-Object { $svc[[int]$_.ProcessId] += @($_.Name) }
    Get-Process | Where-Object { $_.CPU -and $a.ContainsKey($_.Id) } | ForEach-Object {
        [pscustomobject]@{ Pid = $_.Id; Name = $_.Name; CpuPct = [math]::Round(($_.CPU - $a[$_.Id]) / $Seconds * 100, 0); Services = ($svc[$_.Id] -join ',') }
    } | Sort-Object CpuPct -Descending | Select-Object -First 8
}

# Process starts for Seconds, each attributed to the nearest ancestor that was alive
# when the sample began, then grouped by that ancestor's script root.
function Measure-Spawns([int]$Seconds) {
    $before = Get-Snap
    $msys = Get-MsysTable $before
    $q = New-Object 'System.Collections.Concurrent.ConcurrentQueue[object]'
    $sid = 'stormwatch-pst-' + [guid]::NewGuid().ToString('N')
    try {
        Register-CimIndicationEvent -ClassName Win32_ProcessStartTrace -SourceIdentifier $sid -MessageData $q -Action {
            $e = $Event.SourceEventArgs.NewEvent
            $Event.MessageData.Enqueue(@([int]$e.ProcessID, [int]$e.ParentProcessID, [string]$e.ProcessName))
        } -ErrorAction Stop | Out-Null
        Start-Sleep -Seconds $Seconds
    }
    catch { Write-StormLog "spawn sample failed: $_"; return $null }
    finally {
        Unregister-Event -SourceIdentifier $sid -ErrorAction SilentlyContinue
        Get-Job -Name $sid -ErrorAction SilentlyContinue | Remove-Job -Force -ErrorAction SilentlyContinue
    }
    $ev = $q.ToArray()
    $evParent = @{}
    foreach ($e in $ev) { $evParent[$e[0]] = $e[1] }
    $byAnc = @{}
    foreach ($e in $ev) {
        $p = $e[1]; $hops = 0
        while ($hops -lt 64 -and -not $before.ContainsKey($p) -and $evParent.ContainsKey($p)) { $p = $evParent[$p]; $hops++ }
        if (-not $before.ContainsKey($p)) { $p = -1 }
        $byAnc[$p] = 1 + [int]$byAnc[$p]
    }
    $roots = @{}
    foreach ($k in $byAnc.Keys) {
        if ($k -eq -1) { continue }
        $r = Get-ScriptRoot $before $before[$k] $msys
        $rid = [int]$r.Root.ProcessId
        if (-not $roots.ContainsKey($rid)) { $roots[$rid] = [pscustomobject]@{ Info = $r; Count = 0 } }
        $roots[$rid].Count += $byAnc[$k]
    }
    [pscustomobject]@{
        Seconds  = $Seconds
        Total    = $ev.Count
        Rate     = [math]::Round($ev.Count / $Seconds, 1)
        TopNames = @($ev | Group-Object { $_[2] } | Sort-Object Count -Descending | Select-Object -First 8 | ForEach-Object { '{0} x{1}' -f $_.Name, $_.Count })
        Roots    = @($roots.Values | Sort-Object Count -Descending | Select-Object -First 5)
        Snap     = $before
    }
}

function Get-DefenderScanState {
    try {
        $ev = Get-WinEvent -FilterHashtable @{ LogName = 'Microsoft-Windows-Windows Defender/Operational'; Id = 1000, 1001, 1002; StartTime = (Get-Date).AddHours(-24) } -MaxEvents 20 -ErrorAction Stop
        $last = $ev | Sort-Object TimeCreated -Descending | Select-Object -First 1
        if ($last -and $last.Id -eq 1000) {
            $type = if ($last.Message -match 'Scan Type:\s*(.+)') { $Matches[1].Trim() } else { '' }
            $param = if ($last.Message -match 'Scan Parameters:\s*(.+)') { $Matches[1].Trim() } else { '' }
            return "a Defender scan has been running since $($last.TimeCreated) ($type $param)"
        }
    }
    catch { $null = $_ }   # no events in the window is the common case
    $null
}

function Get-StaleTraces {
    $out = & logman.exe query -ets 2>$null
    @($out | Select-String -Pattern '^(WPR_initiated_.+?)\s+Trace\s+Running' |
            ForEach-Object { $_.Matches[0].Groups[1].Value.Trim() } |
            Where-Object { $_ -notmatch 'StormWatch_MpPerf' })
}

function Invoke-DefenderTrace([int]$Seconds) {
    $wprp = Get-ChildItem -LiteralPath 'C:\ProgramData\Microsoft\Windows Defender\Platform' -Recurse -Filter MSFT_MpPerformanceRecording.wprp -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $wprp) { return 'Defender trace profile not found.' }
    $etl = Join-Path ([IO.Path]::GetTempPath()) ('stormwatch-mp-{0:yyyyMMddHHmmss}.etl' -f (Get-Date))
    $inst = 'StormWatch_MpPerf'
    & wpr.exe -cancel -instancename $inst 2>&1 | Out-Null
    try {
        & wpr.exe -start "$($wprp.FullName)!Scans.Light" -filemode -instancename $inst 2>&1 | Out-Null
        Start-Sleep -Seconds $Seconds
        & wpr.exe -stop $etl -instancename $inst 2>&1 | Out-Null
        if (-not (Test-Path -LiteralPath $etl)) { return 'Defender trace did not produce a file.' }
        $r = Get-MpPerformanceReport -Path $etl -TopPaths 8 -TopPathsDepth 4 -TopProcesses 8 -TopExtensions 6 -TopFiles 8
        $fmt = {
            param($rows)
            ($rows | ForEach-Object {
                    $what = if ($_.Path) { $_.Path } elseif ($_.ProcessPath) { $_.ProcessPath } else { $_.Extension }
                    '  {0,6} scans {1,8:N0} ms  {2}' -f $_.Count, $_.TotalDuration.TotalMilliseconds, $what
                }) -join "`n"
        }
        "Top processes whose file activity Defender scanned:`n" + (& $fmt $r.TopProcesses) +
        "`n`nTop paths:`n" + (& $fmt $r.TopPaths) + "`n`nTop files:`n" + (& $fmt $r.TopFiles) +
        "`n`nTop extensions:`n" + (& $fmt $r.TopExtensions)
    }
    catch { "Defender trace failed: $_" }
    finally {
        & wpr.exe -cancel -instancename $inst 2>&1 | Out-Null
        Remove-Item -LiteralPath $etl -ErrorAction SilentlyContinue
    }
}

#endregion

#region alerts

function Show-Toast([string]$Title, [string]$Body, [string]$OpenPath) {
    if ($script:SkipToast) { return }
    try {
        [void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
        [void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
        $esc = { param($s) [Security.SecurityElement]::Escape($s) }
        $uri = if ($OpenPath) { ([Uri]$OpenPath).AbsoluteUri } else { '' }
        $launch = if ($uri) { " activationType=`"protocol`" launch=`"$(& $esc $uri)`"" } else { '' }
        $actions = if ($uri) { "<actions><action content=`"Open report`" activationType=`"protocol`" arguments=`"$(& $esc $uri)`"/></actions>" } else { '' }
        $scen = if ($uri) { ' scenario="reminder"' } else { '' }
        $xml = "<toast$scen$launch><visual><binding template=`"ToastGeneric`"><text>$(& $esc $Title)</text><text>$(& $esc $Body)</text></binding></visual>$actions</toast>"
        $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
        $doc.LoadXml($xml)
        $appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show([Windows.UI.Notifications.ToastNotification]::new($doc))
    }
    catch { Write-StormLog "notification failed: $_" }
}

function Send-Alert([string]$Title, [string]$Body, [string]$ReportPath, [string]$ReportText) {
    Write-StormLog "ALERT: $Title | $Body | $ReportPath"
    Show-Toast $Title $Body $ReportPath
    try {
        if (-not [Diagnostics.EventLog]::SourceExists('StormWatch')) { New-EventLog -LogName Application -Source StormWatch }
        $msg = "$Title`n$Body`nReport: $ReportPath`n`n$ReportText"
        if ($msg.Length -gt 30000) { $msg = $msg.Substring(0, 30000) }
        Write-EventLog -LogName Application -Source StormWatch -EventId 1000 -EntryType Warning -Message $msg
    }
    catch { Write-StormLog "event log failed: $_" }
    if ($script:Cfg.NtfyUrl) {
        try { Invoke-RestMethod -Method Post -Uri $script:Cfg.NtfyUrl -Headers @{ Title = $Title; Priority = 'high' } -Body "$Body`n`n$ReportPath" -TimeoutSec 15 | Out-Null }
        catch { Write-StormLog "ntfy failed: $_" }
    }
}

#endregion

#region reports

function Format-Root($Info, [int]$Count, [double]$Seconds) {
    $p = $Info.Root
    $age = [math]::Floor(((Get-Date) - $p.CreationDate).TotalMinutes)
    $who = if (-not (Test-IsInterp $p)) { 'a program, not a script: never a target' }
    elseif (-not $Info.Orphan -and $Info.App) { "started by $($Info.App.Name) [pid $($Info.App.ProcessId)] $(Get-ShortText $Info.App.CommandLine 140)" }
    else { 'ORPHANED: the process that started it is gone, so nothing reads its output' }
    "- **$([math]::Round($Count / $Seconds, 0))/s** from pid $($p.ProcessId) ($($p.Name), running $age min): ``$(Get-ShortText $p.CommandLine 220)```n  $who"
}

function Get-ScriptInvocation {
    $installed = Join-Path $script:InstallDir 'stormwatch.ps1'
    $path = if (Test-Path -LiteralPath $installed) { $installed } else { $script:ScriptPath }
    "powershell -NoProfile -ExecutionPolicy Bypass -File `"$path`""
}

# Runs every measurement once and writes the report pair. Returns the paths, the
# text and the findings.
function New-Report([string]$Trigger, [double]$DefPct) {
    New-Item -ItemType Directory -Force -Path $script:Reports | Out-Null
    $sec = [int]$script:Cfg.SpawnSampleSec
    # A plain array: a hashtable holding @() inside a List's .Add() call throws
    # "Argument types do not match" in both PowerShell 5.1 and 7.
    $f = @()
    $spawn = Measure-Spawns $sec
    $snap = Get-Snap
    $msys = Get-MsysTable $snap
    $top = Get-TopCpu 5
    $orph = @(Find-OrphanLoops $snap $msys)
    $scan = Get-DefenderScanState
    $traces = @(Get-StaleTraces)

    foreach ($g in $orph) {
        $roots = @($g.Procs | ForEach-Object { [int]$_.ProcessId })
        $targets = @($g.Kill | ForEach-Object { ConvertTo-Target $snap $_ $(if ($roots -contains $_) { 'root' } else { 'descendant' }) } | Where-Object { $_ })
        $f += [pscustomobject]@{
                kind    = 'leak'
                title   = "$($g.Procs.Count) leaked copies of $(Get-ShortText $g.CommandLine 70)"
                text    = "$($g.Procs.Count) identical copies are running, and the process that started each one is gone (started $(($g.Procs | ForEach-Object { $_.CreationDate.ToString('MM-dd HH:mm') }) -join ', ')). A loop restarted without stopping the old copy leaves these behind, and each keeps starting processes that Defender inspects.`n``$(Get-ShortText $g.CommandLine 300)``"
                fix     = '# Use the verified mitigate command above for these leaked copies.'
                targets = $targets
            }
    }
    if ($spawn -and $spawn.Rate -ge $script:Cfg.SpawnRatePerSec) {
        $lines = ($spawn.Roots | ForEach-Object { Format-Root $_.Info $_.Count $sec }) -join "`n"
        # Only a script interpreter is a loop to stop. Explorer, a service or an app that
        # starts a few processes is listed above and is never a target.
        # A driver carries at least a quarter of the storm threshold; a script that starts
        # one process a minute is listed, and is never a target.
        $minCount = [math]::Max(5, $script:Cfg.SpawnRatePerSec / 4) * $sec
        $loops = @($spawn.Roots | Where-Object { (Test-IsInterp $_.Info.Root) -and $_.Count -ge $minCount } | Select-Object -First 3)
        $fix = '# Review the owner and use mitigate with -IncludeOwned only if it should stop.'
        $targets = @(foreach ($r in $loops) {
                $rootPid = [int]$r.Info.Root.ProcessId
                foreach ($k in $r.Info.Kill) {
                    $src = if ($snap.ContainsKey([int]$k)) { $snap } else { $spawn.Snap }
                    ConvertTo-Target $src $k $(if ($k -eq $rootPid) { 'root' } else { 'descendant' })
                }
            }) | Where-Object { $_ }
        $f += [pscustomobject]@{
                kind    = 'spawn'
                title   = "Process-spawn storm: $($spawn.Rate) starts/s"
                text    = "In ${sec}s, $($spawn.Total) processes started ($($spawn.TopNames -join ', ')). Defender inspects every process launch, and folder exclusions do not cover that. Where they come from:`n$lines"
                fix     = "# Stop the loop behind them (kills its whole tree). If a program or an agent session started it, stop it there too, or it starts it again.`n$fix"
                targets = $targets
            }
    }
    if ($scan) {
        $f += [pscustomobject]@{
                kind = 'scan'; title = 'A Defender scan is running'; targets = @()
                text = "$scan. A full or custom scan can hold several cores for hours."
                fix  = "& `"$env:ProgramFiles\Windows Defender\MpCmdRun.exe`" -Scan -Cancel   # or let it finish"
            }
    }
    if ($traces.Count) {
        $insts = $traces | ForEach-Object { if ($_ -match '^WPR_initiated_(.+)_WPR (System|Event) Collector$') { $Matches[1] } } | Select-Object -Unique
        $f += [pscustomobject]@{
                kind = 'trace'; title = "Trace sessions left recording: $($traces.Count)"; targets = @(); sessions = $traces
                text = "ETW sessions still recording: $($traces -join '; '). A forgotten trace makes its providers log every event and grows a file in the temp folder."
                fix  = (@($insts | ForEach-Object { "wpr -cancel -instancename `"$_`"" }) + @($traces | ForEach-Object { "logman stop `"$_`" -ets" })) -join "`n"
            }
    }
    $explained = @($f | Where-Object { $_.kind -in 'spawn', 'leak', 'scan' }).Count
    if ($DefPct -ge $script:Cfg.DefenderCpuPct -and -not $explained) {
        $mpTrace = Invoke-DefenderTrace ([int]$script:Cfg.DefenderTraceSec)
        $f += [pscustomobject]@{
                kind = 'files'; title = 'Defender is busy scanning files'; targets = @()
                text = "No spawn storm, leak or scan explains it. This is what real-time protection scanned in $($script:Cfg.DefenderTraceSec)s:`n``````text`n$mpTrace`n``````"
                fix  = "# Find the program that keeps writing the top paths and files above, and stop or reconfigure it.`n# Only for a trusted folder of data that churns, as a last resort:`n# Add-MpPreference -ExclusionPath 'THAT-FOLDER'"
            }
    }

    $ts = Get-Date -Format 'yyyyMMdd-HHmmss'
    $md = Join-Path $script:Reports "stormwatch-$ts.md"
    $jsonPath = [IO.Path]::ChangeExtension($md, '.json')
    $inv = Get-ScriptInvocation
    $sb = New-Object Text.StringBuilder
    [void]$sb.AppendLine("# StormWatch report $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')`n")
    [void]$sb.AppendLine('> **What this is.** StormWatch is a watchdog on this PC that looks for what keeps Microsoft Defender busy: process-spawn storms, leaked copies of a script loop, a running scan, a trace left recording. It wrote this report. Its reference is `README.md` in its install folder.')
    [void]$sb.AppendLine('>')
    [void]$sb.AppendLine("> **Before you kill anything**, confirm the finding is still real. The processes may have exited, or their pids may belong to new processes:")
    [void]$sb.AppendLine('>')
    [void]$sb.AppendLine("> ``$inv verify `"$jsonPath`"``")
    [void]$sb.AppendLine('>')
    [void]$sb.AppendLine("> Then ``$inv mitigate `"$jsonPath`"`` kills only what verify calls SAFE: a duplicated copy of one script, the same process, still running, with no live parent. ORPHANED (one copy, no live parent) and OWNED (a running program started it) are left alone unless you pass -IncludeOrphaned or -IncludeOwned after checking what they are. PROTECTED (not a script) is never killed.`n")
    [void]$sb.AppendLine("**Trigger:** $Trigger  `n**Defender (MsMpEng) CPU:** $DefPct% of one core ($([Environment]::ProcessorCount) logical CPUs)  `n**Process starts:** $(if ($spawn) { "$($spawn.Rate)/s over $($sec)s" } else { 'not measured' })`n")
    if ($f.Count) {
        [void]$sb.AppendLine('## Findings and mitigation')
        $i = 0
        foreach ($x in $f) {
            $i++
            [void]$sb.AppendLine("`n### $i. $($x.title)`n`n$($x.text)`n`nBy hand, in an elevated PowerShell, after verify:`n`n``````powershell`n$($x.fix)`n```````n")
        }
    }
    else { [void]$sb.AppendLine("## Findings`n`nNothing specific found in this pass. The top CPU users are below; it may have been a short burst.`n") }
    [void]$sb.AppendLine("## Top CPU (5 s sample)`n`n``````text")
    $top | ForEach-Object { [void]$sb.AppendLine(('{0,6}%  {1,-28} pid {2,-7} {3}' -f $_.CpuPct, $_.Name, $_.Pid, $_.Services)) }
    [void]$sb.AppendLine('```')
    if ($spawn -and $spawn.Total) {
        [void]$sb.AppendLine("`n## Process starts`n`n$($spawn.TopNames -join ', ')`n")
        $spawn.Roots | ForEach-Object { [void]$sb.AppendLine((Format-Root $_.Info $_.Count $sec)) }
    }
    [void]$sb.AppendLine("`n---`nStormWatch kills nothing unless AutoKillOrphans is true in config.json. Log: $($script:LogFile)")
    $text = $sb.ToString()
    Set-Content -LiteralPath $md -Value $text -Encoding UTF8
    $doc = [ordered]@{
        tool = 'stormwatch'; schema = $script:SchemaVersion; created = (Get-Date).ToUniversalTime().ToString('o')
        trigger = $Trigger; defenderCpuPct = $DefPct; spawnRate = $(if ($spawn) { $spawn.Rate } else { $null })
        markdown = $md; findings = @($f)
    }
    $doc | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $jsonPath -Encoding UTF8
    [pscustomobject]@{ Path = $md; JsonPath = $jsonPath; Text = $text; Findings = $f }
}

#endregion

#region verify and mitigate

# A report argument is a .json, a .md with a .json beside it, or "latest".
function Resolve-ReportPath([string]$Arg) {
    if (-not $Arg) { return $null }
    if ($Arg -eq 'latest') {
        $l = Get-ChildItem -LiteralPath $script:Reports -Filter 'stormwatch-*.json' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($l) { return $l.FullName }
        return $null
    }
    $p = $Arg
    if ($p -like '*.md') { $p = [IO.Path]::ChangeExtension($p, '.json') }
    if (Test-Path -LiteralPath $p) { return (Resolve-Path -LiteralPath $p).Path }
    $null
}

# The verdict for one recorded process against the live system.
#   GONE      it exited
#   REUSED    a different process now holds the pid: never kill it
#   SAFE      one of several identical copies of a script (a leak finding), still
#             running, and nothing alive started it; or a child of that root
#   ORPHANED  a single script process with nothing alive that started it. A detached
#             background job looks the same, so it is killed only on request
#   OWNED     the same process, and a running program owns it: the person decides
#   PROTECTED the same process, and not a script interpreter: never killed. A program
#             such as Explorer outlives the process that started it, so "no live
#             parent" alone says nothing about it.
function Get-TargetVerdict($Target, $Snap, $Msys, [string]$RootVerdict = '', [string]$Kind = 'leak') {
    $p = $Snap[[int]$Target.pid]
    if (-not $p) { return [pscustomobject]@{ Verdict = 'GONE'; Why = 'it has exited'; Owner = $null } }
    # PowerShell 7's ConvertFrom-Json turns an ISO 8601 string into a DateTime; 5.1 keeps the string.
    $was = if ($Target.created -is [datetime]) { $Target.created.ToUniversalTime() }
    else { [datetime]::Parse([string]$Target.created, $null, [Globalization.DateTimeStyles]::RoundtripKind).ToUniversalTime() }
    $now = $p.CreationDate.ToUniversalTime()
    if ([math]::Abs(($now - $was).Ticks) -ge 10 -or [string]$p.CommandLine -ne [string]$Target.commandLine) {
        return [pscustomobject]@{ Verdict = 'REUSED'; Why = "pid $($Target.pid) now belongs to a different process ($($p.Name), started $($p.CreationDate))"; Owner = $null }
    }
    if ($Target.role -eq 'descendant' -and $RootVerdict -in 'SAFE', 'ORPHANED') { return [pscustomobject]@{ Verdict = $RootVerdict; Why = "a child of the $RootVerdict root above it"; Owner = $null } }
    if (-not (Test-IsInterp $p)) { return [pscustomobject]@{ Verdict = 'PROTECTED'; Why = "$($p.Name) is not a script interpreter; StormWatch never kills it"; Owner = $null } }
    $info = Get-ScriptRoot $Snap $p $Msys
    if ($info.Orphan -and $Kind -eq 'leak') { return [pscustomobject]@{ Verdict = 'SAFE'; Why = 'a leaked copy: the same process, still running, and the process that started it is gone'; Owner = $null } }
    if ($info.Orphan) { return [pscustomobject]@{ Verdict = 'ORPHANED'; Why = 'one copy, and the process that started it is gone. A detached job looks the same: check what it is'; Owner = $null } }
    $owner = if ($info.App) { "$($info.App.Name) [pid $($info.App.ProcessId)] $(Get-ShortText $info.App.CommandLine 120)" } else { 'a live parent' }
    [pscustomobject]@{ Verdict = 'OWNED'; Why = "the same process, and it is still owned by $owner"; Owner = $owner }
}

function Invoke-Verify([string]$Path) {
    $doc = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
    $snap = Get-Snap
    $msys = Get-MsysTable $snap
    $traces = @(Get-StaleTraces)
    $scan = Get-DefenderScanState
    $out = New-Object System.Collections.Generic.List[object]
    # Leak findings first: a pid that is a leaked copy is SAFE in every finding that names it,
    # so one process never reads SAFE in one finding and ORPHANED in the next.
    $leaked = @{}
    foreach ($fd in @($doc.findings | Where-Object { $_.kind -eq 'leak' })) {
        $rv = ''
        foreach ($t in @($fd.targets)) {
            $v = Get-TargetVerdict $t $snap $msys $rv 'leak'
            if ($t.role -eq 'root') { $rv = $v.Verdict }
            if ($v.Verdict -eq 'SAFE') { $leaked[[int]$t.pid] = $true }
        }
    }
    $i = 0
    foreach ($fd in @($doc.findings)) {
        $i++
        $rows = New-Object System.Collections.Generic.List[object]
        $verdict = 'RESOLVED'
        switch ($fd.kind) {
            { $_ -in 'leak', 'spawn' } {
                # Targets are recorded root first, then that root's descendants. A descendant
                # follows the root before it: it is never judged on its own Windows parent,
                # which is a dead exec stub.
                $rootVerdict = ''
                foreach ($t in @($fd.targets)) {
                    $v = Get-TargetVerdict $t $snap $msys $rootVerdict $fd.kind
                    if ($leaked.ContainsKey([int]$t.pid) -and $v.Verdict -in 'ORPHANED', 'OWNED') {
                        $v = [pscustomobject]@{ Verdict = 'SAFE'; Why = 'a leaked copy, named in the leak finding of this report'; Owner = $null }
                    }
                    if ($t.role -eq 'root') { $rootVerdict = $v.Verdict }
                    $rows.Add([pscustomobject]@{ pid = $t.pid; created = $t.created; name = $t.name; role = $t.role; commandLine = $t.commandLine; verdict = $v.Verdict; why = $v.Why; owner = $v.Owner })
                }
                if (@($rows | Where-Object { $_.verdict -eq 'SAFE' }).Count) { $verdict = 'SAFE TO KILL' }
                elseif (@($rows | Where-Object { $_.verdict -eq 'ORPHANED' }).Count) { $verdict = 'ORPHANED' }
                elseif (@($rows | Where-Object { $_.verdict -eq 'OWNED' }).Count) { $verdict = 'OWNED' }
            }
            'trace' { if (@($fd.sessions | Where-Object { $traces -contains $_ }).Count) { $verdict = 'STILL PRESENT' } }
            'scan' { if ($scan) { $verdict = 'STILL PRESENT' } }
            default { $verdict = 'CHECK BY HAND' }
        }
        # ToArray, not @(): @($list) inside a method call's argument throws "Argument types do not match".
        $out.Add([pscustomobject]@{ index = $i; kind = $fd.kind; title = $fd.title; verdict = $verdict; targets = $rows.ToArray() })
    }
    [pscustomobject]@{ report = $Path; checked = (Get-Date).ToUniversalTime().ToString('o'); findings = $out.ToArray() }
}

function Write-Verify($Result) {
    Write-Output "StormWatch verify: $($Result.report)"
    foreach ($fd in $Result.findings) {
        Write-Output ''
        Write-Output "[$($fd.index)] $($fd.kind): $($fd.title)"
        Write-Output "    => $($fd.verdict)"
        foreach ($t in $fd.targets) {
            Write-Output ("    pid {0,-7} {1,-10} {2,-11} {3}" -f $t.pid, $t.verdict, $t.role, $t.why)
            Write-Output ("                {0}" -f (Get-ShortText $t.commandLine 150))
        }
    }
    Write-Output ''
    Write-Output 'SAFE: leaked copies of one script, still running, nothing alive started them. mitigate kills these.'
    Write-Output 'ORPHANED: one script with no live parent. It may be a detached job: read its command line, then -IncludeOrphaned.'
    Write-Output 'OWNED: a running program started it. Stopping it ends work that program does; ask its owner, then -IncludeOwned.'
    Write-Output 'PROTECTED: not a script interpreter (Explorer, a service, an app). Never killed.'
    Write-Output 'GONE or REUSED: nothing to do. Never kill a REUSED pid.'
}

# Live findings make verify exit 1: something is still there to act on.
function Get-VerifyExit($Result) {
    if (@($Result.findings | Where-Object { $_.verdict -in 'SAFE TO KILL', 'ORPHANED', 'OWNED', 'STILL PRESENT' }).Count) { return 1 }
    0
}

# The one rule for what mitigate may kill. PROTECTED, REUSED and GONE never are.
function Test-KillAllowed([string]$Verdict, [bool]$Owned, [bool]$Orphaned) {
    $Verdict -eq 'SAFE' -or ($Owned -and $Verdict -eq 'OWNED') -or ($Orphaned -and $Verdict -eq 'ORPHANED')
}

# Ends the recorded processes and their trees. Every one is pinned before the first ends: a
# shell whose command is stopped exits by itself, and that is this stop too. $Gone gets each
# pinned process that ended, with its verified lifetime, so a late child can be attributed.
function Stop-RecordedTree($Snap, [object[]]$Roots, $Gone) {
    $pinned = @{}
    $order = New-Object System.Collections.Generic.List[int]
    $queue = New-Object System.Collections.Generic.Queue[object]
    foreach ($row in $Roots) { $queue.Enqueue($row) }
    try {
        while ($queue.Count) {
            $row = $queue.Dequeue()
            $id = [int]$row.ProcessId
            if (-not $row.CreationDate -or $pinned.ContainsKey($id) -or $Gone.ContainsKey($id)) { continue }
            $p = $null; $start = $null
            try {
                $p = [Diagnostics.Process]::GetProcessById($id)
                $null = $p.Handle
                $born = $p.StartTime.ToUniversalTime()
                if (-not $p.HasExited -and [math]::Abs(($born - ([datetime]$row.CreationDate).ToUniversalTime()).Ticks) -lt 10) { $start = $born }
            }
            # Gone, or closed to this user (its StartTime then reads as null): not verified, so
            # it is skipped, and the others still end.
            catch { $null = $_ }
            if (-not $start) { if ($p) { $p.Dispose() }; continue }
            $pinned[$id] = @{ Process = $p; Start = $start }
            $order.Add($id)
            foreach ($child in $Snap.Values) {
                if ($child.ParentProcessId -eq $id -and $child.CreationDate -and
                    $child.CreationDate.ToUniversalTime() -gt $start) { $queue.Enqueue($child) }
            }
        }
        # Parents first: a stopped parent cannot start another child.
        foreach ($id in $order) {
            try { $pinned[$id].Process.Kill() }
            catch [InvalidOperationException] { $null = $_ }
            catch [ComponentModel.Win32Exception] { $null = $_ }
        }
        foreach ($id in $order) {
            $p = $pinned[$id].Process
            if ($p.WaitForExit(1000)) { $Gone[$id] = @{ Start = $pinned[$id].Start; End = $p.ExitTime.ToUniversalTime() } }
        }
    }
    finally { foreach ($x in $pinned.Values) { $x.Process.Dispose() } }
}

# Why a process that was to be stopped was left alone.
function Get-SkipReason([int]$ProcessId, $Created) {
    $p = $null
    try {
        $p = [Diagnostics.Process]::GetProcessById($ProcessId)
        if ($p.HasExited) { return 'already_gone' }
        if (-not $Created) { return 'not_verified' }
        $delta = ($p.StartTime.ToUniversalTime() - ([datetime]$Created).ToUniversalTime()).Ticks
        if ([math]::Abs($delta) -ge 10) { return 'pid_reused' }
        return 'not_stopped'
    }
    catch [ArgumentException] { return 'already_gone' }
    catch { return 'not_verified' }
    finally { if ($p) { $p.Dispose() } }
}

function Test-LateChild($Child, $Gone) {
    $life = $Gone[[int]$Child.ParentProcessId]
    if (-not $life -or -not $Child.CreationDate -or $Gone.ContainsKey([int]$Child.ProcessId)) { return $false }
    $born = $Child.CreationDate.ToUniversalTime()
    $born -gt $life.Start -and $born -lt $life.End
}

function Invoke-Mitigate([string]$Path) {
    $doc = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
    $before = Invoke-Verify $Path
    $killed = New-Object System.Collections.Generic.List[object]
    $left = New-Object System.Collections.Generic.List[object]
    $skipped = New-Object System.Collections.Generic.List[object]
    $done = @{}
    $gone = @{}
    $chosen = New-Object System.Collections.Generic.List[object]
    $snap = Get-Snap
    foreach ($fd in $before.findings) {
        foreach ($t in $fd.targets) {
            if ($done.ContainsKey([int]$t.pid)) { continue }
            $done[[int]$t.pid] = $true
            $go = Test-KillAllowed $t.verdict $script:KillOwned $script:KillOrphaned
            if (-not $go) { if ($t.verdict -in 'OWNED', 'ORPHANED') { $left.Add($t) }; continue }
            $chosen.Add($t)
        }
        if ($fd.kind -eq 'trace' -and $fd.verdict -eq 'STILL PRESENT') {
            $src = @($doc.findings)[$fd.index - 1]
            foreach ($s in @($src.sessions)) { & logman.exe stop $s -ets 2>&1 | Out-Null; $killed.Add([pscustomobject]@{ pid = 0; name = $s; verdict = 'trace' }) }
        }
    }
    Stop-RecordedTree $snap @($chosen | ForEach-Object { [pscustomobject]@{ ProcessId = $_.pid; CreationDate = $_.created } }) $gone
    foreach ($t in $chosen) {
        if ($gone.ContainsKey([int]$t.pid)) { $killed.Add($t) }
        else { $skipped.Add([pscustomobject]@{ pid = [int]$t.pid; name = $t.name; reason = (Get-SkipReason $t.pid $t.created) }) }
    }
    # Retain the three sweeps for children forked during cleanup.
    foreach ($round in 1..3) {
        Start-Sleep -Seconds 1
        $snapNow = Get-Snap
        $strays = @($snapNow.Values | Where-Object { Test-LateChild $_ $gone })
        if (-not $strays.Count) { break }
        Stop-RecordedTree $snapNow $strays $gone
        foreach ($p in $strays) {
            if (-not $gone.ContainsKey([int]$p.ProcessId)) { continue }
            $killed.Add([pscustomobject]@{ pid = [int]$p.ProcessId; created = $p.CreationDate; name = $p.Name; verdict = "child of a killed process (round $round)"; commandLine = $p.CommandLine })
        }
    }
    Start-Sleep -Seconds 1
    $alive = @($killed.ToArray() | Where-Object { $_.pid -and (Get-SkipReason $_.pid $_.created) -notin 'already_gone', 'pid_reused' })
    [pscustomobject]@{ report = $Path; killed = $killed.ToArray(); stillAlive = $alive; leftOwned = $left.ToArray(); skipped = $skipped.ToArray() }
}

#endregion

#region the resident loop

function Invoke-Diagnosis([string]$Trigger, [double]$DefPct, [string]$SigHint) {
    Write-StormLog "diagnosing: $Trigger"
    $r = New-Report $Trigger $DefPct
    if (-not $r.Findings.Count) { Write-StormLog "nothing specific found ($($r.Path))"; return }
    $first = $r.Findings[0].title
    if (Test-Cooldown ('diag-' + (Get-Signature ($SigHint + '|' + $first)))) { Write-StormLog "suppressed (cooldown): $first"; return }
    $title = if ($DefPct -ge $script:Cfg.DefenderCpuPct) { "Defender at $DefPct% CPU: $first" } else { "StormWatch: $first" }
    $body = (($r.Findings | Select-Object -First 3 | ForEach-Object { $_.title }) -join ' | ') + '. Open the report; verify before killing.'
    Send-Alert $title $body $r.Path $r.Text
}

function Invoke-OrphanCheck {
    $snap = Get-Snap
    $msys = Get-MsysTable $snap
    foreach ($g in @(Find-OrphanLoops $snap $msys)) {
        $sig = 'orphan-' + (Get-Signature $g.CommandLine)
        if ($script:Cfg.AutoKillOrphans) {
            $gone = @{}
            Stop-RecordedTree $snap @($g.Kill | ForEach-Object { $snap[$_] }) $gone
            $ended = @($g.Procs | Where-Object { $gone.ContainsKey([int]$_.ProcessId) }).Count
            $why = @($g.Procs | Where-Object { -not $gone.ContainsKey([int]$_.ProcessId) } |
                    ForEach-Object { [pscustomobject]@{ Id = $_.ProcessId; Reason = Get-SkipReason $_.ProcessId $_.CreationDate } })
            $note = if ($why.Count) { ", skipped $($why.Count) ($(($why | ForEach-Object { "$($_.Id) $($_.Reason)" }) -join ', '))" } else { '' }
            Write-StormLog "auto-killed $ended leaked copies${note}: $(Get-ShortText $g.CommandLine 200)"
            if ($ended -and -not (Test-Cooldown $sig)) { Send-Alert "Killed $ended leaked loops" (Get-ShortText $g.CommandLine 180) $null '' }
            # A copy that still runs is reported like any leak below.
            if ($ended -or -not @($why | Where-Object { $_.Reason -in 'not_stopped', 'not_verified' }).Count) { continue }
        }
        if (Test-Cooldown $sig) { continue }
        $r = New-Report "leaked copies of a loop: $(Get-ShortText $g.CommandLine 100)" (Get-DefenderPct)
        Send-Alert "$($g.Procs.Count) leaked copies of a script loop" "$(Get-ShortText $g.CommandLine 150). Nothing alive started them. Open the report; verify before killing." $r.Path $r.Text
    }
}

function Invoke-Resident {
    New-Item -ItemType Directory -Force -Path $script:Reports | Out-Null
    # One watchdog at a time: the rule whose breach this tool exists to catch.
    $mutex = New-Object Threading.Mutex($false, 'Global\StormWatch')
    if (-not $mutex.WaitOne(0)) { Write-StormLog 'another StormWatch is running; exiting'; return }
    try { (Get-Process -Id $PID).PriorityClass = 'BelowNormal' } catch { $null = $_ }
    Write-StormLog "started (pid $PID) config: $(($script:Cfg.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }) -join ' ')"
    Get-ChildItem -LiteralPath $script:Reports -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$script:Cfg.ReportRetentionDays) } |
        Remove-Item -ErrorAction SilentlyContinue

    $window = New-Object System.Collections.Generic.Queue[double]
    $need = [math]::Max(2, [int][math]::Floor($script:Cfg.DefenderWindowSec / $script:Cfg.IntervalSec))
    $nextOrphan = (Get-Date).AddMinutes(1)
    $nextSpawn = (Get-Date).AddMinutes(3)
    $nextTrace = (Get-Date).AddMinutes(5)
    $traceSeen = @{}
    [void](Get-DefenderPct)
    while ($true) {
        try {
            Start-Sleep -Seconds $script:Cfg.IntervalSec
            $window.Enqueue((Get-DefenderPct))
            while ($window.Count -gt $need) { [void]$window.Dequeue() }
            $avg = [math]::Round(($window | Measure-Object -Average).Average, 0)
            if ($window.Count -ge $need -and $avg -ge $script:Cfg.DefenderCpuPct) {
                Invoke-Diagnosis "MsMpEng averaged $avg% of one core over $($script:Cfg.DefenderWindowSec)s" $avg 'defender'
                $window.Clear()
                [void](Get-DefenderPct)
            }
            $now = Get-Date
            if ($now -ge $nextOrphan) { $nextOrphan = $now.AddMinutes($script:Cfg.OrphanCheckEveryMin); Invoke-OrphanCheck }
            if ($now -ge $nextSpawn) {
                $nextSpawn = $now.AddMinutes($script:Cfg.SpawnCheckEveryMin)
                $s = Measure-Spawns 10
                if ($s -and $s.Rate -ge $script:Cfg.SpawnRatePerSec) {
                    $hint = if ($s.Roots.Count) { [string]$s.Roots[0].Info.Root.CommandLine } else { '' }
                    Invoke-Diagnosis "process-spawn storm: $($s.Rate) starts/s" (Get-DefenderPct) ('spawn|' + $hint)
                }
            }
            if ($now -ge $nextTrace) {
                $nextTrace = $now.AddMinutes($script:Cfg.TraceCheckEveryMin)
                $cur = @(Get-StaleTraces)
                # Only a session seen on two checks in a row: a live recording is short.
                $stale = @($cur | Where-Object { $traceSeen.ContainsKey($_) })
                $traceSeen = @{}
                $cur | ForEach-Object { $traceSeen[$_] = 1 }
                if ($stale.Count -and -not (Test-Cooldown ('trace-' + (Get-Signature ($stale -join '|'))))) {
                    $r = New-Report "trace sessions left recording: $($stale -join '; ')" (Get-DefenderPct)
                    Send-Alert 'A trace session is still recording' (Get-ShortText ($stale -join '; ') 180) $r.Path $r.Text
                }
            }
        }
        catch { Write-StormLog "loop error: $_"; Start-Sleep -Seconds 30 }
    }
}

#endregion

#region install and status

# Apart from its caller, so that a test can supply the rows.
function Get-ShellRows {
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe' OR Name='pwsh.exe'" -ErrorAction SilentlyContinue
}

# The running watchdog of this installation, but not this process. Stopping the task does
# not always end the PowerShell under it, and a survivor keeps the single-instance lock, so
# a new copy would exit at once. Only a process whose -File argument is the installed script
# is ours; any other one that runs a stormwatch.ps1 is named and left alone.
function Stop-Watchdogs {
    $own = [IO.Path]::GetFullPath((Join-Path $script:InstallDir 'stormwatch.ps1'))
    foreach ($row in @(Get-ShellRows)) {
        if ($row.ProcessId -eq $PID -or [string]$row.CommandLine -notmatch '(?i)\s-f(?:ile)?\s+(?:"([^"]*\bstormwatch\.ps1)"|(\S*\bstormwatch\.ps1))\s+run(?:\s|$)') { continue }
        $file = if ($Matches[1]) { $Matches[1] } else { $Matches[2] }
        # A relative path belongs to a folder this process cannot know.
        $full = if ($file -match '^(?:[A-Za-z]:[\\/]|\\\\)') { [IO.Path]::GetFullPath($file) } else { $file }
        if ($full -ne $own) { Write-Output "skipped pid $($row.ProcessId): it runs $file, not this installation"; continue }
        $gone = @{}
        Stop-RecordedTree @{} @($row) $gone
        if (-not $gone.ContainsKey([int]$row.ProcessId)) {
            Write-Output "skipped pid $($row.ProcessId): $(Get-SkipReason $row.ProcessId $row.CreationDate)"
        }
    }
}

function Install-StormWatch {
    $dir = $script:InstallDir
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $here = Split-Path -Parent $script:ScriptPath
    if ((Resolve-Path -LiteralPath $here).Path.TrimEnd('\') -ne (Resolve-Path -LiteralPath $dir).Path.TrimEnd('\')) {
        Copy-Item -LiteralPath $script:ScriptPath -Destination (Join-Path $dir 'stormwatch.ps1') -Force
        $readme = Join-Path $here 'README.md'
        if (Test-Path -LiteralPath $readme) { Copy-Item -LiteralPath $readme -Destination (Join-Path $dir 'README.md') -Force }
        if ((Get-FileHash -LiteralPath $script:ScriptPath).Hash -ne (Get-FileHash -LiteralPath (Join-Path $dir 'stormwatch.ps1')).Hash) {
            throw "the copy in $dir does not match $($script:ScriptPath)"
        }
    }
    $cfg = Join-Path $dir 'config.json'
    if (-not (Test-Path -LiteralPath $cfg)) { $script:Defaults | ConvertTo-Json | Set-Content -LiteralPath $cfg -Encoding UTF8 }
    New-Item -ItemType Directory -Force -Path (Join-Path $dir 'reports') | Out-Null
    if (-not [Diagnostics.EventLog]::SourceExists('StormWatch')) { New-EventLog -LogName Application -Source StormWatch }

    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $ps = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $conhost = Join-Path $env:WINDIR 'System32\conhost.exe'
    $argLine = "--headless `"$ps`" -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$dir\stormwatch.ps1`" run"
    $action = New-ScheduledTaskAction -Execute $conhost -Argument $argLine -WorkingDirectory $dir
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew -Priority 7
    Stop-ScheduledTask -TaskName $script:TaskName -ErrorAction SilentlyContinue
    Stop-Watchdogs
    Register-ScheduledTask -TaskName $script:TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
        -Description 'StormWatch: finds what keeps Microsoft Defender busy and says what to stop. README.md in its folder.' -Force | Out-Null
    Start-ScheduledTask -TaskName $script:TaskName
    Start-Sleep -Seconds 3
    $state = (Get-ScheduledTask -TaskName $script:TaskName).State
    Write-Output "installed in $dir; task $($script:TaskName): $state"
    if ([string]$state -ne 'Running') { throw "the task is $state, not Running. Read $($script:LogFile)" }
}

function Uninstall-StormWatch {
    Stop-ScheduledTask -TaskName $script:TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $script:TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Stop-Watchdogs
    Write-Output "task $($script:TaskName) removed. The files stay in $($script:InstallDir); delete that folder to remove them."
}

function Get-Status {
    $task = Get-ScheduledTask -TaskName $script:TaskName -ErrorAction SilentlyContinue
    $reports = @(Get-ChildItem -LiteralPath $script:Reports -Filter 'stormwatch-*.md' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 5)
    $log = if (Test-Path -LiteralPath $script:LogFile) { @(Get-Content -LiteralPath $script:LogFile -Tail 8) } else { @() }
    [pscustomobject]@{
        installed = [bool]$task
        state     = $(if ($task) { [string]$task.State } else { 'not installed' })
        folder    = $script:DataDir
        reports   = @($reports | ForEach-Object { $_.FullName })
        log       = $log
    }
}

#endregion

function Write-Help {
    Write-Output @'
stormwatch: finds what keeps Microsoft Defender busy, and says what to stop.

  install            copy to Program Files, register the logon task, start it   (elevated)
  uninstall          remove the task; the folder and its reports stay              (elevated)
  status             task state, the newest reports, the last log lines
  diagnose           measure once now, write a report, show a notification       (elevated)
  verify REPORT      re-check a report against the live system, read only
  mitigate REPORT    kill what verify calls SAFE; -IncludeOrphaned, -IncludeOwned widen it
  run                the resident loop the task runs                              (elevated)
  test-toast         show a test notification

REPORT is a report's .json, its .md, or the word latest. -Json for machine output.
Exit: 0 done or nothing left to act on, 1 failed or a finding is still live, 2 could not run.
README.md beside the script is the whole reference.
'@
}

function Invoke-Main {
    if ($env:OS -ne 'Windows_NT') { Write-Err 'Windows only.'; $script:ExitCode = 2; return }
    Read-Config
    $needAdmin = @('run', 'install', 'uninstall', 'diagnose')
    $cmd = $script:Cmd.ToLowerInvariant()
    if ($needAdmin -contains $cmd -and -not (Test-Elevated)) {
        Write-Err "'$cmd' needs an elevated shell (gsudo, or Run as administrator)."
        $script:ExitCode = 2
        return
    }
    switch ($cmd) {
        'help' { Write-Help }
        'run' { Invoke-Resident }
        'install' { Install-StormWatch }
        'uninstall' { Uninstall-StormWatch }
        'status' {
            $s = Get-Status
            if ($script:JsonOut) { $s | ConvertTo-Json -Depth 4 } else {
                Write-Output "task: $($s.state)   folder: $($s.folder)"
                Write-Output 'newest reports:'; $s.reports | ForEach-Object { Write-Output "  $_" }
                Write-Output 'log:'; $s.log | ForEach-Object { Write-Output "  $_" }
            }
            if ($s.state -ne 'Running') { $script:ExitCode = 1 }
        }
        'diagnose' {
            [void](Get-DefenderPct); Start-Sleep -Seconds 5
            $pct = Get-DefenderPct
            $r = New-Report 'manual diagnose' $pct
            $t = if ($r.Findings.Count) { $r.Findings[0].title } else { 'nothing specific found' }
            Show-Toast "StormWatch: $t" "Defender $pct% CPU. Open the report; verify before killing." $r.Path
            if ($script:JsonOut) { [pscustomobject]@{ markdown = $r.Path; json = $r.JsonPath; findings = $r.Findings.Count } | ConvertTo-Json }
            else { Write-Output $r.Path; Write-Output $r.JsonPath }
        }
        { $_ -in 'verify', 'mitigate' } {
            $path = Resolve-ReportPath $script:ReportArg
            if (-not $path) { Write-Err "no report at '$($script:ReportArg)'. Pass a report's .json or .md, or the word latest."; $script:ExitCode = 2; return }
            if ($cmd -eq 'verify') {
                $v = Invoke-Verify $path
                if ($script:JsonOut) { $v | ConvertTo-Json -Depth 6 } else { Write-Verify $v }
                $script:ExitCode = Get-VerifyExit $v
            }
            else {
                $m = Invoke-Mitigate $path
                if ($script:JsonOut) { $m | ConvertTo-Json -Depth 6 }
                else {
                    Write-Output "killed $(@($m.killed).Count): $(($m.killed | ForEach-Object { "$($_.pid) $($_.name)" }) -join ', ')"
                    if (@($m.stillAlive).Count) { Write-Output "STILL ALIVE: $(($m.stillAlive | ForEach-Object { $_.pid }) -join ', ')" }
                    if (@($m.skipped).Count) { Write-Output "skipped: $(($m.skipped | ForEach-Object { "$($_.pid) $($_.name) $($_.reason)" }) -join ', ')" }
                    if (@($m.leftOwned).Count) { Write-Output "left alone (ORPHANED or OWNED; check them first): $(($m.leftOwned | ForEach-Object { "$($_.pid) $($_.verdict) $(Get-ShortText $_.commandLine 80)" }) -join '; ')" }
                }
                $open = @($m.skipped | Where-Object { $_.reason -in 'not_stopped', 'not_verified' })
                if (@($m.stillAlive).Count -or @($m.leftOwned).Count -or $open.Count) { $script:ExitCode = 1 }
            }
        }
        'test-toast' { Show-Toast 'StormWatch test' 'Notifications work. Click to open the reports folder.' $script:Reports }
        default { Write-Err "unknown command '$($script:Cmd)'. Run: stormwatch.ps1 help"; $script:ExitCode = 2 }
    }
}

# Dot-sourcing loads the functions without running a command; the suite uses that.
if ($MyInvocation.InvocationName -ne '.') {
    try { Invoke-Main }
    catch {
        Write-Err $_.Exception.Message
        if ($script:ExitCode -ne 2) { $script:ExitCode = 1 }
    }
    exit $script:ExitCode
}
