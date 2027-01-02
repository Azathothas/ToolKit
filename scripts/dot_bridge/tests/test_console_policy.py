# SPDX-License-Identifier: 0BSD
"""Check every Python process launch that can execute on the Windows PC."""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "src/dot_bridge"
SUBPROCESS = {"Popen", "run", "check_call", "check_output", "call", "getoutput", "getstatusoutput"}
ASYNC = {"create_subprocess_exec", "create_subprocess_shell"}
# These are complete programs installed on the lease, or POSIX implementations selected by the caller.
POSIX = {
    # Staged by compute_clone_wire, read over SSH stdin, or sent by replace_work and clone_operation.
    "compute_clone_activate",
    "compute_clone_files",
    "compute_clone_guest",
    "compute_clone_packages",
    "compute_clone_group",
    "compute_clone_link",
    "compute_clone_pause",
    # Sent to the lease by compute_spec_job and compute_spec_export.
    "compute_spec_guest",
    "compute_spec_inventory",
    "replace_repos",
    "env_docker_guest",
    "group_door",
    "job_remote",
    "machine_agent",
    "machine_crew",
    "posix_install",
    "relay_copy",
    "replace_files",
    "replace_left",
    "replace_writers",
    "share_door",
    "ssh_guard",
    "ssh_keeper",
    "tailnet_dial",
}
# Only these specific source strings are sent to the lease. Host Python in the same module remains covered.
REMOTE_TEXT = {
    ("compute_admission", "TOOLS"),
    ("compute_fleet_end", "HOLDINGS"),
    ("compute_fleet_look", "CHECK"),
    ("compute_guest", "LEASE_CA"),
    ("compute_guest", "probe"),
    ("compute_guest_bake", "FINISH"),
    ("compute_guest_bake", "DETECT_CA"),
    ("compute_probe_quiet", "GUEST"),
    ("compute_replace_tailnet", "RENAME"),
    ("compute_save", "RECHECK"),
    ("compute_session", "GUEST_IDENTITY"),
    ("compute_unsaved", "LOOK"),
}
EMBEDDED = re.compile(
    r"\b(?:subprocess\.(?:Popen|run|call|check_output|check_call)|asyncio\.create_subprocess_(?:exec|shell)|os\.(?:startfile|system|popen))\s*\("
)
# Each exception identifies a particular launch, by its module, function and API.
# These helpers ship verbatim inside the fixed installer. Audit any divergence as PC code.
INSTALLER_PROGRAMS = {
    "upgrade_install": "fixed launcher, started by the client",
    "release_archive": "fixed launcher, started by the client",
}

EXCEPTIONS = {
    ("install_mcp", "inspect_server", "subprocess.run"): "fixed launcher, started by the client",
    ("hosts", "find_claude_cli", "subprocess.run"): "fixed launcher, started by the client",
    ("hosts", "update", "subprocess.run"): "fixed launcher, started by the client",
    ("login_entry", "hand_over", "subprocess.call"): "fixed launcher, started by the client",
    ("user_scheduler", "run", "subprocess.run"): "fixed launcher, started by the client",
    ("user_scheduler", "last_task_result", "subprocess.run"): "fixed launcher, started by the client",
    ("user_scheduler", "check", "subprocess.run version"): "fixed launcher, started by the client",
    ("user_scheduler", "check", "subprocess.run --codex-home"): "fixed launcher, started by the client",
    ("release_layout", "forward", "subprocess.call"): "fixed launcher, started by the client",
    ("copy_peer", "certificate", "subprocess.run"): "The TLS server certificate is generated on the lease.",
    ("machine_link", "_computer", "subprocess.run"): "ioreg runs only on Darwin.",
    ("worker_plane", "_process_start", "subprocess.check_output"): "ps is the POSIX process identity fallback.",
    ("exec_wrapper", "passthrough_exec", "os.execve"): "Only the POSIX branch replaces itself.",
    ("login_entry", "hand_over", "os.execv"): "The Windows branch returns before the fcntl lease.",
    ("build_info", "git", "subprocess.run"): "The build hook loads this standalone file before package installation.",
}


def dotted(node, aliases):
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return dotted(node.value, aliases) + "." + node.attr
    return ""


def launches(name):
    mod, _, leaf = name.rpartition(".")
    return (
        mod in {"subprocess", "asyncio.subprocess", "launch"}
        and leaf in SUBPROCESS
        or mod in {"asyncio", "asyncio.subprocess"}
        and leaf in ASYNC
        or name in {"psutil.Popen", "anyio.open_process", "anyio.run_process", "_winapi.CreateProcess"}
        or leaf in {"subprocess_exec", "subprocess_shell"}
        or mod == "os"
        and (leaf.startswith(("spawn", "exec", "posix_spawn")) or leaf in {"popen", "system", "startfile"})
    )


def names(expr):
    return {n.id for n in ast.walk(expr) if isinstance(n, ast.Name)}


