@echo off
rem gc_profile launcher for cmd.exe: runs this checkout through uv (frozen lock, uv-managed Python).
rem SPDX-License-Identifier: 0BSD
setlocal
set "gcp_root=%~dp0."
rem Never a program from the current directory (cmd.exe looks there before PATH): a planted uv.exe would run.
set "NoDefaultCurrentDirectoryInExePath=1"
rem uv from PATH only (uv.exe, else a uv.cmd/uv.bat shim), else where its installer puts it (as the sh launcher
rem looks): %XDG_BIN_HOME%, then %USERPROFILE%\.local\bin and %USERPROFILE%\.cargo\bin (a logon task's PATH
rem has neither).
set "gcp_uv="
for %%I in (uv.exe uv.cmd uv.bat) do if not defined gcp_uv set "gcp_uv=%%~$PATH:I"
if not defined gcp_uv call :find_uv
if not defined gcp_uv (echo gc_profile: uv is required ^(https://docs.astral.sh/uv/^). 1>&2 & exit /b 2)
rem A failed sync is reported (as a JSON line with --json or GC_PROFILE_JSON=1) only when the installed packages
rem differ from uv.lock: new source on old packages fails at import otherwise unexplained. A sync that failed over
rem the project's own editable reinstall alone changes nothing that runs. CALL: a uv batch shim returns here.
call "%gcp_uv%" sync --frozen --quiet --project "%~dp0." 2>nul || call :sync_failed %*
rem -P: `python -m` would import a module planted in the current directory (it is first on sys.path).
"%gcp_uv%" run --frozen --no-sync --quiet --project "%~dp0." python -P -m gcprofile %*
exit /b %ERRORLEVEL%

:find_uv
if defined XDG_BIN_HOME if exist "%XDG_BIN_HOME%\uv.exe" (set "gcp_uv=%XDG_BIN_HOME%\uv.exe" & exit /b 0)
if exist "%USERPROFILE%\.local\bin\uv.exe" (set "gcp_uv=%USERPROFILE%\.local\bin\uv.exe" & exit /b 0)
if exist "%USERPROFILE%\.cargo\bin\uv.exe" (set "gcp_uv=%USERPROFILE%\.cargo\bin\uv.exe" & exit /b 0)
exit /b 1

:sync_failed
call "%gcp_uv%" sync --frozen --check --no-install-project --inexact --quiet --project "%gcp_root%" >nul 2>nul && exit /b 0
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
