# dot_bridge launcher for PowerShell (Windows, or pwsh anywhere).
# Runs this checkout through uv: a uv-managed CPython and the exact versions in
# uv.lock (--frozen), so nothing depends on the Python on PATH. Arguments pass
# through as typed; the exit code is dot_bridge's.
# SPDX-License-Identifier: 0BSD
$ErrorActionPreference = 'Stop'
$passed = @(foreach ($word in $args) { if ($word -is [array]) { $word -join ',' } else { $word } })

# PowerShell takes the first bare -- of a script call itself: `compute ssh NAME -- tar -C DIR` arrives without it. (Not
# with -File, and not a quoted '--'.) The text of the call says where it stood. A launcher in ~/bin, a function or an
# alias that only hands @args on has lost it one call earlier, so its own call is read, too. A call that cannot be
# read, or does not match the words that arrived, leaves them as they are.
function Restore-DashDash([object[]]$Words, [object[]]$Frames, [int]$At) {
    if ($At + 1 -ge $Frames.Count) { return , $Words }
    $call, $text = $Frames[$At].InvocationInfo, $Frames[$At + 1].Position
    if (-not $call -or -not $call.ScriptLineNumber -or -not $text -or -not $text.Text) { return , $Words }
    $line = $call.ScriptLineNumber - $text.StartLineNumber + 1
    $column = $call.OffsetInLine - $(if ($line -eq 1) { $text.StartColumnNumber - 1 } else { 0 })
    $tokens = $problems = $null
    $tree = [Management.Automation.Language.Parser]::ParseInput($text.Text, [ref]$tokens, [ref]$problems)
    $command = $tree.Find({ param($node) $node -is [Management.Automation.Language.CommandAst] -and
            $node.Extent.StartLineNumber -eq $line -and $node.Extent.StartColumnNumber -eq $column }, $true)
    if (-not $command) { return , $Words }
    $dash = $splat = -1
    $count = 0
    foreach ($element in @($command.CommandElements | Select-Object -Skip 1)) {
        if ($dash -lt 0 -and $element.Extent.Text -eq '--') { $dash = $count; $dashAfterSplat = $splat -ge 0; continue }
        if ($element -is [Management.Automation.Language.VariableExpressionAst] -and $element.Splatted) {
            if ($splat -ge 0) { return , $Words }
            $splat, $forwards = $count, ($element.VariablePath.UserPath -eq 'args')
            continue
        }
        $count += if ($element -is [Management.Automation.Language.CommandParameterAst] -and $element.Argument) { 2 } else { 1 }
    }
    if ($splat -lt 0 -and $count -ne $Words.Count -or $count -gt $Words.Count) { return , $Words }
    $result = New-Object Collections.Generic.List[object]
    $result.AddRange($Words)
    if ($splat -ge 0) {
        $size = $Words.Count - $count
        $inner = $result.GetRange($splat, $size).ToArray()
        if ($forwards) { $inner = Restore-DashDash $inner $Frames ($At + 1) }
        $result.RemoveRange($splat, $size)
        $result.InsertRange($splat, [object[]]$inner)
        if ($dash -ge 0 -and $dashAfterSplat) { $dash += $inner.Count }
    }
    if ($dash -ge 0) { $result.Insert($dash, '--') }
    return , $result.ToArray()
}
try { $passed = Restore-DashDash $passed @(Get-PSCallStack) 0 } catch { Write-Verbose "the call could not be read: $_" }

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