def has_flag(expr):
    return "NO_WINDOW" in names(expr) or any(
        isinstance(n, ast.Subscript) and ast.unparse(n) == "BACKGROUND['creationflags']" for n in ast.walk(expr)
    )


def protected(call, scope):
    # Follow the options prepared for the actual launch. The POSIX arm of a conditional can set different options.
    for kw in call.keywords:
        if kw.arg == "creationflags":
            if has_flag(kw.value):
                return True
            flags = names(kw.value)
            if any(
                isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id in flags for t in n.targets)
                and has_flag(n.value)
                for n in ast.walk(scope)
            ):
                return True
        if kw.arg is not None:
            continue
        value = ast.unparse(kw.value)
        if value in {"BACKGROUND", "QUIET", "terminal_options()", "takeover_options()"}:
            return True
        for n in ast.walk(scope):
            if isinstance(n, ast.Assign):
                for target in n.targets:
                    if (
                        ast.unparse(target) == value
                        and has_flag(n.value)
                        and any(isinstance(k, ast.Constant) and k.value == "creationflags" for k in ast.walk(n.value))
                    ):
                        return True
                    if ast.unparse(target) == f"{value}['creationflags']" and has_flag(n.value):
                        return True
            if isinstance(n, ast.Call) and ast.unparse(n.func) == f"{value}.update" and n.args and has_flag(n.args[0]):
                return True
    return False


def violations(source, module):
    tree = ast.parse(source)
    issues = []
    allowed = set(EXCEPTIONS)
    aliases = {}
    parents = {}
    for node in ast.walk(tree):
        parents.update({child: node for child in ast.iter_child_nodes(node)})
        if isinstance(node, ast.Import):
            aliases.update((n.asname or n.name, n.name) for n in node.names)
        if isinstance(node, ast.ImportFrom) and node.module in {
            "subprocess",
            "asyncio",
            "asyncio.subprocess",
            "os",
            "psutil",
            "anyio",
            "_winapi",
        }:
            if any(n.name == "*" for n in node.names):
                issues.append((node.lineno, "use explicit process API imports"))
            aliases.update((n.asname or n.name, node.module + "." + n.name) for n in node.names)
    imports_policy = any(
        isinstance(n, ast.ImportFrom) and n.module and n.module.split(".")[-1] == "windows_console"
        for n in ast.walk(tree)
    )
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, (str, bytes)) and EMBEDDED.search(str(n.value)):
            assignment = n
            while assignment in parents and not isinstance(assignment, (ast.Assign, ast.FunctionDef)):
                assignment = parents[assignment]
            variable = ast.unparse(assignment.targets[0]) if isinstance(assignment, ast.Assign) else ""
            if (module, variable) == ("auth", "_DETACH"):
                embedded = ast.parse(n.value)
                starts = [
                    call
                    for call in ast.walk(embedded)
                    if isinstance(call, ast.Call) and launches(ast.unparse(call.func))
                ]
                guarded = len(starts) == 1 and any(
                    kw.arg is None and ast.unparse(kw.value) == "way" for kw in starts[0].keywords
                )
                if (
                    not guarded
                    or "flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP" not in n.value
                ):
                    issues.append((n.lineno, "standalone app-server launch options"))
                continue
            if (module, variable) not in REMOTE_TEXT:
                issues.append((n.lineno, "embedded launch requires review"))
        if not isinstance(n, (ast.Name, ast.Attribute)) or not isinstance(n.ctx, ast.Load):
            continue
        name = dotted(n, aliases)
        if name in {"subprocess.CREATE_NEW_CONSOLE", "subprocess.DETACHED_PROCESS"}:
            issues.append((n.lineno, "flag overrides CREATE_NO_WINDOW"))
        parent = parents[n]
        selected = (module, name) in {("compute_copy", "launch"), ("tailnet_worker", "self.run")}
        if not (launches(name) or selected and isinstance(parent, ast.Call) and parent.func is n):
            continue
        if isinstance(parent, ast.Subscript):
            call = parents[parent]
            if isinstance(call, ast.Call) and call.func is parent and parent.value is n:
                n, parent = parent, call
        if not isinstance(parent, ast.Call) or parent.func is not n:
            # Type annotations, subclassing and the three known selections of the Popen/run callable.
            if isinstance(parent, (ast.Subscript, ast.arg, ast.ClassDef, ast.AnnAssign, ast.FunctionDef)) or (
                isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.BitOr)
            ):
                continue
            if isinstance(parent, ast.Tuple) and isinstance(parents[parent], ast.Subscript):
                continue  # tuple[subprocess.Popen, ...] in return annotations
            if module == "ssh_family" and (
                isinstance(parent, ast.Assign)
                and ast.unparse(parent.targets[0]) == "_native_popen"
                or isinstance(parent, ast.Compare)
            ):
                continue
            if module == "compute_copy" and isinstance(parent, ast.IfExp) and name == "subprocess.Popen":
                continue
            if module == "tailnet_worker" and isinstance(parent, ast.arguments) and name == "subprocess.run":
                continue
            issues.append((n.lineno, name + " passed indirectly"))
            continue
        scope = parent
        posix = False
        while scope in parents and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prev, scope = scope, parents[scope]
            if isinstance(scope, ast.If) and prev in scope.body and ast.unparse(scope.test) == "os.name != 'nt'":
                posix = True
        function = getattr(scope, "name", "")
        if posix or imports_policy and protected(parent, scope):
            continue
        key = module, function, name
        if key == ("user_scheduler", "check", "subprocess.run") and parent.args:
            argv = parent.args[0]
            if isinstance(argv, ast.List) and len(argv.elts) > 1 and isinstance(argv.elts[1], ast.Constant):
                key = module, function, f"{name} {argv.elts[1].value}"
        if key in allowed:
            if module != "build_info" or any(
                kw.arg == "creationflags" and "CREATE_NO_WINDOW" in ast.unparse(kw.value) for kw in parent.keywords
            ):
                allowed.remove(key)
                continue
        if module == "ssh_family" and parent.args and "_command(argv, options)" in ast.unparse(parent.args[0]):
            continue  # _command combines console and job flags before passing these same options to Popen or asyncio.
        issues.append((n.lineno, name))
    return issues


