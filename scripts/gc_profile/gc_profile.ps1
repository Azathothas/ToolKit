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
& $uv.Source run --frozen --quiet --project $PSScriptRoot gc_profile @args
exit $LASTEXITCODE
