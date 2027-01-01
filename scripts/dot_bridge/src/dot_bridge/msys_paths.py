# SPDX-License-Identifier: 0BSD
"""Git Bash (MSYS) paths in local path arguments, converted for Windows Python.

The POSIX launcher sets MSYS_NO_PATHCONV=1 under Git Bash so that a value such as
`/root/task` (an agent name) is not mangled into `C:/Program Files/Git/root/task`. The
price is that a real path arrives as `/c/Users/user/x` (bash also expands `~` to that),
which Windows Python reads as `C:\\c\\Users\\user\\x`. The launcher therefore marks the run
(DOT_BRIDGE_MSYS_ARGS=1, DOT_BRIDGE_CYGPATH=<cygpath.exe>) and `convert_argv` rewrites
exactly the values of LOCAL PATH options, nothing else:

- `/c/...` (a drive) becomes `C:\\...` without help;
- any other absolute POSIX path (`/tmp/x`, `/usr/...`) goes through `cygpath -w`, and
  without cygpath it is refused with a ValidationError, never passed on to land in a
  wrong folder;
- remote paths (`env exec --cwd`, `env read PATH`) and every non-path value are untouched.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from .windows_console import BACKGROUND
from .errors import ValidationError
from .registry import process as bridge_env

MARKER_ENV = "DOT_BRIDGE_MSYS_ARGS"
CYGPATH_ENV = "DOT_BRIDGE_CYGPATH"

# argparse dests that name a file or folder on THIS machine (a test walks the parser and
# fails when a new path-like option is neither here nor in REMOTE_OR_NOT_PATH).
LOCAL_PATH_DESTS = frozenset(
    {
        "allowed_file_root",
        "cg_config",
        "claude_cli",
        "claude_config_dir",
        "claude_desktop_dir",
        "claude_dir",
        "codex_bin",
        "codex_home",
        "copy_to",
        "dest",
        "from_file",
        "guest_inbox",
        "prompt_file",
        "ssh_config",
        "ssh_program",
        "fleet_file",
        "log_dir",
        "log_file",
        "diagnostic_log_file",
        "out",
        "output",
        "result_root",
        "setup_file",
        "spec",
        "mcp_result_root",
        "tailscale_oauth_file",
        "tailscale_credential_file",
        "tasks_file",
        "token_file",
        "worker_pc_root",
        "workspace_root",
    }
)
# Options that name a path on a registered Linux machine.
REMOTE_PATH_OPTIONS = {"--client": "machine_client", "--dir": "machine_folder", "--workdir": "workdir"}
# Positional local paths, by command.
LOCAL_PATH_POSITIONALS = {
    "dot upload": ("path",),
    "dot download": ("dest",),
    "compute copy": ("source", "destination"),
    "compute spec": ("source",),
}

_DRIVE_RE = re.compile(r"^/([A-Za-z])(?:/(.*))?$")


def to_windows_path(value: str, *, cygpath: Callable[[str], str | None] | None = None) -> str:
    """An MSYS absolute path as a Windows path; anything else unchanged."""
    if not value.startswith("/") or value.startswith("//"):
        return value  # relative, `~`, a Windows path or a UNC path: Windows Python reads them as they are
    match = _DRIVE_RE.match(value)
    if match:
        rest = (match.group(2) or "").replace("/", "\\")
        return f"{match.group(1).upper()}:\\{rest}"
    converted = cygpath(value) if cygpath is not None else None
    if not converted:
        raise ValidationError(
            f"{value!r} is a Git Bash path with no drive letter, and cygpath is not available to convert it. "
            "Pass a Windows path (C:\\...) or a /c/... path."
        )
    return converted


def run_cygpath(executable: str) -> Callable[[str], str | None]:
    def convert(value: str) -> str | None:
        try:
            res = subprocess.run(
                [executable, "-w", value], capture_output=True, text=True, timeout=5, check=False, **BACKGROUND
            )
        except (OSError, subprocess.SubprocessError):
            return None
        out = (res.stdout or "").strip()
        return out if res.returncode == 0 and out else None

    return convert


def _path_values(ns: argparse.Namespace) -> list[str]:
    values: list[str] = []
    command = " ".join(
        filter(
            None, (getattr(ns, "command", None), getattr(ns, "dot_action", None) or getattr(ns, "compute_action", None))
        )
    )
    wanted = set(LOCAL_PATH_DESTS) | set(LOCAL_PATH_POSITIONALS.get(command, ()))
    for dest in wanted:
        raw = getattr(ns, dest, None)
        for item in raw if isinstance(raw, list) else [raw]:
            # A Path that argparse built on Windows shows backslashes. The word on the command line has none.
            text = item.as_posix() if isinstance(item, Path) else str(item)
            if item is not None and text.startswith("/"):
                values.append(text)
    return values


def convert_argv(
    argv: Sequence[str],
    parser: argparse.ArgumentParser,
    *,
    cygpath: Callable[[str], str | None] | None = None,
) -> list[str]:
    """Return argv with every local-path value converted. An argv the parser refuses is
    returned unchanged, so the real parse reports it."""

    class Argument(str):
        """Preserve each positional operand's identity when two paths have the same spelling."""

    indexed = [Argument(word) for word in argv]
    # The real parse prints help and errors; this silent pre-parse must not print them twice.
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ns, _unknown = parser.parse_known_args(indexed)
    except (SystemExit, ValidationError):
        return list(argv)
    written = [value for value in _path_values(ns) if any(w == value or w.endswith("=" + value) for w in argv)]
    mapping = {value: to_windows_path(value, cygpath=cygpath) for value in written}

    def original(value: str) -> str:
        # A native entry point invoked directly from Git Bash receives already
        # rewritten arguments. Undo only its own installation prefix on remote paths.
        normalized = value.replace("\\", "/")
        if re.match(r"^[A-Za-z]:/", normalized) and cygpath:
            root = (cygpath("/") or "").replace("\\", "/").rstrip("/")
            if root and normalized.casefold().startswith(root.casefold() + "/"):
                return normalized[len(root) :]
        return value

    remote_options = {flag for flag, dest in REMOTE_PATH_OPTIONS.items() if getattr(ns, dest, None)}
    if getattr(ns, "machine_action", None) == "run":
        remote_options.add("--dir")  # Alias for --workdir on this command.
    out: list[str] = []
    transfer = ns.command == "env" and hasattr(ns, "local")
    for index, token in enumerate(indexed):
        if getattr(ns, "job_action", None) == "start" and any(token is arg for arg in ns.argv):
            out.append(str(token))
            continue
        if index and indexed[index - 1] in remote_options:
            out.append(original(token))
            continue
        opt, eq, value = token.partition("=")
        if eq and opt in remote_options:
            out.append(f"{opt}={original(value)}")
            continue
        if transfer and token is ns.local:
            out.append(to_windows_path(token, cygpath=cygpath))
            continue
        if transfer and token is ns.remote:
            out.append(original(str(token)))
            continue
        if token in mapping:
            out.append(mapping[token])
            continue
        out.append(f"{opt}={mapping[value]}" if eq and opt.startswith("--") and value in mapping else token)
    return out


