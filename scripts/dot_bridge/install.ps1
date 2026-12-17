# SPDX-License-Identifier: 0BSD
# Run with powershell.exe -NoProfile -File. Compatible with Windows PowerShell 5.1.
[CmdletBinding()]
param(
    [string]$Source,
    [string]$Ref,
    [switch]$DryRun,
    [switch]$Yes,
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
function Confirm-BridgeAction([string]$Message) {
    Write-Output $Message
    if (!$Yes) {
        try { $reply = Read-Host 'Continue [y/N]' } catch { exit 3 }
        if ($reply -notmatch '^y(es)?$') { Write-Output 'Declined.'; exit 3 }
    }
}
if ($env:OS -ne 'Windows_NT') { Write-Output 'Use install.sh on POSIX.'; exit 2 }
if (!$Uninstall) {
    if ($Ref) {
        if ($Source -or $Ref -notmatch '^[a-zA-Z0-9._/-]+$') { throw 'Supply one valid Git ref or a local source.' }
        $Source = "git+https://github.com/Azathothas/ToolKit@$Ref#subdirectory=scripts/dot_bridge"
    } else {
        if (!$Source) { $Source = $PSScriptRoot }
        if (Test-Path -LiteralPath "$Source/scripts/dot_bridge/pyproject.toml") { $Source = "$Source/scripts/dot_bridge" }
        if (!(Test-Path -LiteralPath "$Source/pyproject.toml") -and !(Test-Path -LiteralPath $Source -PathType Leaf)) {
            throw 'Supply -Source PATH or -Ref REF.'
        }
        $Source = (Resolve-Path -LiteralPath $Source).ProviderPath
    }
}
$tools = Join-Path $env:LOCALAPPDATA 'DotBridge\tools'
$privateUv = Join-Path $tools 'uv.exe'
$uv = @($privateUv
    (Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
    (Join-Path $env:USERPROFILE '.local\bin\uv.exe')
    (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe')
) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
$pin = '0.13.15'
$old = $false
if ($uv) {
    $info = & $uv --version
    if ($LASTEXITCODE -ne 0 -or $info -notmatch '^uv (\d+\.\d+\.\d+)') { Write-Output 'uv probe failed.'; exit 2 }
    $version = [version]$Matches[1]
    $old = $version -lt [version]'0.12.0'
    Write-Output "Detected uv $version"
}
if ($DryRun) {
    if ($Uninstall) { Write-Output 'Would detach MCP and uninstall dot-bridge.' }
    else { Write-Output "Would install $Source with Python 3.13 and configure agents MCP." }
    if (!$uv -or $old) {
        if ($Uninstall) { Write-Output 'Uninstall needs uv 0.12.0 or newer. Install uv before retrying.'; exit 2 }
        Write-Output "Would provision uv $pin."
        if ($old -and !$Yes) { Write-Output 'The upgrade requires confirmation.' }
        exit 0
    }
} elseif (!$uv -or $old) {
    if ($Uninstall) { Write-Output 'Use uv >= 0.12.0 to uninstall.'; exit 2 }
    if ($old) { Confirm-BridgeAction "Outdated uv. Install private uv $pin?" }
    $cpu = $env:PROCESSOR_ARCHITECTURE
    if ($env:PROCESSOR_ARCHITEW6432) { $cpu = $env:PROCESSOR_ARCHITEW6432 }
    switch ($cpu) {
        'AMD64' {
            $arch = 'x86_64'
            $pinnedSha256 = 'acd56d3aa1f34368c52f7f5d3230abdf3e17f43247c396c0096821f5219b5c6c'
        }
        'ARM64' {
            $arch = 'aarch64'
            $pinnedSha256 = '3992b7145b046670430ef0b7797c6df30072f934c944cc3cd0ef67630eef2055'
        }
        default { Write-Output 'Unsupported CPU.'; exit 2 }
    }
    $stage = Join-Path $tools ([guid]::NewGuid().ToString('N'))
    $archive = Join-Path $stage 'uv.zip'
    $ProgressPreference = 'SilentlyContinue'
    try {
        [void][IO.Directory]::CreateDirectory($stage)
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Write-Output "Fetching pinned uv $pin for $arch"
        Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/astral-sh/uv/releases/download/$pin/uv-$arch-pc-windows-msvc.zip" -OutFile $archive
        if ((Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash -ne $pinnedSha256) { throw 'hash mismatch' }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $zip = [IO.Compression.ZipFile]::OpenRead($archive)
        try {
            $exe = Join-Path $stage 'uv.exe'
            [IO.Compression.ZipFileExtensions]::ExtractToFile($zip.GetEntry('uv.exe'), $exe)
        } finally { $zip.Dispose() }
        if ([IO.File]::Exists($privateUv)) { [IO.File]::Replace($exe,$privateUv,(Join-Path $stage 'previous.exe')) }
        else { [IO.File]::Move($exe,$privateUv) }
        $uv = $privateUv
    } catch { Write-Output 'uv download, checksum or extraction failed.'; exit 4 }
    finally {
        foreach ($name in 'uv.zip','uv.exe','previous.exe') { [IO.File]::Delete((Join-Path $stage $name)) }
        if ([IO.Directory]::Exists($stage)) { [IO.Directory]::Delete($stage) }
    }
}
$bin = & $uv tool dir --bin
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$toolDir = & $uv tool dir
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$bridge = Join-Path $bin 'dot_bridge.exe'
$script:Receipt = $null
function Assert-BridgeTool {
    $selected = & $uv tool dir
    if ($LASTEXITCODE -ne 0 -or $selected -ne $toolDir) { throw 'The uv tool directory changed.' }
    $selectedBin = & $uv tool dir --bin
    if ($LASTEXITCODE -ne 0 -or $selectedBin -ne $bin) { throw 'The uv bin directory changed.' }
    $root = Join-Path $toolDir 'dot-bridge'
    $python = Join-Path $root 'Scripts/python.exe'
    $check = 'import sys; from dot_bridge.distribution import verify_tool; print(verify_tool(*sys.argv[1:]))'
    $current = & $python -IB -c $check $root $bin
    if ($LASTEXITCODE -ne 0 -or !$current -or ($script:Receipt -and $script:Receipt -cne $current)) {
        Write-Output 'Cannot verify the selected uv tool or its receipt changed.'
        exit 5
    }
    $script:Receipt = $current
}
# Windows cannot replace files in use. uv removes half of the tool then and leaves a broken command.
function Assert-BridgeIdle {
    $root = (Join-Path $toolDir 'dot-bridge').TrimEnd('\') + '\'
    $inUse = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
            Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($root, [StringComparison]::OrdinalIgnoreCase) })
    if ($inUse.Count) {
        Write-Output "dot-bridge is in use (process $(($inUse | ForEach-Object { $_.ProcessId }) -join ', ')). Nothing changed."
        Write-Output 'Finish open work, run dot_bridge gateway stop, quit Codex and Claude Code, then run this script again.'
        exit 12
    }
}
$flags = @()
if (Test-Path -LiteralPath "$toolDir/dot-bridge/uv-receipt.toml") {
    if ($Uninstall) {
        Assert-BridgeTool
        & $bridge post-install --uninstall --dry-run
        if ($LASTEXITCODE -ne 0 -or $DryRun) { exit $LASTEXITCODE }
        Assert-BridgeIdle
        Confirm-BridgeAction 'Detach this home and uninstall dot-bridge for all clients?'
        Assert-BridgeTool
        & $bridge post-install --uninstall
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        Assert-BridgeTool
        & $uv tool uninstall dot-bridge
        exit $LASTEXITCODE
    }
    if ($DryRun) {
        Assert-BridgeTool
        Write-Output 'The setup preview uses the currently installed tool only.'
        if ($Yes) { & $bridge post-install --dry-run --yes } else { & $bridge post-install --dry-run }
        exit $LASTEXITCODE
    }
    Assert-BridgeIdle
    Confirm-BridgeAction "Replace the installed dot-bridge tool with ${Source}?"
    $flags += '--reinstall'
} elseif ($Uninstall -or $DryRun) {
    if ($Uninstall) { Write-Output 'No installed tool to remove.' }
    else { Write-Output 'Initial install planned. Setup preview requires an installed tool.' }
    exit 0
}
& $uv tool install --python 3.13 @flags $Source
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Assert-BridgeTool
Write-Output "Tool directory: $bin"
if ($Yes) { & $bridge post-install --yes } else { & $bridge post-install }
exit $LASTEXITCODE
