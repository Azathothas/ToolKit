@echo off
rem gc_profile launcher for cmd.exe: runs this checkout through uv (frozen lock, uv-managed Python).
rem SPDX-License-Identifier: 0BSD
setlocal
set "gcp_root=%~dp0."
rem uv on PATH, else where its installer puts it (as the sh launcher looks): %XDG_BIN_HOME%, then
rem %USERPROFILE%\.local\bin and %USERPROFILE%\.cargo\bin, put first on PATH (a logon task's has neither).
where uv >nul 2>nul || call :find_uv || (echo gc_profile: uv is required ^(https://docs.astral.sh/uv/^). 1>&2 & exit /b 2)
rem A failed sync is reported (as a JSON line with --json or GC_PROFILE_JSON=1) only when the installed packages
rem differ from uv.lock: new source on old packages fails at import otherwise unexplained. A sync that failed over
rem the project's own editable reinstall alone changes nothing that runs. CALL: a uv batch shim returns here.
call uv sync --frozen --quiet --project "%~dp0." 2>nul || call :sync_failed %*
rem -P: `python -m` would import a module planted in the current directory (it is first on sys.path).
uv run --frozen --no-sync --quiet --project "%~dp0." python -P -m gcprofile %*
exit /b %ERRORLEVEL%

:find_uv
if defined XDG_BIN_HOME if exist "%XDG_BIN_HOME%\uv.exe" (set "PATH=%XDG_BIN_HOME%;%PATH%" & exit /b 0)
if exist "%USERPROFILE%\.local\bin\uv.exe" (set "PATH=%USERPROFILE%\.local\bin;%PATH%" & exit /b 0)
if exist "%USERPROFILE%\.cargo\bin\uv.exe" (set "PATH=%USERPROFILE%\.cargo\bin;%PATH%" & exit /b 0)
exit /b 1

:sync_failed
call uv sync --frozen --check --no-install-project --inexact --quiet --project "%gcp_root%" >nul 2>nul && exit /b 0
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
>&2 echo gc_profile: warning: could not install the packages uv.lock asks for ^(files in use?^); running the installed ones
exit /b 0
:report_json
>&2 echo {"event": "env_sync_failed", "message": "could not install the packages uv.lock asks for (files in use?); running the installed ones"}
exit /b 0
