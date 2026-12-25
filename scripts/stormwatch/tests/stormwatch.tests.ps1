#Requires -Version 5.1
<#
.SYNOPSIS
    The suite for stormwatch.ps1.

.DESCRIPTION
    WHAT GOES WRONG WITHOUT IT. StormWatch tells a person, or an agent with no
    other context, which processes are safe to kill. A wrong "orphaned" kills a
    loop a live program still reads; a missed pid reuse kills an unrelated
    process. Both look like success from the outside.

    Unit cases dot-source the script, which loads its functions without running a
    command, and feed it process tables built here. The stop cases start their own
    ping.exe stand-ins and point every process table at them alone. Command cases run the script through its own process and read the
    exit code before the output.

.EXAMPLE
    pwsh -NoProfile -File scripts/stormwatch/tests/stormwatch.tests.ps1

.NOTES
    Exit codes: 0 every case passed, 1 a case failed, 2 it could not run.
    The last line is a fixed summary: cases=N passed=N failed=N skipped=N

    SPDX-License-Identifier: 0BSD
#>
[CmdletBinding()]
param([string]$Script)

$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { [Console]::Error.WriteLine('stormwatch tests: Windows only.'); exit 2 }
if (-not $Script) { $Script = Join-Path (Split-Path -Parent $PSScriptRoot) 'stormwatch.ps1' }
if (-not (Test-Path -LiteralPath $Script)) { [Console]::Error.WriteLine("stormwatch tests: no script at $Script"); exit 2 }

. $Script

$script:Pass = 0; $script:Fail = 0; $script:Skip = 0
function Assert-Case([string]$Name, [bool]$Ok, [string]$Detail = '') {
    if ($Ok) { $script:Pass++; Write-Output "ok    $Name" }
    else { $script:Fail++; Write-Output "FAIL  $Name $Detail" }
}

# An error that leaves a block skips the cases behind it. It is a failure, not silence.
trap { $script:Fail++; Write-Output "FAIL  unexpected error, line $($_.InvocationInfo.ScriptLineNumber): $_"; continue }

$t0 = (Get-Date).AddHours(-2)
function New-Proc([int]$ProcessId, [int]$Parent, [string]$Name, [string]$Cmd, [int]$AgeMin, [string]$Exe = '') {
    [pscustomobject]@{ ProcessId = $ProcessId; ParentProcessId = $Parent; Name = $Name; CommandLine = $Cmd
        CreationDate = (Get-Date).AddMinutes(-$AgeMin); ExecutablePath = $Exe }
}
function New-Snap([object[]]$Procs) { $h = @{}; foreach ($p in $Procs) { $h[[int]$p.ProcessId] = $p }; $h }
# An MSYS table: rows of msys pid, msys ppid, Windows pid.
function New-Msys([object[]]$Rows) {
    $byPid = @{}; $byWin = @{}
    foreach ($r in $Rows) { $byPid[$r[0]] = [pscustomobject]@{ Pid = $r[0]; Ppid = $r[1]; Win = $r[2] } }
    foreach ($e in $byPid.Values) { $byWin[$e.Win] = [pscustomobject]@{ E = $e; T = $byPid } }
    $byWin
}
$usr = 'C:\Tools\Git\usr\bin\bash.exe'
$noMsys = @{}

# --- orphan, native processes
$app = New-Proc 100 4 'agent.exe' 'agent.exe' 120
$live = New-Proc 101 100 'node.exe' 'node loop.js' 60
$dead = New-Proc 102 999 'node.exe' 'node loop.js' 60
$reuse = New-Proc 103 104 'node.exe' 'node loop.js' 60
$young = New-Proc 104 4 'notepad.exe' 'notepad' 1
$s = New-Snap @($app, $live, $dead, $reuse, $young)
Assert-Case 'orphan-native: a live parent is not orphaned' (-not (Test-Orphan $s $live $noMsys))
Assert-Case 'orphan-native: a missing parent is orphaned' ([bool](Test-Orphan $s $dead $noMsys))
Assert-Case 'orphan-native: a parent younger than its child is a reused pid' ([bool](Test-Orphan $s $reuse $noMsys))

