# gc_profile launcher for PowerShell (Windows, or pwsh anywhere).
# Runs this checkout through uv: a uv-managed CPython and the exact versions in
# uv.lock (--frozen), so nothing depends on the Python on PATH. Arguments pass
# through untouched; the exit code is gc_profile's.
# SPDX-License-Identifier: 0BSD
$ErrorActionPreference = 'Stop'
$uv = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $uv) {
    [Console]::Error.WriteLine('gc_profile: uv is required (https://docs.astral.sh/uv/getting-started/installation/).')
    exit 2
}
# Sync separately: a running gc_profile (a keep-alive, a long measurement) can
# hold files uv wants to replace. Then run what is installed. A failed sync is
# reported, -q or not, only when the installed packages differ from uv.lock (new
# source on old packages fails at import with nothing else saying why): one that
# failed over the project's own editable reinstall alone changes nothing that
# runs. With --json or GC_PROFILE_JSON=1 the notice is a JSON line.
# From here on native commands decide by exit code: Windows PowerShell 5.1
# turns a native command's redirected stderr into an error record, which
# 'Stop' would throw (NativeCommandError) before the fallback below runs.
$ErrorActionPreference = 'Continue'
& $uv.Source sync --frozen --quiet --project $PSScriptRoot 2>$null
if ($LASTEXITCODE -ne 0) {
    & $uv.Source sync --frozen --check --no-install-project --inexact --quiet --project $PSScriptRoot *>$null
}
if ($LASTEXITCODE -ne 0) {
    $notice = 'could not install the packages uv.lock asks for (files in use?); running the installed ones'
    $words = if ($args -contains '--') { $args[0..([Array]::IndexOf($args, '--'))] } else { $args }
    if ($env:GC_PROFILE_JSON -eq '1' -or $words -contains '--json') {
        [Console]::Error.WriteLine('{"event": "env_sync_failed", "message": "' + $notice + '"}')
    } else {
        [Console]::Error.WriteLine("gc_profile: warning: $notice")
    }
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
$passing = Get-Variable -Name PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
$verbatim = -not $passing -or "$passing" -eq 'Legacy'
if ($verbatim) {
    $words = @('run', '--frozen', '--no-sync', '--quiet', '--project', $PSScriptRoot, 'python', '-m', 'gcprofile') + @($args)
    $env:GC_PROFILE_UV_ARGS = @($words | ForEach-Object { ConvertTo-NativeArgument $_ }) -join ' '
}
$saved = [Console]::OutputEncoding, $global:OutputEncoding
$utf8 = New-Object System.Text.UTF8Encoding $false
try { [Console]::OutputEncoding = $utf8 } catch { }  # no console to set (e.g. a service)
$global:OutputEncoding = $utf8
try {
    $piped = $MyInvocation.ExpectingInput -and -not $fromStdin
    if ($verbatim -and $piped) {
        $ExecutionContext.SessionState.PSVariable.GetValue('input') | & $uv.Source --% %GC_PROFILE_UV_ARGS%
    } elseif ($verbatim) {
        & $uv.Source --% %GC_PROFILE_UV_ARGS%
    } elseif ($piped) {
        $ExecutionContext.SessionState.PSVariable.GetValue('input') |
            & $uv.Source run --frozen --no-sync --quiet --project $PSScriptRoot python -m gcprofile @args
    } else {
        & $uv.Source run --frozen --no-sync --quiet --project $PSScriptRoot python -m gcprofile @args
    }
} finally {
    try { [Console]::OutputEncoding = $saved[0] } catch { }
    $global:OutputEncoding = $saved[1]
    Remove-Item Env:GC_PROFILE_UV_ARGS -ErrorAction SilentlyContinue
}
exit $LASTEXITCODE
