"""`install`: a frozen copy of this checkout in ~/bin, as cc_profile and ag_profile install themselves.

The copy (`DEST/gc_profile.d/`: the launchers, pyproject.toml, uv.lock and src/) runs on its own environment,
synced from uv.lock, so an edit or a pull in the checkout never reaches a caller of the installed command until
the next `install`. Beside it go three entries, one per shell: `gc_profile.cmd` (cmd.exe and the Run dialog),
`gc_profile.ps1` (PowerShell) and `gc_profile` (sh: Git Bash, WSL through /mnt, Linux, macOS). The copy it
replaces is kept as `gc_profile.d.previous`. PATH is never edited; the answer says whether DEST is on it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .errors import GcError, UsageError
from .output import Output

ROOT = Path(__file__).resolve().parents[2]
COPIED_FILES = ("gc_profile", "gc_profile.ps1", "gc_profile.cmd", "pyproject.toml", "uv.lock", ".python-version",
                "README.md")
COPY_DIR = "gc_profile.d"

# While `install` swaps the copy and builds its environment it leaves this marker beside the entries, and each entry
# waits for it to go (at most INSTALL_WAIT seconds, so a marker a killed install left behind cannot block for good):
# a command started mid-install would otherwise import from a half-built environment (dogfood, 2026-12-10).
MARKER = ".gc_profile.installing"
INSTALL_WAIT = 120
CMD_ENTRY = ('@echo off\r\n'
             'setlocal\r\n'
             'set /a gcp_i=0\r\n'
             ':gcp_wait\r\n'
             'if exist "%~dp0' + MARKER + '" if %gcp_i% lss ' + str(INSTALL_WAIT) + ' (set /a gcp_i+=1 & '
             '>nul 2>&1 ping -n 2 127.0.0.1 & goto gcp_wait)\r\n'
             'endlocal & "%~dp0gc_profile.d\\gc_profile.cmd" %*\r\n'
             'exit /b %ERRORLEVEL%\r\n')
PS1_ENTRY = """# gc_profile, installed: runs the frozen copy beside this file (gc_profile install writes it).
# SPDX-License-Identifier: 0BSD
$gcpWait = 0
while ((Test-Path -LiteralPath "$PSScriptRoot\\""" + MARKER + """") -and $gcpWait -lt """ + str(INSTALL_WAIT) + """) {
    Start-Sleep -Seconds 1; $gcpWait++
}
if ($MyInvocation.ExpectingInput) { $input | & "$PSScriptRoot\\gc_profile.d\\gc_profile.ps1" @args }
else { & "$PSScriptRoot\\gc_profile.d\\gc_profile.ps1" @args }
exit $LASTEXITCODE
"""
SH_ENTRY = """#!/bin/sh
# gc_profile, installed: runs the frozen copy beside this file (gc_profile install writes it).
# SPDX-License-Identifier: 0BSD
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
i=0
while [ -e "$here/""" + MARKER + """" ] && [ "$i" -lt """ + str(INSTALL_WAIT) + """ ]; do sleep 1; i=$((i + 1)); done
exec "$here/gc_profile.d/gc_profile" "$@"
"""


def add_commands(add) -> None:
    p = add("install", "copy this checkout to ~/bin (gc_profile.d) with gc_profile.cmd, .ps1 and sh entries, "
                       "as cc_profile and ag_profile install")
    p.add_argument("--destination", metavar="DIR", help="where the entries go (default ~/bin)")
    p.add_argument("--no-sync", action="store_true", help="do not build the copy's environment now (the first call "
                                                          "does)")


def _copy_tree(dest: Path) -> int:
    count = 0
    for name in COPIED_FILES:
        source = ROOT / name
        if source.exists():
            shutil.copy2(source, dest / name)
            count += 1
    for source in (ROOT / "src").rglob("*"):
        if "__pycache__" in source.parts or source.suffix == ".pyc" or not source.is_file():
            continue
        target = dest / source.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        count += 1
    return count


def _write(path: Path, text: str, *, executable: bool = False) -> None:
    path.write_bytes(text.encode("ascii"))
    if executable and os.name != "nt":
        path.chmod(0o755)


def install(destination: Path, *, sync: bool, out: Output) -> dict:
    from .fsutil import find_tool

    destination = destination.expanduser().resolve()
    if destination == ROOT or ROOT in destination.parents:
        raise UsageError("--destination must be outside the checkout.")
    destination.mkdir(parents=True, exist_ok=True)
    copy, staged, previous = destination / COPY_DIR, destination / f".{COPY_DIR}.new", destination / f"{COPY_DIR}.previous"
    shutil.rmtree(staged, ignore_errors=True)
    staged.mkdir()
    files = _copy_tree(staged)
    marker = destination / MARKER
    marker.write_text("installing\n", encoding="ascii")
    try:
        return _swap(destination, copy, staged, previous, files, sync=sync, out=out)
    finally:
        marker.unlink(missing_ok=True)


def _swap(destination: Path, copy: Path, staged: Path, previous: Path, files: int, *, sync: bool, out: Output) -> dict:
    from .fsutil import find_tool

    replaced = copy.exists()
    if replaced:
        shutil.rmtree(previous, ignore_errors=True)
        try:
            copy.rename(previous)
        except OSError as error:
            shutil.rmtree(staged, ignore_errors=True)
            raise GcError("install_in_use", f"The installed copy is in use and cannot be replaced: {error}",
                          hint="A keep-alive started from the installed command runs from it: stop it "
                               "(gc_profile -p P keepalive stop NAME), install, then start it again.") from None
    staged.rename(copy)
    synced = None
    if sync:
        # In place, after the rename: the environment records its project's path (the editable install), so one
        # built in the staging directory would point at a directory that no longer exists.
        uv = find_tool("uv")
        if uv is None:
            raise GcError("uv_missing", "uv is not on PATH: the installed copy cannot build its environment.",
                          hint="Install uv, or pass --no-sync (the first call of the installed command syncs).",
                          exit_code=2)
        out.info(f"Building the installed copy's environment from uv.lock ({copy})...")
        from .fsutil import no_window

        run = subprocess.run([uv, "sync", "--frozen", "--no-dev", "--quiet", "--project", str(copy)],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL, creationflags=no_window())
        if run.returncode != 0:
            raise GcError("install_failed", f"uv sync failed in the installed copy: {run.stderr.strip()[-400:]}",
                          hint="The copy is in place; its first call syncs again.")
        synced = True
    _write(destination / "gc_profile.cmd", CMD_ENTRY)
    _write(destination / "gc_profile.ps1", PS1_ENTRY)
    _write(destination / "gc_profile", SH_ENTRY, executable=True)
    on_path = any(Path(p).expanduser().resolve() == destination
                  for p in os.environ.get("PATH", "").split(os.pathsep) if p.strip())
    return {"destination": str(destination), "copy": str(copy), "files": files, "synced": synced,
            "previous": str(previous) if replaced else None, "onPath": on_path,
            "entries": [str(destination / n) for n in ("gc_profile.cmd", "gc_profile.ps1", "gc_profile")]}


def cmd_install(args, out: Output):
    data = install(Path(args.destination) if args.destination else Path.home() / "bin", sync=not args.no_sync,
                   out=out)
    if not data["onPath"]:
        out.warn(f"{data['destination']} is not on PATH; add it to call gc_profile by name.")
    out.result(data, lambda d: print(f"installed {d['files']} files to {d['copy']}"
                                     + (f" (the old copy: {d['previous']})" if d["previous"] else "")))


def register():
    from .cli import HANDLERS

    HANDLERS["install"] = cmd_install


register()
