# SPDX-License-Identifier: 0BSD
"""Portability: one atomic write path, owner-only files on Windows, config newline style,
executable POSIX shims, UTF-8 entry points and Git Bash path arguments."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from dot_bridge import __main__ as entry
from dot_bridge import fileio, install_mcp, msys_paths
from dot_bridge.cli import _build_parser
from dot_bridge.errors import ValidationError

ROOT = Path(__file__).resolve().parents[1]


def _sharing_violation() -> OSError:
    err = PermissionError(13, "The process cannot access the file because it is being used by another process")
    err.winerror = 32
    return err


def test_atomic_replace_rides_out_a_windows_sharing_violation(tmp_path, monkeypatch):
    src, dst = tmp_path / "a", tmp_path / "b"
    src.write_text("new", encoding="utf-8")
    real = os.replace
    failures = [_sharing_violation(), _sharing_violation()]

    def flaky(a, b):
        if failures:
            raise failures.pop()
        real(a, b)

    monkeypatch.setattr(fileio.os, "name", "nt")
    monkeypatch.setattr(fileio.os, "replace", flaky)
    monkeypatch.setattr(fileio, "REPLACE_BACKOFF_SECONDS", 0.0)
    fileio.atomic_replace(src, dst)
    assert dst.read_text(encoding="utf-8") == "new" and not failures


def test_atomic_replace_is_bounded_and_raises_other_errors_at_once(tmp_path, monkeypatch):
    calls: list[int] = []

    def always(a, b, err=None):
        calls.append(1)
        raise err

    monkeypatch.setattr(fileio.os, "name", "nt")
    monkeypatch.setattr(fileio, "REPLACE_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(fileio.os, "replace", lambda a, b: always(a, b, _sharing_violation()))
    with pytest.raises(PermissionError):
        fileio.atomic_replace("a", "b", attempts=4)
    assert len(calls) == 4
    calls.clear()
    monkeypatch.setattr(fileio.os, "replace", lambda a, b: always(a, b, FileNotFoundError(2, "gone")))
    with pytest.raises(FileNotFoundError):
        fileio.atomic_replace("a", "b")
    assert len(calls) == 1, "a missing source is not a sharing violation"
    calls.clear()
    monkeypatch.setattr(fileio.os, "name", "posix")
    monkeypatch.setattr(fileio.os, "replace", lambda a, b: always(a, b, _sharing_violation()))
    with pytest.raises(PermissionError):
        fileio.atomic_replace("a", "b")
    assert len(calls) == 1, "POSIX has no sharing violations to wait out"


def test_the_shared_writers_are_one_helper():
    from dot_bridge import auth, gateway, quota_cache

    assert gateway.atomic_write_text is fileio.atomic_write_text
    assert quota_cache._atomic_write_text is fileio.atomic_write_text
    assert auth.atomic_write_text is fileio.atomic_write_text
    assert install_mcp.atomic_write_bytes is fileio.atomic_write_bytes


def _aces(path: Path) -> list[str]:
    out = subprocess.run(["icacls", str(path)], capture_output=True, text=True, check=True).stdout
    return [line.strip() for line in out.splitlines() if ":(" in line]


@pytest.mark.skipif(os.name != "nt", reason="Windows ACLs")
def test_a_private_file_is_readable_by_its_owner_only(tmp_path):
    folder = tmp_path / "shared"
    folder.mkdir()
    subprocess.run(["icacls", str(folder), "/grant", "*S-1-5-32-545:(OI)(CI)RX"], capture_output=True, check=True)
    secret = folder / "managed-token.txt"
    assert fileio.atomic_write_text(secret, "a" * 64, private=True) is True
    aces = _aces(secret)
    assert len(aces) == 1 and "(I)" not in aces[0] and "(F)" in aces[0], aces
    assert secret.read_text(encoding="utf-8") == "a" * 64
    plain = folder / "plain.txt"
    fileio.atomic_write_text(plain, "x")
    assert any("BUILTIN\\Users" in ace or "S-1-5-32-545" in ace for ace in _aces(plain)), "only asked files change"


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_a_private_file_is_0600_on_posix(tmp_path):
    secret = tmp_path / "t"
    fileio.atomic_write_text(secret, "x", private=True)
    assert secret.stat().st_mode & 0o777 == 0o600


def test_the_exec_control_file_is_written_private(tmp_path, monkeypatch):
    from dot_bridge import exec_proxy

    seen: list[tuple[Path, bool]] = []
    monkeypatch.setattr(
        exec_proxy, "atomic_write_bytes", lambda path, data, private=False: seen.append((path, private))
    )
    proxy = exec_proxy.ExecWsProxy(upstream_url="ws://127.0.0.1:9", log_dir=tmp_path)
    proxy._write_control_file()
    assert seen == [(proxy.control_file, True)]


def test_posix_shims_are_written_executable_and_run_the_launcher_through_sh(tmp_path, monkeypatch):
    modes: dict[str, int] = {}
    real = fileio.atomic_write_bytes

    def spy(path, data, *, private=False, mode=None):
        modes[path.name] = mode
        return real(path, data, private=private, mode=mode)

    monkeypatch.setattr(install_mcp, "atomic_write_bytes", spy)
    install_mcp.install_launchers(dest_dir=tmp_path / "bin", root=tmp_path / "checkout")
    assert modes["dot_bridge"] == modes["dot_executor"] == 0o755
    assert modes["dot_bridge.cmd"] is None
    shim = (tmp_path / "bin" / "dot_bridge").read_text(encoding="utf-8")
    assert shim.startswith("#!/bin/sh\nexec /bin/sh ") and shim.endswith(' "$@"\n')


def test_atomic_write_sets_the_mode_before_the_file_appears(tmp_path, monkeypatch):
    chmods: list[tuple[str, int]] = []
    monkeypatch.setattr(fileio.os, "name", "posix")
    monkeypatch.setattr(fileio.os, "chmod", lambda p, m: chmods.append((str(p), m)))
    monkeypatch.setattr(fileio, "atomic_replace", lambda a, b, **_: chmods.append(("replace", 0)))
    fileio.atomic_write_bytes(tmp_path / "shim", b"#!/bin/sh\n", mode=0o755)
    assert chmods[0][1] == 0o755 and ".shim." in chmods[0][0] and chmods[1][0] == "replace"


def test_the_posix_launcher_is_executable_in_git():
    if not shutil.which("git"):
        pytest.skip("git not on PATH")
    if subprocess.run(["git", "rev-parse", "--git-dir"], cwd=ROOT, capture_output=True).returncode:
        pytest.skip("not a git checkout")
    record = subprocess.check_output(["git", "ls-files", "--error-unmatch", "-s", "dot_bridge"], cwd=ROOT, text=True)
    assert record.split()[0] == "100755"


def test_a_crlf_config_keeps_crlf_and_its_bom(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    original = '\ufeff# mine\r\nmodel = "gpt"\r\n\r\n[[skills]]\r\nname = "a"\r\n\r\n[features]\r\nx = true\r\n'
    (home / "config.toml").write_bytes(original.encode("utf-8"))
    install_mcp.update_codex_config(home)
    install_mcp.update_codex_provider_config(home, set_default=True)
    raw = (home / "config.toml").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw[3:].decode("utf-8")
    assert text.count("\n") == text.count("\r\n"), "every line ends CRLF"
    assert text.startswith("# mine\r\n") and '[[skills]]\r\nname = "a"' in text
    parsed = tomllib.loads(text)
    assert parsed["mcp_servers"]["dot_bridge"]["args"] == [
        "--codex-home",
        str(home.resolve()),
        "mcp",
    ]
    assert parsed["model_provider"] == "dot_bridge"
    assert parsed["skills"] == [{"name": "a"}] and parsed["features"] == {"x": True}
    install_mcp.update_codex_config(home, uninstall=True)
    text = (home / "config.toml").read_bytes()[3:].decode("utf-8")
    assert "mcp_servers" not in text and text.count("\n") == text.count("\r\n")


def test_an_lf_config_stays_lf(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_bytes(b'model = "gpt"\n')
    install_mcp.update_codex_provider_config(home, set_default=True)
    raw = (home / "config.toml").read_bytes()
    assert b"\r\n" not in raw and not raw.startswith(b"\xef\xbb\xbf")


def test_an_array_table_ends_the_bridge_section(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(
        # The launcher of an installation that is gone. Any other command would belong to somebody else.
        f"[mcp_servers.dot_bridge]\ncommand = '{tmp_path / 'gone' / 'dot_bridge'}'\n\n[[skills]]\nname = \"kept\"\n",
        encoding="utf-8",
    )
    install_mcp.update_codex_config(home)
    parsed = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    assert parsed["skills"] == [{"name": "kept"}] and "gone" not in parsed["mcp_servers"]["dot_bridge"]["command"]


def test_console_scripts_go_through_the_utf8_entries():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    scripts = tomllib.loads(text)["project"]["scripts"]
    assert scripts.pop("cg_profile") == "dot_bridge.__main__:cg_profile"
    assert scripts == {"dot_bridge": "dot_bridge.__main__:run", "dot-bridge": "dot_bridge.__main__:run"}


def test_run_makes_cp1252_streams_utf8(monkeypatch):
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")
    inp = io.TextIOWrapper(io.BytesIO(b""), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(sys, "stdin", inp)
    monkeypatch.setattr(sys, "argv", ["dot_bridge", "version"])
    printed: list[str] = []
    monkeypatch.setattr("dot_bridge.cli.main", lambda: printed.append(sys.stdout.encoding) or print("\u2713") or 0)
    with pytest.raises(SystemExit) as done:
        entry.run()
    assert done.value.code == 0 and printed == ["utf-8"]
    assert sys.stdin.encoding == "utf-8"
    sys.stdout.flush()
    assert out.buffer.getvalue().replace(b"\r\n", b"\n") == "\u2713\n".encode()


def test_the_console_script_prints_non_ascii_on_a_cp1252_pipe(tmp_path):
    env = {**os.environ, "PYTHONIOENCODING": "cp1252:strict", "PYTHONUTF8": "0"}
    code = "import sys; sys.argv=['dot_bridge','--help']; from dot_bridge.__main__ import run; run()"
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env, check=False)
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")[-400:]
    res.stdout.decode("utf-8")


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("/c/Users/user/x", "C:\\Users\\user\\x"),
        ("/D", "D:\\"),
        ("/d/", "D:\\"),
        ("relative/x", "relative/x"),
        ("~/x", "~/x"),
        ("C:\\Users\\user", "C:\\Users\\user"),
        ("//server/share/x", "//server/share/x"),
    ],
)
def test_msys_drive_paths_convert_without_help(raw, want):
    assert msys_paths.to_windows_path(raw) == want


def test_an_msys_path_without_a_drive_needs_cygpath_or_is_refused():
    assert msys_paths.to_windows_path("/tmp/x", cygpath=lambda v: "C:\\Temp\\x") == "C:\\Temp\\x"
    with pytest.raises(ValidationError):
        msys_paths.to_windows_path("/tmp/x")
    with pytest.raises(ValidationError):
        msys_paths.to_windows_path("/tmp/x", cygpath=lambda v: None)


def test_only_local_path_options_are_converted():
    parser = _build_parser(json_errors=True)
    argv = [
        "--codex-home",
        "/c/Users/user/.codex",
        "env",
        "exec",
        "--cwd",
        "/workspace",
        "--",
        "ls",
        "/c/data",
    ]
    out = msys_paths.convert_argv(argv, parser)
    assert out[:2] == ["--codex-home", "C:\\Users\\user\\.codex"]
    assert out[2:] == argv[2:], "a remote cwd and the command's own words are not ours to convert"
    out = msys_paths.convert_argv(["--codex-home=/c/h", "install", "--dest", "/c/bin", "--dry-run"], parser)
    assert out == ["--codex-home=C:\\h", "install", "--dest", "C:\\bin", "--dry-run"]
    assert msys_paths.convert_argv(["dot", "upload", "/c/f.txt"], parser) == ["dot", "upload", "C:\\f.txt"]
    for words in (["compute", "up", "n", "--spec"], ["compute", "apply", "n", "--spec"], ["compute", "spec", "check"]):
        assert msys_paths.convert_argv([*words, "/c/m.toml"], parser) == [*words, "C:\\m.toml"]
        assert msys_paths.convert_argv([*words, "named"], parser) == [*words, "named"]
    assert msys_paths.convert_argv(["--no-such-flag", "/c/x"], parser) == ["--no-such-flag", "/c/x"]
    with pytest.raises(ValidationError):
        msys_paths.convert_argv(["--codex-home", "/home/user/.codex", "profiles"], parser)


def test_every_path_like_option_is_classified():
    import argparse
    import re

    not_local = {
        "hedge_first_output",
        "cwd",
        "reply_root",
        "root_only",
        "data_dir",
        "path",
        "file",  # compute spec show --file has no value
    }  # remote paths, ids, flags; `path` is per command
    found: set[str] = set()

    def walk(parser: argparse.ArgumentParser) -> None:
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sub in action.choices.values():
                    walk(sub)
            elif re.search(r"(^|_)(home|dir|file|path|root|dest|config|out|output|from|bin)$", action.dest):
                found.add(action.dest)

    walk(_build_parser())
    allowed_other = {"all_claude_profiles", "allowed_file_root", "local_catalog", "tasks_json"} | not_local
    unclassified = found - msys_paths.LOCAL_PATH_DESTS - allowed_other - {"file_id"}
    assert not unclassified, f"classify these as local paths or not: {sorted(unclassified)}"


def test_the_launcher_markers_are_consumed_and_never_reach_a_child(monkeypatch):
    monkeypatch.setenv(msys_paths.MARKER_ENV, "1")
    monkeypatch.setenv(msys_paths.CYGPATH_ENV, "C:\\nope\\cygpath.exe")
    monkeypatch.setattr(msys_paths, "os", SimpleNamespace(name="nt"))
    out = msys_paths.maybe_convert(["--codex-home", "/c/x", "profiles"], lambda: _build_parser(json_errors=True))
    assert out == ["--codex-home", "C:\\x", "profiles"]
    assert msys_paths.MARKER_ENV not in os.environ and msys_paths.CYGPATH_ENV not in os.environ
    assert msys_paths.maybe_convert(["--codex-home", "/c/x"], _build_parser) == ["--codex-home", "/c/x"]


@pytest.mark.skipif(os.name != "nt" or not shutil.which("bash"), reason="Git Bash on Windows")
def test_git_bash_launcher_passes_a_converted_home(tmp_path):
    bash = shutil.which("bash")
    probe = subprocess.run([bash, "-c", "uname -s"], capture_output=True, text=True, check=False).stdout
    if not probe.startswith(("MINGW", "MSYS")):
        pytest.skip("bash is not Git Bash")
    dest = tmp_path / "shims"
    posix = "/" + dest.drive[0].lower() + dest.as_posix()[2:]
    res = subprocess.run(
        [bash, str(ROOT / "dot_bridge"), "--json", "install", "--dest", posix, "--dry-run"],
        env=dict(
            os.environ,
            UV_PROJECT_ENVIRONMENT=str(tmp_path / "launcher-env"),
            UV_OFFLINE="1",
            UV_PYTHON=sys._base_executable,
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=180,
    )
    assert res.returncode == 0, res.stderr[-600:]
    assert '"dest_dir"' in res.stdout and str(dest).replace("\\", "\\\\") in res.stdout


def test_doctor_says_where_each_version_comes_from_and_flags_a_guess(tmp_path, monkeypatch, capsys):
    import json

    from conftest import write_auth_json

    from dot_bridge import runtime_env
    from dot_bridge.cli import main

    home = tmp_path / "home"
    write_auth_json(home)
    monkeypatch.delenv("DOT_BRIDGE_CODEX_CLI_VERSION", raising=False)
    monkeypatch.setattr(runtime_env, "codex_candidates", lambda *a, **k: [])
    runtime_env.reset_runtime_caches()
    try:
        assert main(["--json", "--codex-home", str(home), "doctor"]) in (0, 1)
    finally:
        runtime_env.reset_runtime_caches()
    doc = json.loads(capsys.readouterr().out)
    assert doc["runtime"]["codex_cli"]["source"] == "default"
    assert doc["runtime"]["server_clock"] == {"measured": False}
    assert any("built-in CLI version" in line for line in doc["advisories"])


@pytest.mark.parametrize(("obeys_term", "want"), [(True, ["TERM"]), (False, ["TERM", "KILL"])])
def test_a_posix_tree_gets_sigterm_and_a_grace_before_sigkill(monkeypatch, obeys_term, want):
    import signal
    import types

    from dot_bridge import runtime_env

    sent: list[str] = []
    alive = [True]

    def killpg(pgid, sig):
        if sig == 0:
            if not alive[0]:
                raise ProcessLookupError
            return
        sent.append({signal.SIGTERM: "TERM"}.get(sig, "KILL"))
        if sig == signal.SIGTERM and obeys_term:
            alive[0] = False

    fake_os = types.SimpleNamespace(
        name="posix", killpg=killpg, getpgid=lambda pid: pid, getpgrp=lambda: 1, kill=killpg
    )
    monkeypatch.setattr(runtime_env, "os", fake_os)
    monkeypatch.setattr(runtime_env, "_exited", lambda pid: False)
    if not hasattr(signal, "SIGKILL"):
        monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    runtime_env.terminate_process_tree(4242, grace_seconds=0.2)
    assert sent == want


@pytest.mark.skipif(os.name != "nt", reason="Windows managed records")
def test_legacy_gateway_record_requires_the_same_instance(tmp_path, monkeypatch):
    import psutil

    from dot_bridge import gateway

    args = ["python", "-P", "-m", "dot_bridge.gateway", "--codex-home", str(tmp_path), "--instance", "original"]
    proc = SimpleNamespace(create_time=lambda: 123.0, cmdline=lambda: args)
    monkeypatch.setattr(psutil, "Process", lambda pid: proc)
    root = tmp_path / ".dot_bridge"
    assert gateway._recorded_start(root, dict(pid=123, instance="original")) == 123.0
    assert gateway._recorded_start(root, dict(pid=123, instance="original", process_created=None)) == 123.0
    assert gateway._recorded_start(root, dict(pid=123, instance="original", process_created=99.0)) == 99.0
    assert gateway._recorded_start(root, dict(pid=123, instance="other")) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows handles")
def test_windows_tree_requires_the_original_root(tmp_path):
    import time

    from dot_bridge import runtime_env

    ready = tmp_path / "ready"
    code = (
        "import subprocess, sys, time, pathlib; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "pathlib.Path(sys.argv[1]).write_text(str(p.pid)); time.sleep(30)"
    )
    with subprocess.Popen([sys.executable, "-c", code, str(ready)]) as root:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() or not ready.read_text():
                assert time.monotonic() < deadline
                time.sleep(0.02)
            import psutil

            child = psutil.Process(int(ready.read_text()))
            started = runtime_env.windows_start(root.pid)
            assert started is not None
            runtime_env.terminate_process_tree(root.pid)
            runtime_env.terminate_process_tree(root.pid, started=started - 1)
            assert root.poll() is None and child.is_running()
            runtime_env.terminate_process_tree(root)
            root.wait(timeout=5)
            child.wait(timeout=5)
        finally:
            if root.poll() is None:
                root.kill()


def test_msys_pre_parse_prints_nothing(capsys):
    """The silent pre-parse must not print help or errors; the real parse prints them once."""
    parser = _build_parser()
    for argv in (["serve", "--help"], ["serve", "--port", "not-a-number"]):
        assert msys_paths.convert_argv(argv, parser) == argv
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == ""


@pytest.mark.parametrize("persistent", [False, True])
def test_slot_release_during_windows_reader(tmp_path, monkeypatch, persistent):
    from dot_bridge.container_lock import ContainerLock

    lock = ContainerLock(tmp_path)
    lock.acquire(client="test", session="synthetic", worker="ci")
    real = Path.unlink
    calls = []

    def busy(path, *args, **kwargs):
        if path == lock.path:
            assert lock.mutex.is_locked
            calls.append(path)
            if persistent or len(calls) == 1:
                raise _sharing_violation()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", busy)
    monkeypatch.setattr(fileio, "_transient", lambda exc: getattr(exc, "winerror", None) == 32)
    monkeypatch.setattr(fileio, "REPLACE_BACKOFF_SECONDS", 0)
    if persistent:
        with pytest.raises(PermissionError):
            lock.release(session="synthetic", worker="ci", stopped=True)
        assert len(calls) == fileio.REPLACE_ATTEMPTS and lock.holder()["worker"] == "ci"
    else:
        assert lock.release(session="synthetic", worker="ci", stopped=True) == "released"
        assert len(calls) == 2 and lock.holder() is None


@pytest.mark.skipif(os.name != "nt", reason="Git Bash drive path")
def test_launcher_preview_selects_scratch_environment(tmp_path, monkeypatch):
    from types import SimpleNamespace

    calls = []

    def run(argv, **options):
        if argv[-1] == "uname -s":
            return SimpleNamespace(stdout="MSYS")
        calls.append(options.get("env", {}))
        dest = str(tmp_path / "shims").replace("\\", "\\\\")
        return SimpleNamespace(returncode=0, stdout=f'{{"dest_dir":"{dest}"}}')

    monkeypatch.setattr(subprocess, "run", run)
    test_git_bash_launcher_passes_a_converted_home(tmp_path)
    assert Path(calls[0]["UV_PROJECT_ENVIRONMENT"]).parent == tmp_path


@pytest.mark.parametrize(
    "verb,expected",
    [
        ("push", [r"C:\work", "/c/work"]),
        ("pull", ["/c/work", r"C:\work"]),
    ],
)
def test_msys_transfer_converts_only_local_operand(verb, expected):
    argv = ["env", verb, "/c/work", "/c/work"]
    assert msys_paths.convert_argv(argv, _build_parser())[-2:] == expected


def test_msys_native_push_recovers_remote_git_prefix():
    argv = ["env", "push", "C:/files/a", "C:/Program Files/Git/workspace/a"]
    converted = msys_paths.convert_argv(argv, _build_parser(), cygpath=lambda _: "C:/Program Files/Git/")
    assert converted[-2:] == ["C:/files/a", "/workspace/a"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_exec_kill_counts_a_match_that_ended_with_an_earlier_one(monkeypatch):
    from dot_bridge import exec_store

    child = "import time; print('up', flush=True); time.sleep(30)"
    start = f"p = subprocess.Popen([sys.executable, '-c', {child!r}])"
    parent = f"import subprocess, sys; {start}; print(p.pid, flush=True); p.wait()"
    with subprocess.Popen([sys.executable, "-c", parent], stdout=subprocess.PIPE, text=True) as root:
        try:
            first = sorted((root.stdout.readline(), root.stdout.readline()))
            leaf = int(first[0])
            real = exec_store.terminate_process_tree

            def stop(pid, *, started):
                out = real(pid, started=started)
                if pid == leaf:
                    root.wait(timeout=10)
                return out

            monkeypatch.setattr(exec_store, "_scan_linux_proc_env", lambda *a: [leaf, root.pid])
            monkeypatch.setattr(exec_store, "terminate_process_tree", stop)
            out = exec_store.find_and_kill_dot_processes("thread-1")
            assert out["killed_pids"] == [leaf, root.pid] and "skipped" not in out
            again = exec_store.find_and_kill_dot_processes("thread-1")
            assert again["killed_pids"] == []
            assert [row["reason"] for row in again["skipped"]] == ["already_gone", "already_gone"]
        finally:
            root.kill()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="A process that nobody has waited for yet")
def test_a_process_that_has_ended_is_never_called_unstoppable(monkeypatch):
    from dot_bridge import exec_store

    ended = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        os.waitid(os.P_PID, ended.pid, os.WEXITED | os.WNOWAIT)  # It has ended, and it is still listed.
        monkeypatch.setattr(exec_store, "_scan_linux_proc_env", lambda *a: [ended.pid])
        monkeypatch.setattr(exec_store, "terminate_process_tree", lambda *a, **kw: set())
        out = exec_store.find_and_kill_dot_processes("thread-1")
        assert out["skipped"] == [{"pid": ended.pid, "reason": "already_gone"}]
    finally:
        ended.wait()


def test_machine_run_keeps_host_workdir_and_converts_local_prompt():
    parser = _build_parser()
    for workdir in (["--dir", "/c/work"], ["--workdir=/c/work"]):
        argv = ["machine", "run", "host", "review", "/c/work", *workdir]
        args = parser.parse_args(msys_paths.convert_argv(argv, parser))
        assert args.workdir == "/c/work"
        assert str(args.prompt_file) == r"C:\work"


def test_git_bash_keeps_the_folder_of_a_job_and_converts_each_local_place_of_a_copy():
    fold = {"/": "C:\\Program Files\\Git\\"}.get
    job = ["compute", "job", "start", "dev", "--dir", "C:/Program Files/Git/workspace/app", "--", "make"]
    assert msys_paths.convert_argv(job, _build_parser(), cygpath=fold)[5] == "/workspace/app"
    words = ["compute", "copy", "dev:/workspace/x", "/c/a", "--to", "/d/b", "--to", "two:/workspace/x"]
    changed = msys_paths.convert_argv(words, _build_parser(), cygpath=fold)
    assert changed[3:] == ["C:\\a", "--to", "D:\\b", "--to", "two:/workspace/x"]
