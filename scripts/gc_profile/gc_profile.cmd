@echo off
rem gc_profile launcher for cmd.exe: runs this checkout through uv (frozen lock, uv-managed Python).
rem SPDX-License-Identifier: 0BSD
setlocal
set "gcp_root=%~dp0."
rem Never a program from the current directory (cmd.exe looks there before PATH): a planted uv.exe would run.
set "NoDefaultCurrentDirectoryInExePath=1"
rem uv.exe from PATH only, else where its installer puts it (as the sh launcher looks): %XDG_BIN_HOME%, then
rem %USERPROFILE%\.local\bin and %USERPROFILE%\.cargo\bin (a logon task's PATH has neither). Never a uv.cmd or
rem uv.bat shim: cmd.exe would parse every argument a second time through it, and an escaped ^& would split.
set "gcp_uv="
for %%I in (uv.exe) do set "gcp_uv=%%~$PATH:I"
if not defined gcp_uv call :find_uv
if defined gcp_uv goto have_uv
set "gcp_shim="
for %%I in (uv.cmd uv.bat) do if not defined gcp_shim set "gcp_shim=%%~$PATH:I"
if not defined gcp_shim (echo gc_profile: uv is required ^(https://docs.astral.sh/uv/^). 1>&2 & exit /b 2)
>&2 echo gc_profile: uv on PATH is only a batch shim, which cmd.exe would run, parsing every argument a second time ^(an escaped ^^^& would run a command^); put uv.exe on PATH or in %%USERPROFILE%%\.local\bin ^(uv's installers ship uv.exe^)
exit /b 2
:have_uv
rem --json among gc_profile's own words (everything after -- belongs to the runtime), scanned here once: never
rem in a `call :label` with every argument, whose second parse would split an escaped ^& or ^| (and abort the call
rem silently). SHIFT changes neither what the run line hands on nor gcp_root (it does shift %%0).
set "gcp_json=%GC_PROFILE_JSON%"
:scan
if "%~1"=="" goto sync
if "%~1"=="--" goto sync
if "%~1"=="--json" set "gcp_json=1"
shift
goto scan
:sync
rem A failed sync is reported (as a JSON line with --json or GC_PROFILE_JSON=1) only when the installed packages
rem differ from uv.lock: new source on old packages fails at import otherwise unexplained. A sync that failed over
rem the project's own editable reinstall alone changes nothing that runs.
"%gcp_uv%" sync --frozen --quiet --project "%gcp_root%" 2>nul && goto run
"%gcp_uv%" sync --frozen --check --no-install-project --inexact --quiet --project "%gcp_root%" >nul 2>nul && goto run
if "%gcp_json%"=="1" goto report_json
>&2 echo gc_profile: warning: could not install the packages uv.lock asks for ^(files in use?^); running the installed ones
goto run
:report_json
>&2 echo {"event": "env_sync_failed", "message": "could not install the packages uv.lock asks for (files in use?); running the installed ones"}
:run
rem -P: `python -m` would import a module planted in the current directory (it is first on sys.path).
"%gcp_uv%" run --frozen --no-sync --quiet --project "%gcp_root%" python -P -m gcprofile %*
exit /b %ERRORLEVEL%

:find_uv
if defined XDG_BIN_HOME if exist "%XDG_BIN_HOME%\uv.exe" (set "gcp_uv=%XDG_BIN_HOME%\uv.exe" & exit /b 0)
if exist "%USERPROFILE%\.local\bin\uv.exe" (set "gcp_uv=%USERPROFILE%\.local\bin\uv.exe" & exit /b 0)
if exist "%USERPROFILE%\.cargo\bin\uv.exe" (set "gcp_uv=%USERPROFILE%\.cargo\bin\uv.exe" & exit /b 0)
exit /b 1
