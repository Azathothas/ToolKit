# gc_profile launcher for PowerShell (Windows, or pwsh anywhere).
# Runs this checkout through uv: a uv-managed CPython and the exact versions in
# uv.lock (--frozen), so nothing depends on the Python on PATH. Arguments pass
# through as typed (an unquoted a,b, which PowerShell makes an array, as a,b); the
# exit code is gc_profile's.
# SPDX-License-Identifier: 0BSD
$ErrorActionPreference = 'Stop'
# PowerShell parses an unquoted a,b as an array: pwsh 7.3+ would hand its items to uv as separate words
# (--profiles a b), 5.1 and Legacy mode joined with a space. Put the comma back, for every code path below.
$passed = @(foreach ($word in $args) { if ($word -is [array]) { $word -join ',' } else { $word } })
# uv itself, not a .cmd/.bat shim in front of it: cmd.exe would run the shim, and its quote state flips at
# every " in an argument, so a & or | there would split the command line. A shim alone is used only while
# no argument holds a character cmd.exe acts on.
# (On Windows only uv.exe counts: an extensionless uv, such as a script for Git Bash, is no program there.)
$found = @(Get-Command uv -CommandType Application -All -ErrorAction SilentlyContinue)
$windows = $env:OS -eq 'Windows_NT'
$uv = $found | Where-Object { if ($windows) { $_.Extension -eq '.exe' } else { $_.Extension -notin '.cmd', '.bat' } } |
    Select-Object -First 1