# --- orphan, MSYS processes: Windows parents are dead exec stubs, the msys table decides
$wrap = New-Proc 200 100 'bash.exe' 'C:\Tools\Git\bin\bash.exe -c "./loop.sh"' 32 'C:\Tools\Git\bin\bash.exe'
$top = New-Proc 201 200 'bash.exe' 'bash -c ./loop.sh' 31 $usr
$loop = New-Proc 202 777 'bash.exe' 'bash ./loop.sh' 30 $usr
$kid = New-Proc 203 778 'bash.exe' 'bash ./work.sh' 0 $usr
$leak1 = New-Proc 210 779 'bash.exe' 'bash ./loop.sh' 90 $usr
$leak2 = New-Proc 211 780 'bash.exe' 'bash ./loop.sh' 60 $usr
$stub = New-Proc 220 781 'bash.exe' 'bash' 30 $usr
$s2 = New-Snap @($app, $wrap, $top, $loop, $kid, $leak1, $leak2, $stub)
$m2 = New-Msys @(@(5001, 1, 201), @(5002, 5001, 202), @(5003, 5002, 203), @(5010, 4999, 210), @(5011, 4998, 211))
Assert-Case 'orphan-msys: a loop whose msys parent lives is not orphaned, though its Windows parent is gone' (-not (Test-Orphan $s2 $loop $m2))
Assert-Case 'orphan-msys: ppid 1 with a live native parent is not orphaned' (-not (Test-Orphan $s2 $top $m2))
Assert-Case 'orphan-msys: an msys parent missing from the table is orphaned' ([bool](Test-Orphan $s2 $leak1 $m2))
Assert-Case 'orphan-msys: a stub not in the table is never flagged' (-not (Test-Orphan $s2 $stub $m2))

# --- the root of a loop, its owner, and what to kill
$r = Get-ScriptRoot $s2 $kid $m2
Assert-Case 'root: climbs the msys chain to the native wrapper' ($r.Root.ProcessId -eq 200) "root=$($r.Root.ProcessId)"
Assert-Case 'root: the owner is the program above the wrapper' ($r.App -and $r.App.ProcessId -eq 100)
Assert-Case 'root: an owned loop is not orphaned' (-not $r.Orphan)
Assert-Case 'root: the kill list holds the msys children taskkill /T cannot reach' ((@(200, 201, 202, 203) | Where-Object { $r.Kill -notcontains $_ }).Count -eq 0) "kill=$($r.Kill -join ',')"
$rl = Get-ScriptRoot $s2 $leak1 $m2
Assert-Case 'root: a leaked copy is its own root and orphaned' ($rl.Root.ProcessId -eq 210 -and $rl.Orphan)

$lifetime = @{ 778 = @{ Start = $kid.CreationDate.ToUniversalTime().AddMinutes(-1); End = $kid.CreationDate.ToUniversalTime().AddMinutes(1) } }
Assert-Case 'sweep: a child born during the verified lifetime counts' (Test-LateChild $kid $lifetime)
$lifetime[778].End = $kid.CreationDate.ToUniversalTime().AddSeconds(-1)
Assert-Case 'sweep: a child of a replacement process is safe' (-not (Test-LateChild $kid $lifetime))
$kid.CreationDate = $loop.CreationDate.AddMinutes(-1)
Assert-Case 'msys: a child older than its parent is not selected' ((Get-KillPids $top $m2 $s2) -notcontains 203)
$kid.CreationDate = Get-Date

# --- leaked copies
$script:Cfg.OrphanMinAgeMin = 10; $script:Cfg.OrphanMinCopies = 2; $script:Cfg.OrphanIgnore = @()
$g = @(Find-OrphanLoops $s2 $m2)
Assert-Case 'leaks: two old orphaned copies of one command line make one group' ($g.Count -eq 1 -and $g[0].Procs.Count -eq 2) "groups=$($g.Count)"
Assert-Case 'leaks: the owned loop with the same command line is not in it' ($g.Count -eq 1 -and ($g[0].Procs | Where-Object { $_.ProcessId -eq 202 }).Count -eq 0)
$script:Cfg.OrphanIgnore = @('loop\.sh')
Assert-Case 'leaks: OrphanIgnore removes a command line' (@(Find-OrphanLoops $s2 $m2).Count -eq 0)
$script:Cfg.OrphanIgnore = @(); $script:Cfg.OrphanMinAgeMin = 100
Assert-Case 'leaks: copies younger than OrphanMinAgeMin are not flagged' (@(Find-OrphanLoops $s2 $m2).Count -eq 0)
$script:Cfg.OrphanMinAgeMin = 10; $script:Cfg.OrphanMinCopies = 3
Assert-Case 'leaks: fewer copies than OrphanMinCopies are not flagged' (@(Find-OrphanLoops $s2 $m2).Count -eq 0)
$script:Cfg.OrphanMinCopies = 2

