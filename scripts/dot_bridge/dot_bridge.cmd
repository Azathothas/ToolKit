@echo off
rem dot_bridge launcher for cmd.exe: runs this checkout through uv (frozen lock, uv-managed Python).
rem SPDX-License-Identifier: 0BSD
setlocal DisableDelayedExpansion
set "db_root=%~dp0."
rem Never a program from the current directory (cmd.exe looks there before PATH).
set "NoDefaultCurrentDirectoryInExePath=1"
set "db_uv="
for %%I in (uv.exe) do set "db_uv=%%~$PATH:I"
if not defined db_uv call :find_uv
if defined db_uv goto have_uv
set "db_shim="
for %%I in (uv.cmd uv.bat) do if not defined db_shim set "db_shim=%%~$PATH:I"
if not defined db_shim (echo dot_bridge: uv is required ^(https://docs.astral.sh/uv/^). 1>&2 & exit /b 2)
>&2 echo dot_bridge: uv on PATH is only a batch shim, which cmd.exe would run, parsing every argument a second time; put uv.exe on PATH or in %%USERPROFILE%%\.local\bin
exit /b 2
:have_uv
set "DOT_BRIDGE_ENV_SYNC_FAILED="
"%db_uv%" sync --frozen --quiet --project "%db_root%" >nul 2>nul && goto run
"%db_uv%" sync --frozen --check --no-install-project --inexact --quiet --project "%db_root%" >nul 2>nul && goto run
set "DOT_BRIDGE_ENV_SYNC_FAILED=1"
>&2 echo dot_bridge: warning: could not install the packages uv.lock asks for ^(files in use?^); running the installed ones
:run
rem -P: `python -m` would import a module planted in the current directory.
"%db_uv%" run --frozen --no-sync --quiet --project "%db_root%" python -P -m dot_bridge %*
exit /b %ERRORLEVEL%

:find_uv
if defined XDG_BIN_HOME if exist "%XDG_BIN_HOME%\uv.exe" (set "db_uv=%XDG_BIN_HOME%\uv.exe" & exit /b 0)
if exist "%USERPROFILE%\.local\bin\uv.exe" (set "db_uv=%USERPROFILE%\.local\bin\uv.exe" & exit /b 0)
if exist "%USERPROFILE%\.cargo\bin\uv.exe" (set "db_uv=%USERPROFILE%\.cargo\bin\uv.exe" & exit /b 0)
exit /b 1