$shims = @($found | Where-Object { $_.Extension -in '.cmd', '.bat' })
# Not on PATH (a logon task's or a service's minimal PATH): where uv's installer puts it, as the sh launcher
# looks: $XDG_BIN_HOME, then ~/.local/bin and ~/.cargo/bin (~ is %USERPROFILE% on Windows).
if (-not $uv) {
    $home_ = if ($windows -and $env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
    $name = if ($windows) { 'uv.exe' } else { 'uv' }
    foreach ($folder in @($env:XDG_BIN_HOME, (Join-Path $home_ '.local/bin'), (Join-Path $home_ '.cargo/bin'))) {
        if (-not $folder) { continue }
        $uv = Get-Command (Join-Path $folder $name) -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($uv) { break }
    }
}
if (-not $uv -and $shims) {
    $uv = $shims[0]
    if (@($passed | Where-Object { "$_" -match '["%&|<>^!\r\n]' }).Count) {
        [Console]::Error.WriteLine("gc_profile: uv resolves to a batch shim ($($uv.Source)), and cmd.exe, which runs it, " +
            'would split or rewrite an argument here (one holds " % & | < > ^ or !). Put uv.exe on PATH ' +
            '(https://docs.astral.sh/uv/getting-started/installation/), or pass such code with -f FILE.')
        exit 2
    }
    # The checkout's own path reaches the shim too (--project): C:\A&B\ would split it just the same.
    if ($PSScriptRoot -match '["%&|<>^!]') {
        [Console]::Error.WriteLine("gc_profile: uv resolves to a batch shim ($($uv.Source)), and cmd.exe, which runs it, " +
            "would split or rewrite this checkout's path ($PSScriptRoot holds "" % & | < > ^ or !). Put uv.exe on " +
            'PATH (https://docs.astral.sh/uv/getting-started/installation/), or move the checkout.')
        exit 2
    }
}
if (-not $uv) {
    [Console]::Error.WriteLine('gc_profile: uv is required (https://docs.astral.sh/uv/getting-started/installation/).')
    exit 2
}
# Sync separately: a running gc_profile (a keep-alive, a long measurement) can
# hold files uv wants to replace. Then run what is installed. A failed sync is
# reported, -q or not, only when the installed packages differ from uv.lock (new
# source on old packages fails at import with nothing else saying why): one that
# failed over the project's own editable reinstall alone changes nothing that
# runs. As every launcher does: a plain warning on stderr, and
# GC_PROFILE_ENV_SYNC_FAILED=1 for gc_profile, which adds it to a --json answer's
# `warnings` (set for uv's run only: this script may run in the caller's session).
# From here on native commands decide by exit code: Windows PowerShell 5.1
# turns a native command's redirected stderr into an error record, which
# 'Stop' would throw (NativeCommandError) before the fallback below runs.
$ErrorActionPreference = 'Continue'
& $uv.Source sync --frozen --quiet --project $PSScriptRoot 2>$null
if ($LASTEXITCODE -ne 0) {
    & $uv.Source sync --frozen --check --no-install-project --inexact --quiet --project $PSScriptRoot *>$null
}
$syncFailed = $LASTEXITCODE -ne 0
if ($syncFailed) {
    [Console]::Error.WriteLine('gc_profile: warning: could not install the packages uv.lock asks for (files in use?); running the installed ones')
}
# PowerShell decodes a native command's output with [Console]::OutputEncoding whenever it
# captures it ($j = gc_profile ..., | ConvertFrom-Json, > file), and encodes what it pipes in
# ("code" | gc_profile exec -f -) with $OutputEncoding (ASCII in 5.1): both UTF-8, what gc_profile
# writes and reads, for this call only. Pipeline input is passed on; a script does not forward it.
# Run with -File and a redirected stdin, though, its pipeline input is this process's stdin (no
# command line invoked it: $MyInvocation.Line is empty), which uv inherits untouched: $input would
# be its lines decoded with the console code page and re-joined with CRLF. The variable is looked up
# by name: PowerShell (5.1 and 7) reads stdin away from a script that mentions it.
$fromStdin = -not $MyInvocation.Line -and [Console]::IsInputRedirected
# Windows PowerShell 5.1, pwsh before 7.3, and pwsh with $PSNativeCommandArgumentPassing = 'Legacy'
# build a native command line without escaping embedded double quotes (and drop empty arguments):
# 'print("hi")' would reach uv.exe as print(hi), and 'echo "a b"' as two words. Pre-escaping does not
# help, since 5.1 then adds quotes of its own around anything with a space. There, the launcher
# writes the command line itself, quoting each argument the way CommandLineToArgvW (and uv, a Rust
# program) parses it: backslashes doubled before a quote and at the end, quotes escaped, wrapped
# when it has whitespace or quotes, an empty one as "". It hands that line over verbatim through
# --% and an environment variable (expanded once: a %VAR% in an argument stays as typed).
function ConvertTo-NativeArgument([string]$Value) {
    if ($Value -eq '') { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $escaped = $Value -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}
# Every way below runs `python -P -m gcprofile`: -m alone would put the current directory first on
# sys.path, and a module planted there (filelock.py, ...) would be imported in place of the real one.
$passing = Get-Variable -Name PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
$verbatim = -not $passing -or "$passing" -eq 'Legacy'
if ($verbatim) {
    $words = @('run', '--frozen', '--no-sync', '--quiet', '--project', $PSScriptRoot, 'python', '-P', '-m', 'gcprofile') + $passed
    $env:GC_PROFILE_UV_ARGS = @($words | ForEach-Object { ConvertTo-NativeArgument $_ }) -join ' '
}
$saved = [Console]::OutputEncoding, $global:OutputEncoding, [Console]::InputEncoding
$savedSyncFailed = $env:GC_PROFILE_ENV_SYNC_FAILED
$env:GC_PROFILE_ENV_SYNC_FAILED = if ($syncFailed) { '1' } else { $null }
$utf8 = New-Object System.Text.UTF8Encoding $false
try { [Console]::OutputEncoding = $utf8 } catch { Write-Verbose "no console encoding to set: $_" }  # no console to set (e.g. a service)
$global:OutputEncoding = $utf8
# Windows PowerShell 5.1 writes a native command's piped stdin through [Console]::InputEncoding: under code
# page 65001 that is UTF-8 with a BOM, and EF BB BF would reach gc_profile first.
try { [Console]::InputEncoding = $utf8 } catch { Write-Verbose "no console encoding to set: $_" }
try {
    $piped = $MyInvocation.ExpectingInput -and -not $fromStdin
    if ($verbatim -and $piped) {
        $ExecutionContext.SessionState.PSVariable.GetValue('input') | & $uv.Source --% %GC_PROFILE_UV_ARGS%
    } elseif ($verbatim) {
        & $uv.Source --% %GC_PROFILE_UV_ARGS%
    } elseif ($piped) {
        $ExecutionContext.SessionState.PSVariable.GetValue('input') |
            & $uv.Source run --frozen --no-sync --quiet --project $PSScriptRoot python -P -m gcprofile @passed
    } else {
        & $uv.Source run --frozen --no-sync --quiet --project $PSScriptRoot python -P -m gcprofile @passed
    }
} finally {
    try { [Console]::OutputEncoding = $saved[0] } catch { Write-Verbose "no console encoding to set: $_" }
    try { [Console]::InputEncoding = $saved[2] } catch { Write-Verbose "no console encoding to set: $_" }
    $global:OutputEncoding = $saved[1]
    Remove-Item Env:GC_PROFILE_UV_ARGS -ErrorAction SilentlyContinue
    $env:GC_PROFILE_ENV_SYNC_FAILED = $savedSyncFailed
}
exit $LASTEXITCODE
