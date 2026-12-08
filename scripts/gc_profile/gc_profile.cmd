@echo off
rem gc_profile launcher for cmd.exe: runs this checkout through uv (frozen lock, uv-managed Python).
rem SPDX-License-Identifier: 0BSD
where uv >nul 2>nul || (echo gc_profile: uv is required ^(https://docs.astral.sh/uv/^). 1>&2 & exit /b 2)
uv sync --frozen --quiet --project "%~dp0." 2>nul || echo gc_profile: warning: could not update the environment ^(files in use?^); running the installed version 1>&2
uv run --frozen --no-sync --quiet --project "%~dp0." python -m gcprofile %*
exit /b %ERRORLEVEL%