# --- verdicts: a recorded process against the live table
$tg = ConvertTo-Target $s2 210 'root'
Assert-Case 'verdict: the same orphaned process is SAFE' ((Get-TargetVerdict $tg $s2 $m2).Verdict -eq 'SAFE')
$owned = ConvertTo-Target $s2 202 'root'
Assert-Case 'verdict: a process a live program owns is OWNED' ((Get-TargetVerdict $owned $s2 $m2).Verdict -eq 'OWNED')
$gone = [pscustomobject]@{ pid = 4242; created = (Get-Date).ToUniversalTime().ToString('o'); commandLine = 'x'; role = 'root' }
Assert-Case 'verdict: a pid not running is GONE' ((Get-TargetVerdict $gone $s2 $m2).Verdict -eq 'GONE')
$moved = [pscustomobject]@{ pid = 210; created = $t0.ToUniversalTime().ToString('o'); commandLine = 'bash ./loop.sh'; role = 'root' }
Assert-Case 'verdict: a pid with another start time is REUSED, never SAFE' ((Get-TargetVerdict $moved $s2 $m2).Verdict -eq 'REUSED')
$other = ConvertTo-Target $s2 210 'root'; $other.commandLine = 'bash ./something-else.sh'
Assert-Case 'verdict: a pid with another command line is REUSED' ((Get-TargetVerdict $other $s2 $m2).Verdict -eq 'REUSED')
$asDate = ConvertTo-Target $s2 210 'root'; $asDate.created = [datetime]::Parse($asDate.created, $null, [Globalization.DateTimeStyles]::RoundtripKind)
Assert-Case 'verdict: a start time PowerShell 7 read back as a DateTime still matches' ((Get-TargetVerdict $asDate $s2 $m2).Verdict -eq 'SAFE')

# --- a program that outlives its parent is never SAFE. Explorer's parent exits at sign-in,
#     and the first live run of verify called it SAFE TO KILL.
$shell = New-Proc 300 888 'explorer.exe' 'C:\Windows\Explorer.EXE' 120 'C:\Windows\explorer.exe'
$s3 = New-Snap @($shell, $leak1)
Assert-Case 'orphan-native: Explorer with a dead parent reads as orphaned by the parent rule alone' ([bool](Test-Orphan $s3 $shell $noMsys))
$ex = ConvertTo-Target $s3 300 'root'
Assert-Case 'verdict: an orphaned non-interpreter is PROTECTED, never SAFE' ((Get-TargetVerdict $ex $s3 $m2).Verdict -eq 'PROTECTED')
Assert-Case 'verdict: a PROTECTED root stays PROTECTED as a descendant of nothing safe' ((Get-TargetVerdict ([pscustomobject]@{ pid = 300; created = $ex.created; commandLine = $ex.commandLine; role = 'descendant' }) $s3 $m2 '').Verdict -eq 'PROTECTED')
$kidT = ConvertTo-Target $s2 203 'descendant'
Assert-Case 'verdict: a descendant after a SAFE root is SAFE' ((Get-TargetVerdict $kidT $s2 $m2 'SAFE').Verdict -eq 'SAFE')
Assert-Case 'verdict: a descendant after an ORPHANED root is ORPHANED' ((Get-TargetVerdict $kidT $s2 $m2 'ORPHANED' 'spawn').Verdict -eq 'ORPHANED')
Assert-Case 'verdict: a descendant after an OWNED root is judged alone' ((Get-TargetVerdict $kidT $s2 $m2 'OWNED').Verdict -eq 'OWNED')
# One orphaned script with no twin can be a detached job a person started on purpose. The
# first live mitigate killed such a monitor, because it was in a spawn finding's top three.
Assert-Case 'verdict: one orphaned script in a spawn finding is ORPHANED, not SAFE' ((Get-TargetVerdict $tg $s2 $m2 '' 'spawn').Verdict -eq 'ORPHANED')
Assert-Case 'mitigate: SAFE may be killed' (Test-KillAllowed 'SAFE' $false)
Assert-Case 'mitigate: OWNED only with -IncludeOwned' ((-not (Test-KillAllowed 'OWNED' $false)) -and (Test-KillAllowed 'OWNED' $true))
Assert-Case 'mitigate: ORPHANED only with -IncludeOrphaned' ((-not (Test-KillAllowed 'ORPHANED' $true $false)) -and (Test-KillAllowed 'ORPHANED' $false $true))
Assert-Case 'mitigate: PROTECTED, REUSED and GONE never, with every flag' (-not ((Test-KillAllowed 'PROTECTED' $true $true) -or (Test-KillAllowed 'REUSED' $true $true) -or (Test-KillAllowed 'GONE' $true $true)))

