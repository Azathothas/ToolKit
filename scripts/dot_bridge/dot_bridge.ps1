# dot_bridge launcher for PowerShell (Windows, or pwsh anywhere).
# Runs this checkout through uv: a uv-managed CPython and the exact versions in
# uv.lock (--frozen), so nothing depends on the Python on PATH. Arguments pass
# through as typed; the exit code is dot_bridge's.
# SPDX-License-Identifier: 0BSD
$ErrorActionPreference = 'Stop'
$passed = @(foreach ($word in $args) { if ($word -is [array]) { $word -join ',' } else { $word } })

$found = @(Get-Command uv -CommandType Application -All -ErrorAction SilentlyContinue)
$windows = $env:OS -eq 'Windows_NT'
$uv = $found | Where-Object { if ($windows) { $_.Extension -eq '.exe' } else { $_.Extension -notin '.cmd', '.bat' } } |
    Select-Object -First 1
$shims = @($found | Where-Object { $_.Extension -in '.cmd', '.bat' })

if (-not $uv) {
    $homeDir = if ($windows -and $env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
    $name = if ($windows) { 'uv.exe' } else { 'uv' }
    foreach ($folder in @($env:XDG_BIN_HOME, (Join-Path $homeDir '.local/bin'), (Join-Path $homeDir '.cargo/bin'))) {
        if (-not $folder) { continue }
        $uv = Get-Command (Join-Path $folder $name) -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($uv) { break }
    }
}
if (-not $uv -and $shims) {
    $uv = $shims[0]
    if (@($passed | Where-Object { "$_" -match '["%&|<>^!\r\n]' }).Count) {
        [Console]::Error.WriteLine("dot_bridge: uv resolves to a batch shim ($($uv.Source)), and cmd.exe, which runs it, " +
            'would split or rewrite an argument here (one holds " % & | < > ^ or !). Put uv.exe on PATH ' +
            '(https://docs.astral.sh/uv/getting-started/installation/).')
        exit 2
    }
    if ($PSScriptRoot -match '["%&|<>^!]') {
        [Console]::Error.WriteLine("dot_bridge: uv resolves to a batch shim ($($uv.Source)), and cmd.exe, which runs it, " +
            "would split or rewrite this checkout's path ($PSScriptRoot holds "" % & | < > ^ or !). Put uv.exe on " +
            'PATH (https://docs.astral.sh/uv/getting-started/installation/), or move the checkout.')
        exit 2
    }
}
if (-not $uv) {
    [Console]::Error.WriteLine('dot_bridge: uv is required (https://docs.astral.sh/uv/getting-started/installation/).')
    exit 2
}

$ErrorActionPreference = 'Continue'
$syncFailed = $false
if ($passed -contains '--dry-run' -or $passed -contains '--owner-only') {
    # A preview must also work on a fresh copy. Keep dependencies outside the
    # project environment and suppress bytecode writes into the source tree.
    $runArgs = @('run', '--frozen', '--isolated', '--no-dev', '--quiet', '--project', $PSScriptRoot, 'python', '-B')
}
else {
    & $uv.Source sync --frozen --quiet --project $PSScriptRoot *>$null
    if ($LASTEXITCODE -ne 0) {
        & $uv.Source sync --frozen --check --no-install-project --inexact --quiet --project $PSScriptRoot *>$null
    }
    $syncFailed = $LASTEXITCODE -ne 0
    $runArgs = @('run', '--frozen', '--no-sync', '--quiet', '--project', $PSScriptRoot, 'python')
}
$runArgs += @('-P', '-m', 'dot_bridge')
if ($syncFailed) {
    [Console]::Error.WriteLine('dot_bridge: warning: could not install the packages uv.lock asks for (files in use?); running the installed ones')
}

$fromStdin = -not $MyInvocation.Line -and [Console]::IsInputRedirected

function ConvertTo-NativeArgument([string]$Value) {
    if ($Value -eq '') { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $escaped = $Value -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

$passing = Get-Variable -Name PSNativeCommandArgumentPassing -ValueOnly -ErrorAction SilentlyContinue
$verbatim = -not $passing -or "$passing" -eq 'Legacy'
if ($verbatim) {
    $words = $runArgs + $passed
    $env:DOT_BRIDGE_UV_ARGS = @($words | ForEach-Object { ConvertTo-NativeArgument $_ }) -join ' '
}

$saved = [Console]::OutputEncoding, $global:OutputEncoding, [Console]::InputEncoding
$savedSyncFailed = $env:DOT_BRIDGE_ENV_SYNC_FAILED
$env:DOT_BRIDGE_ENV_SYNC_FAILED = if ($syncFailed) { '1' } else { $null }
$utf8 = New-Object System.Text.UTF8Encoding $false
try { [Console]::OutputEncoding = $utf8 } catch { Write-Verbose "no console encoding to set: $_" }
$global:OutputEncoding = $utf8
try { [Console]::InputEncoding = $utf8 } catch { Write-Verbose "no console encoding to set: $_" }
try {
    $piped = $MyInvocation.ExpectingInput -and -not $fromStdin
    if ($verbatim -and $piped) {
        $ExecutionContext.SessionState.PSVariable.GetValue('input') | & $uv.Source --% %DOT_BRIDGE_UV_ARGS%
    } elseif ($verbatim) {
        & $uv.Source --% %DOT_BRIDGE_UV_ARGS%
    } elseif ($piped) {
        $ExecutionContext.SessionState.PSVariable.GetValue('input') |
            & $uv.Source @runArgs @passed
    } else {
        & $uv.Source @runArgs @passed
    }
} finally {
    try { [Console]::OutputEncoding = $saved[0] } catch { Write-Verbose "no console encoding to set: $_" }
    try { [Console]::InputEncoding = $saved[2] } catch { Write-Verbose "no console encoding to set: $_" }
    $global:OutputEncoding = $saved[1]
    Remove-Item Env:DOT_BRIDGE_UV_ARGS -ErrorAction SilentlyContinue
    $env:DOT_BRIDGE_ENV_SYNC_FAILED = $savedSyncFailed
}
exit $LASTEXITCODE