def test_pc_starts_use_console_options():
    problems = []
    for path in ROOT.rglob("*.py"):
        if "guest_kit" in path.parts or path.stem in POSIX:
            continue
        source = path.read_text(encoding="utf-8")
        if path.stem in INSTALLER_PROGRAMS and source.rstrip() in (ROOT.parents[1] / "install.ps1").read_text(
            encoding="utf-8"
        ):
            continue
        if any(
            word in source
            for word in ("subprocess", "os.", "import os", "from os import", "psutil", "anyio", "_winapi")
        ):
            for line, reason in violations(source, path.stem):
                problems.append(f"{path.relative_to(ROOT)}:{line} {reason}")
    assert not problems, "\n" + "\n".join(problems)


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess as sp\nsp.run(['git'])",
        "from asyncio import create_subprocess_exec as spawn\nspawn('ssh')",
        "async def run(loop): await loop.subprocess_exec(None, 'ssh')",
        "from asyncio.subprocess import create_subprocess_exec as spawn\nspawn('ssh')",
        "from subprocess import *\nrun(['git'])",
        "from psutil import Popen as start\nstart(['node'])",
        "from .windows_console import NO_WINDOW\nimport subprocess as sp\nsp.Popen(['ssh'], creationflags=NO_WINDOW | sp.DETACHED_PROCESS)",
        "import os\nos.startfile('file')",
        "import subprocess as sp\nlaunch = sp.Popen\nlaunch(['node'])",
        "from subprocess import run\nrun(['uv'], creationflags=0)",
        "from subprocess import Popen\nPopen[bytes](['ssh'])",
        "import subprocess as sp\nsp.Popen(['uv'], creationflags=sp.CREATE_NO_WINDOW)",
        "import subprocess as sp\nBACKGROUND = {}\nsp.Popen(['ssh'], **BACKGROUND)",
        "import subprocess\nscript = \"subprocess.run(['ssh'])\"",
    ],
)
def test_unprotected_launch_is_rejected(source):
    assert violations(source, "future_module")


def test_installer_keeps_the_public_launcher():
    source = (ROOT.parents[1] / "install.ps1").read_text(encoding="utf-8")
    assert "$bridge = Join-Path $bin 'dot_bridge.exe'" in source
    assert "pythonw.exe" not in source.lower()


PIPES = {"stdin", "stdout", "stderr", "capture_output", "input"}


def silent_starts(source):
    """Starts without a window that name no pipe: on Windows such a program gets none of ours."""
    found = []
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call) or ast.unparse(call.func).split(".")[-1] not in {"run", "call", "Popen"}:
            continue
        flags = {ast.unparse(kw.value) for kw in call.keywords if kw.arg is None}
        hidden = flags & {"BACKGROUND", "QUIET", "terminal_options()"} or any(
            kw.arg == "creationflags" and has_flag(kw.value) for kw in call.keywords
        )
        others = flags - {"BACKGROUND", "QUIET", "terminal_options()"}  # A dictionary can name them: looked at by hand.
        if hidden and not others and not PIPES & {kw.arg for kw in call.keywords}:
            found.append(call.lineno)
    return found


def test_no_program_is_started_silently_without_its_pipes():
    assert silent_starts("subprocess.call(argv, env=env, **BACKGROUND)") == [1]
    assert not silent_starts("subprocess.call(argv, stdin=0, stdout=1, stderr=2, **BACKGROUND)")
    found = {
        path.relative_to(ROOT).as_posix(): lines
        for path in ROOT.rglob("*.py")
        if path.stem not in POSIX and (lines := silent_starts(path.read_text(encoding="utf8")))
    }
    found.pop("renewal.py", None)  # held_by_job() asks with a process that never runs an instruction.
    assert not found, "Name stdin, stdout and stderr, or take windows_console.takeover_options()."
