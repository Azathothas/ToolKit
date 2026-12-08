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
# hold files uv wants to replace. Then run what is installed.
& $uv.Source sync --frozen --quiet --project $PSScriptRoot 2>$null
if ($LASTEXITCODE -ne 0 -and -not ($args -contains '-q' -or $args -contains '--quiet')) {
    [Console]::Error.WriteLine('gc_profile: warning: could not update the environment (files in use?); running the installed version')
}
& $uv.Source run --frozen --no-sync --quiet --project $PSScriptRoot python -m gcprofile @args
exit $LASTEXITCODE
