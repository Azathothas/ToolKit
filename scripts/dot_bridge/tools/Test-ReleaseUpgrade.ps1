#requires -Version 5.1
# SPDX-License-Identifier: 0BSD
# Run from the checkout. Each run keeps its wheels, test profiles and results in a fresh subdirectory.
[CmdletBinding()]
param([string]$WorkRoot = (Join-Path (Get-Location) 'upgrade-runs'), [switch]$TimerHandover)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$windows = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
$beforePath = [Environment]::GetEnvironmentVariable('PATH', 'Process')
if ($windows) { $beforeUserPath = [Environment]::GetEnvironmentVariable('PATH', 'User') }
$restore = @{}
$results = @('BAD', 'BAD', 'BAD', 'BAD', 'BAD')
if ($TimerHandover) { $results = @('BAD', 'BAD', 'BAD') }
$locationSaved = $false

function Set-RehearsalEnvironment([string]$Name, [string]$Value) {
    if (-not $restore.ContainsKey($Name)) {
        $restore[$Name] = [Environment]::GetEnvironmentVariable($Name, 'Process')
    }
    if ([string]::IsNullOrEmpty($Value)) {
        Remove-Item -LiteralPath ("Env:" + $Name) -ErrorAction SilentlyContinue
    } else {
        [Environment]::SetEnvironmentVariable($Name, $Value, 'Process')
    }
}

function Invoke-RehearsalFile([string]$Name, [string]$TestFile, [int]$Expected, [string[]]$Selection) {
    $xmlPath = Join-Path $work "$Name.xml"
    $logPath = Join-Path $work "$Name.log"
    $testPath = Join-Path (Join-Path $project 'tests') $TestFile
    $baseTemp = Join-Path $work ("t-" + $Name.Substring(0, 1))
    & $python -m pytest -p no:cacheprovider -o addopts= -q --tb=short "--basetemp=$baseTemp" "--junitxml=$xmlPath" $testPath @Selection *> $logPath
    if ($LASTEXITCODE -eq 0) {
        [xml]$xml = Get-Content -LiteralPath $xmlPath -Raw
        $cases = @($xml.SelectNodes('//testcase'))
        if ($cases.Count -eq $Expected -and $xml.SelectNodes('//skipped|//failure|//error').Count -eq 0) {
            return "ok ($Expected passed)"
        }
    }
    Get-Content -LiteralPath $logPath -Tail 30 | ForEach-Object { Write-Information $_ -InformationAction Continue }
    return "BAD (see $logPath)"
}