def in_git_bash():
    """Something above this process was a Git Bash. The shell of the person can be another one: every program that a
    Git Bash started hands the variable down. So never choose by it what to print."""
    return bool(bridge_env.get("MSYSTEM"))


def windows_line(words):
    """One line that Command Prompt, both PowerShells and Git Bash read alike, or None if there is none."""
    out = []
    for word in words:
        if re.fullmatch(r"[A-Za-z0-9_./:=+-]+", word):
            out.append(word)
        elif not word or word.endswith("\\") or "\\\\" in word or re.search(r'[$`%!"\u201c-\u201e\r\n]', word):
            return None  # One of them would replace a part or end the word there.
        else:
            out.append(f'"{word}"')
    return " ".join(out)


def bridge_command(words, *, windows=None):
    """One line that starts this program: for every shell on Windows where there is one, else for PowerShell."""
    from .owned_compute import _display_command

    # The bare name of the program: a quoted one would need the call operator of PowerShell.
    line = windows_line(["dot_bridge", *words[1:]]) if (os.name == "nt" if windows is None else windows) else None
    return line or _display_command(words)["action"]


def maybe_convert(argv: list[str], build_parser: Callable[[], argparse.ArgumentParser]) -> list[str]:
    """Convert when the launcher marked a Git Bash run on Windows; the markers never reach a child."""
    marked = bridge_env.pop(MARKER_ENV, None) == "1"
    cygpath_exe = bridge_env.pop(CYGPATH_ENV, None)
    if os.name != "nt":
        return argv
    if not marked and in_git_bash():
        cygpath_exe = shutil.which("cygpath")
        marked = bool(cygpath_exe)
    if not marked:
        return argv
    return convert_argv(argv, build_parser(), cygpath=run_cygpath(cygpath_exe) if cygpath_exe else None)