# --- verify's exit, and report paths
Assert-Case 'verify-exit: a SAFE TO KILL finding exits 1' ((Get-VerifyExit ([pscustomobject]@{ findings = @([pscustomobject]@{ verdict = 'SAFE TO KILL' }) })) -eq 1)
Assert-Case 'verify-exit: an ORPHANED finding exits 1' ((Get-VerifyExit ([pscustomobject]@{ findings = @([pscustomobject]@{ verdict = 'ORPHANED' }) })) -eq 1)
Assert-Case 'verify-exit: only RESOLVED findings exit 0' ((Get-VerifyExit ([pscustomobject]@{ findings = @([pscustomobject]@{ verdict = 'RESOLVED' }) })) -eq 0)

# --- stops: only the process that was recorded, and an answer that says what happened
$ping = Join-Path ([Environment]::SystemDirectory) 'PING.EXE'
function Start-Standin {
    $psi = New-Object Diagnostics.ProcessStartInfo $ping, '-n 40 127.0.0.1'
    $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true; $psi.RedirectStandardOutput = $true
    [Diagnostics.Process]::Start($psi)
}
function New-Row($Proc, [string]$Cmd, [int]$SkewSec = 0) {
    [pscustomobject]@{ ProcessId = $Proc.Id; ParentProcessId = 0; Name = 'powershell.exe'; CommandLine = $Cmd
        CreationDate = $Proc.StartTime.AddSeconds($SkewSec); ExecutablePath = '' }
}
$a = Start-Standin; $b = Start-Standin; $c = Start-Standin; $d = Start-Standin
try {
    & {
        $script:InstallDir = 'C:\Program Files\StormWatch'
        $mine = 'powershell.exe -NoProfile -File "C:\Program Files\StormWatch\stormwatch.ps1" run'
        $rows = @(
            (New-Row $a $mine -5)
            (New-Row $b 'powershell.exe -NoProfile -File "C:\Program Files\StormWatch-dev\stormwatch.ps1" run')
            (New-Row $c 'powershell.exe -NoProfile -Command "code C:\src\stormwatch.ps1"')
            (New-Row $d $mine))
        function Get-CimInstance { $rows }
        $script:said = (Stop-Watchdogs | Out-String)
    }
    [void]$d.WaitForExit(3000)
    Assert-Case 'watchdog: the installed one is stopped' $d.HasExited
    Assert-Case 'watchdog: a process that took over the pid is spared' (-not $a.HasExited)
    Assert-Case 'watchdog: a copy that runs from another folder is spared' (-not $b.HasExited)
    Assert-Case 'watchdog: a process that only names the script is spared' (-not $c.HasExited)
    Assert-Case 'watchdog: the spared ones are named as skipped' ($said -match "skipped pid $($a.Id)\b" -and $said -match "skipped pid $($b.Id)\b") $said
}
finally { foreach ($p in $a, $b, $c, $d) { if (-not $p.HasExited) { $p.Kill() } } }

$a = Start-Standin; $b = Start-Standin
try {
    $script:logged = @(); $script:alerts = @()
    & {
        $bad = New-Row $a 'bash ./loop.sh' -5; $good = New-Row $b 'bash ./loop.sh'
        $table = New-Snap @($bad, $good)
        $script:group = [pscustomobject]@{ CommandLine = 'bash ./loop.sh'; Procs = @($bad, $good); Kill = @($a.Id, $b.Id) }
        function Get-Snap { $table }
        function Get-MsysTable { @{} }
        function Find-OrphanLoops { $script:group }
        function Test-Cooldown { $false }
        function Write-StormLog([string]$Message) { $script:logged += $Message }
        function Send-Alert($Title) { $script:alerts += $Title }
        $script:Cfg.AutoKillOrphans = $true
        try { Invoke-OrphanCheck } finally { $script:Cfg.AutoKillOrphans = $false }
    }
    Assert-Case 'auto-kill: a stale copy is spared and the live one ends' (-not $a.HasExited -and $b.WaitForExit(3000))
    Assert-Case 'auto-kill: only the copy that ended counts' ($alerts -join ';' -eq 'Killed 1 leaked loops') ($alerts -join ';')
    Assert-Case 'auto-kill: the log names the skipped copy and why' ([bool]($logged -match "auto-killed 1 .*skipped.*$($a.Id) pid_reused")) ($logged -join ';')
}
finally { foreach ($p in $a, $b) { if (-not $p.HasExited) { $p.Kill() } } }

