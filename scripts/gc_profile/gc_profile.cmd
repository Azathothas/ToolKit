@echo off
rem gc_profile launcher for cmd.exe: runs this checkout through uv (frozen lock, uv-managed Python).
rem SPDX-License-Identifier: 0BSD
setlocal
where uv >nul 2>nul || (echo gc_profile: uv is required ^(https://docs.astral.sh/uv/^). 1>&2 & exit /b 2)
rem A failed sync is always reported (as a JSON line with --json or GC_PROFILE_JSON=1): new source on old
rem packages fails at import otherwise unexplained. CALL: a uv that is itself a batch shim returns here.
call uv sync --frozen --quiet --project "%~dp0." 2>nul || call :sync_failed %*
uv run --frozen --no-sync --quiet --project "%~dp0." python -m gcprofile %*
exit /b %ERRORLEVEL%

:sync_failed
set "gcp_json=%GC_PROFILE_JSON%"
rem gc_profile's own words only: everything after -- belongs to the runtime.
:scan
if "%~1"=="" goto report
if "%~1"=="--" goto report
if "%~1"=="--json" set "gcp_json=1"
shift
goto scan
:report
if "%gcp_json%"=="1" goto report_json
>&2 echo gc_profile: warning: could not update the environment ^(files in use?^); running the installed version
exit /b 0
:report_json
>&2 echo {"event": "env_sync_failed", "message": "could not update the environment (files in use?); running the installed version"}
exit /b 0