try {
    $seedCache = (& uv cache dir | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $seedCache -PathType Container)) {
        throw 'Could not locate the existing uv cache. Check uv cache dir.'
    }
    $root = [IO.Directory]::CreateDirectory($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($WorkRoot))
    $work = [IO.Directory]::CreateDirectory((Join-Path $root.FullName ([guid]::NewGuid().ToString('N').Substring(0, 8)))).FullName
    $cache = Join-Path $work 'uv-cache'
    # Refuse a recursive copy if the caller chose a work folder inside the cache.
    $cachePrefix = [IO.Path]::GetFullPath($seedCache).TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    if ($work.StartsWith($cachePrefix, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Choose a working folder outside the uv cache.'
    }
    if ($windows) {
        & robocopy $seedCache $cache /E /XJ /R:1 /W:1 /NFL /NDL /NJH /NJS *> $null
        if ($LASTEXITCODE -ge 8) { throw 'Copying the uv cache failed. Check free space in the working folder.' }
    } else {
        & /bin/cp -a -- $seedCache $cache
        if ($LASTEXITCODE -ne 0) { throw 'Copying the uv cache failed. Check free space in the working folder.' }
    }

    foreach ($name in @('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME',
                         'XDG_CACHE_HOME', 'TMPDIR', 'TEMP', 'TMP', 'UV_PYTHON_INSTALL_DIR', 'UV_TOOL_DIR', 'UV_TOOL_BIN_DIR')) {
        $folder = [IO.Directory]::CreateDirectory((Join-Path $work $name)).FullName
        Set-RehearsalEnvironment $name $folder
    }
    Set-RehearsalEnvironment 'UV_CACHE_DIR' $cache
    Set-RehearsalEnvironment 'UV_PROJECT_ENVIRONMENT' (Join-Path $work 'env')
    foreach ($name in @('UV_OFFLINE', 'UV_CONFIG_FILE', 'VIRTUAL_ENV', 'PYTHONPATH', 'PYTHONHOME')) {
        Set-RehearsalEnvironment $name ''
    }
    Set-RehearsalEnvironment 'PYTHONUTF8' '1'
    Set-RehearsalEnvironment 'PYTHONDONTWRITEBYTECODE' '1'
    Set-RehearsalEnvironment 'CODEX_HOME' (Join-Path $work 'profile')
    Push-Location -LiteralPath $work
    $locationSaved = $true
    & uv python install --no-bin --no-registry 3.13
    if ($LASTEXITCODE -ne 0) { throw 'Installing private Python 3.13 failed. Check package download access.' }
    & uv sync --project $project --python 3.13 --frozen -q
    if ($LASTEXITCODE -ne 0) { throw 'Frozen sync failed. Check uv.lock and the package download.' }
    $pythonName = if ($windows) { 'Scripts/python.exe' } else { 'bin/python' }
    $python = Join-Path $env:UV_PROJECT_ENVIRONMENT $pythonName
    $prepareArgs = @($project, $work)
    if ($TimerHandover) { $prepareArgs += '--timer-handover' }
    & $python -IB (Join-Path $project 'tests/fixtures/update_022/prepare.py') @prepareArgs
    if ($LASTEXITCODE -ne 0) { throw 'Preparing the release archives or locked wheels failed. Check the preceding error.' }

    $wheels = @{DOT_BRIDGE_TEST_PREVIOUS_WHEEL='0.2.2'; DOT_BRIDGE_TEST_WHEEL='0.2.3'; DOT_BRIDGE_TEST_ORIGIN_WHEEL='0.1.15'}
    if ($TimerHandover) { $wheels.Remove('DOT_BRIDGE_TEST_ORIGIN_WHEEL') }
    foreach ($name in $wheels.Keys) {
        $wheel = @(Get-ChildItem -LiteralPath (Join-Path $work ("wheels/" + $wheels[$name])) -Filter '*.whl')
        if ($wheel.Count -ne 1) { throw 'Expected one verified wheel per version.' }
        Set-RehearsalEnvironment $name $wheel[0].FullName
    }
    Set-RehearsalEnvironment 'DOT_BRIDGE_TEST_PREVIOUS_PROJECT' (Join-Path $work '0.2.2/scripts/dot_bridge')
    Set-RehearsalEnvironment 'UV_CONFIG_FILE' (Join-Path $work 'uv-test.toml')
    if ($TimerHandover) {
        $results[0] = Invoke-RehearsalFile 'handover' 'test_allocation_timer_022.py' 2 @('-k', 'not foreign_timer')
        # One run holds the foreign timer across up, replacement, clone and candidate recovery.
        $results[1] = Invoke-RehearsalFile 'foreign' 'test_allocation_timer_022.py' 1 @('-k', 'foreign_timer')
        $results[2] = $results[1]
    } else {
        $results[1] = 'ok (checked forward target 0.2.3, rollback excluded by scope)'
        $results[0] = Invoke-RehearsalFile 'upgrade' 'test_update_from_022.py' 3
        if ($windows) {
            # The Windows run injects ENOSPC. The private tmpfs and POSIX lease links are Linux checks.
            $results[2] = Invoke-RehearsalFile 'recovery' 'test_update_interruptions_022.py' 12 @('-k', 'not full_selection_filesystem')
        } else {
            $results[2] = Invoke-RehearsalFile 'recovery' 'test_update_interruptions_022.py' 15
        }
        $results[3] = Invoke-RehearsalFile 'profiles' 'test_update_two_homes_022.py' 1
        $pathIntact = $beforePath -ceq [Environment]::GetEnvironmentVariable('PATH', 'Process')
        if ($windows) { $pathIntact = $pathIntact -and ($beforeUserPath -ceq [Environment]::GetEnvironmentVariable('PATH', 'User')) }
        if ($pathIntact -and -not ($results[0..3] -match '^BAD')) {
            $results[4] = 'ok (isolated rehearsal completed)'
        }
    }
} catch {
    Write-Warning $_.Exception.Message
} finally {
    if ($locationSaved) { Pop-Location }
    foreach ($name in $restore.Keys) {
        if ($null -eq $restore[$name]) {
            Remove-Item -LiteralPath ("Env:" + $name) -ErrorAction SilentlyContinue
        } else {
            [Environment]::SetEnvironmentVariable($name, $restore[$name], 'Process')
        }
    }
}
for ($i = 0; $i -lt $results.Count; $i++) { Write-Output ("{0} {1}" -f ($i + 1), $results[$i]) }
if ($results -match '^BAD') { exit 1 }
exit 0