$a = Start-Standin; $b = Start-Standin
$rep = [IO.Path]::GetTempFileName()
try {
    & {
        Set-Content -LiteralPath $rep -Value '{ "findings": [] }' -Encoding UTF8
        $table = New-Snap @((New-Row $a 'x'), (New-Row $b 'x'))
        $targets = @(
            [pscustomobject]@{ pid = $a.Id; name = 'x'; commandLine = 'x'; verdict = 'SAFE'; created = $a.StartTime.AddSeconds(-5) }
            [pscustomobject]@{ pid = $b.Id; name = 'x'; commandLine = 'x'; verdict = 'SAFE'; created = $b.StartTime })
        function Get-Snap { $table }
        function Invoke-Verify { [pscustomobject]@{ findings = @([pscustomobject]@{ kind = 'leak'; verdict = 'SAFE TO KILL'; index = 1; targets = $targets }) } }
        $script:mit = Invoke-Mitigate $rep
    }
    Assert-Case 'mitigate: a target that is another process now is spared' (-not $a.HasExited -and $b.WaitForExit(3000))
    Assert-Case 'mitigate: killed holds only what was stopped' (@($mit.killed).Count -eq 1 -and $mit.killed[0].pid -eq $b.Id)
    Assert-Case 'mitigate: the spared target is in skipped, with a reason' (@($mit.skipped).Count -eq 1 -and $mit.skipped[0].pid -eq $a.Id -and $mit.skipped[0].reason -eq 'pid_reused')
}
finally { Remove-Item -LiteralPath $rep -Force; foreach ($p in $a, $b) { if (-not $p.HasExited) { $p.Kill() } } }

# A shell whose command is stopped exits by itself. It was stopped too, and counts.
$shells = @(1..4 | ForEach-Object {
        $psi = New-Object Diagnostics.ProcessStartInfo 'powershell.exe', "-NoProfile -Command $ping -n 40 127.0.0.1"
        $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true; $psi.RedirectStandardOutput = $true
        [Diagnostics.Process]::Start($psi)
    })
$rep = [IO.Path]::GetTempFileName()
$pings = @()
try {
    $ids = @($shells | ForEach-Object { $_.Id })
    $until = (Get-Date).AddSeconds(10)
    do {
        Start-Sleep -Milliseconds 200
        $rows = @(Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -in $ids -or $_.ParentProcessId -in $ids })
    } until (@($rows | Where-Object { $_.Name -eq 'PING.EXE' }).Count -eq 4 -or (Get-Date) -gt $until)
    $pings = @($rows | Where-Object { $_.Name -eq 'PING.EXE' } | ForEach-Object { [Diagnostics.Process]::GetProcessById($_.ProcessId) })
    foreach ($x in $pings) { $null = $x.Handle }
    $script:logged = @(); $script:alerts = @()
    & {
        # The first two through the automatic kill, the others through mitigate, child first.
        # The first shell also has a child that this user cannot open. Its recorded time is not
        # the real one, so no user can stop it here. It must not keep the others from ending.
        $closed = [pscustomobject]@{ ProcessId = (Get-Process services).Id; ParentProcessId = $ids[0]; Name = 'services.exe'; CommandLine = $null; CreationDate = Get-Date }
        $table = New-Snap ($rows + $closed)
        $script:group = [pscustomobject]@{ CommandLine = 'cmd'; Procs = @($ids[0..1] | ForEach-Object { $table[$_] }); Kill = @($ids[0..1]) }
        $script:targets = @($rows | Where-Object { $_.ProcessId -in $ids[2..3] -or $_.ParentProcessId -in $ids[2..3] } | Sort-Object { $_.Name -ne 'PING.EXE' } |
                ForEach-Object { [pscustomobject]@{ pid = $_.ProcessId; name = $_.Name; commandLine = 'x'; verdict = 'SAFE'; created = $_.CreationDate } })
        Set-Content -LiteralPath $rep -Value '{ "findings": [] }' -Encoding UTF8
        function Get-Snap { $table }
        function Get-MsysTable { @{} }
        function Find-OrphanLoops { $script:group }
        function Test-Cooldown { $false }
        function Write-StormLog([string]$Message) { $script:logged += $Message }
        function Send-Alert($Title) { $script:alerts += $Title }
        function Invoke-Verify { [pscustomobject]@{ findings = @([pscustomobject]@{ kind = 'leak'; verdict = 'SAFE TO KILL'; index = 1; targets = $targets }) } }
        $script:Cfg.AutoKillOrphans = $true
        try { Invoke-OrphanCheck } finally { $script:Cfg.AutoKillOrphans = $false }
        $script:mit = Invoke-Mitigate $rep
    }
    Assert-Case 'auto-kill: shells that end with their command count' ($alerts -join ';' -eq 'Killed 2 leaked loops') "$($logged -join ';') / $($alerts -join ';')"
    Assert-Case 'mitigate: shells that end with their command count' (@($mit.killed).Count -eq $targets.Count -and -not @($mit.skipped).Count) "killed=$(@($mit.killed).Count) skipped=$(@($mit.skipped | ForEach-Object { "$($_.name) $($_.reason)" }) -join ',')"
    Assert-Case 'stops: a whole tree is gone' ($pings.Count -eq 4 -and -not @($shells + $pings | Where-Object { -not $_.WaitForExit(3000) }).Count)
}
finally { Remove-Item -LiteralPath $rep -Force; foreach ($x in $shells + $pings) { if (-not $x.HasExited) { $x.Kill() } } }

# --- the commands, each through its own process
$tmp = Join-Path ([IO.Path]::GetTempPath()) ('stormwatch-tests-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp | Out-Null
$host5 = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
function Invoke-Tool([string[]]$ToolArgs) {
    $out = & $host5 -NoProfile -ExecutionPolicy Bypass -File $Script @ToolArgs 2>&1
    [pscustomobject]@{ Code = $LASTEXITCODE; Out = ($out | Out-String) }
}
try {
    $h = Invoke-Tool @('help')
    Assert-Case 'cli: help exits 0 and names verify' ($h.Code -eq 0 -and $h.Out -match 'verify REPORT') "code=$($h.Code)"
    $u = Invoke-Tool @('no-such-command')
    Assert-Case 'cli: an unknown command exits 2' ($u.Code -eq 2) "code=$($u.Code)"
    $n = Invoke-Tool @('verify', (Join-Path $tmp 'missing.json'))
    Assert-Case 'cli: verify with no report exits 2' ($n.Code -eq 2) "code=$($n.Code)"

    $md = Join-Path $tmp 'stormwatch-test.md'
    Set-Content -LiteralPath $md -Value '# test' -Encoding UTF8
    $fake = [ordered]@{ tool = 'stormwatch'; schema = 1; findings = @([ordered]@{ kind = 'leak'; title = 'two leaked copies'; targets = @(
                [ordered]@{ pid = 4194300; created = (Get-Date).AddDays(-1).ToUniversalTime().ToString('o'); name = 'bash.exe'; commandLine = 'bash ./gone.sh'; role = 'root' }) }) }
    $fake | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath ([IO.Path]::ChangeExtension($md, '.json')) -Encoding UTF8
    $v = Invoke-Tool @('verify', $md)
    Assert-Case 'cli: verify reads the .json beside a .md, finds the process GONE, and exits 0' ($v.Code -eq 0 -and $v.Out -match 'GONE' -and $v.Out -match 'RESOLVED') "code=$($v.Code)"
    $vj = Invoke-Tool @('verify', $md, '-Json')
    $parsed = $null
    try { $parsed = $vj.Out | ConvertFrom-Json } catch { $null = $_ }
    Assert-Case 'cli: verify -Json prints one JSON document' ($vj.Code -eq 0 -and $parsed -and $parsed.findings[0].verdict -eq 'RESOLVED') "code=$($vj.Code)"
    $mi = Invoke-Tool @('mitigate', $md)
    Assert-Case 'cli: mitigate on a resolved report kills nothing and exits 0' ($mi.Code -eq 0 -and $mi.Out -match 'killed 0') "code=$($mi.Code) out=$($mi.Out)"

    if (Test-Elevated) { $script:Skip++; Write-Output 'skip  cli: diagnose refuses an unelevated shell (this shell is elevated)' }
    else {
        $d = Invoke-Tool @('diagnose')
        Assert-Case 'cli: diagnose refuses an unelevated shell with exit 2' ($d.Code -eq 2) "code=$($d.Code)"
    }
}
finally { Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }

$cases = $script:Pass + $script:Fail + $script:Skip
Write-Output ("cases={0} passed={1} failed={2} skipped={3}" -f $cases, $script:Pass, $script:Fail, $script:Skip)
if ($script:Fail) { exit 1 }
exit 0
