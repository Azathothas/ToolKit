"""Shared pytest fixtures and offline network guard for dot_bridge.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

TESTS_DIR = Path(__file__).resolve().parent
SRC_DIR = TESTS_DIR.parent / "src"
OFFLINE_DIR = TESTS_DIR / "offline"
TEST_RUN = pytest.StashKey[str]()
sys.path.insert(0, str(SRC_DIR))
sys.path.insert(0, str(OFFLINE_DIR))

import db_offline_guard  # noqa: E402
import process_watch  # noqa: E402

os.environ["PYTHONPATH"] = os.pathsep.join([str(OFFLINE_DIR), *[p for p in [os.environ.get("PYTHONPATH")] if p]])


def pytest_configure(config: pytest.Config) -> None:
    """No process of a test outlives the run, also when the run is killed."""
    if not config.option.collectonly:
        config.stash[TEST_RUN] = process_watch.start()


def pytest_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    """Name the tests without a sure end of what they started. The watcher ends these processes now."""
    run = config.stash.get(TEST_RUN, None)
    for proc, test in process_watch.marked(run) if run else ():
        try:
            terminalreporter.write_line(f"LEFT BEHIND by {test or 'an unknown test'}: {proc.cmdline()[:4]}")
        except Exception:  # It ended meanwhile.
            continue


def pytest_sessionstart(session: pytest.Session) -> None:
    """Suppress Windows hard-error dialogs in pytest and its child processes."""
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.windll.kernel32
        # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
        kernel.SetErrorMode(kernel.GetErrorMode() | 0x0001 | 0x0002 | 0x8000)


def pe_header(machine: int = 0x8664) -> bytes:
    """Minimal Windows header for tests that mock the actual process."""
    dos = bytearray(64)
    dos[:2] = b"MZ"
    dos[60:64] = (64).to_bytes(4, "little")
    return bytes(dos) + b"PE\0\0" + machine.to_bytes(2, "little")


def make_test_jwt(
    *,
    email: str = "tester@example.com",
    account_id: str = "acct-test-001",
    user_id: str = "user-test-001",
    plan_type: str = "plus",
    is_fedramp: bool = False,
    exp: int | None = None,
    extra_auth: dict[str, Any] | None = None,
) -> str:
    """Build a synthetic unsigned JWT string for offline tests."""
    header = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    auth_block: dict[str, Any] = {
        "chatgpt_account_id": account_id,
        "chatgpt_user_id": user_id,
        "chatgpt_plan_type": plan_type,
        "chatgpt_account_is_fedramp": is_fedramp,
    }
    if extra_auth:
        auth_block.update(extra_auth)
    payload_obj: dict[str, Any] = {
        "exp": int(time.time() + 3600) if exp is None else exp,
        "https://api.openai.com/profile": {"email": email},
        "https://api.openai.com/auth": auth_block,
    }
    payload = base64.urlsafe_b64encode(json.dumps(payload_obj).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.sig_test_placeholder"


def write_auth_json(
    codex_home: Path,
    *,
    email: str = "tester@example.com",
    account_id: str = "acct-test-001",
    user_id: str = "user-test-001",
    plan_type: str = "plus",
    is_fedramp: bool = False,
    exp: int | None = None,
    refresh_token: str | None = "rt_test_refresh_placeholder_12345",
    access_token: str | None = None,
) -> Path:
    codex_home.mkdir(parents=True, exist_ok=True)
    token = access_token or make_test_jwt(
        email=email,
        account_id=account_id,
        user_id=user_id,
        plan_type=plan_type,
        is_fedramp=is_fedramp,
        exp=exp,
    )
    data: dict[str, Any] = {
        "tokens": {
            "access_token": token,
            "account_id": account_id,
            "id_token": token,
        }
    }
    if refresh_token is not None:
        data["tokens"]["refresh_token"] = refresh_token
    auth_path = codex_home / "auth.json"
    auth_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return auth_path


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if any test attempts a real DNS lookup, a non-loopback connection or a real lease timer."""
    # A developer's proxy can divert even a synthetic endpoint. Proxy tests set their own routes.
    for name in list(os.environ):
        if name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            monkeypatch.delenv(name)
    for (owner, name), fn in db_offline_guard.replacements().items():
        monkeypatch.setattr(owner, name, fn)


@pytest.fixture(autouse=True)
def no_real_codex_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refresh ladder tries every discovered codex binary; a test must never reach the host's
    real codex (it would refresh against auth.openai.com) nor wait for a Desktop rotation."""
    from dot_bridge import auth, renewal, runtime_env

    # Preserve synthetic explicit commands while blocking all automatic discovery.
    def isolated_candidates(explicit=None):
        return [runtime_env.CodexCandidate(explicit, "explicit")] if explicit else []

    monkeypatch.setattr(auth, "codex_candidates", isolated_candidates)
    # Nor a process of its own for a renewal, which would not see any stand-in of the test.
    monkeypatch.setattr(renewal, "held_by_job", lambda: False)
    monkeypatch.setattr(renewal, "official_program_runs", lambda: False)
    monkeypatch.setattr(renewal, "ends_with_us", lambda: False)  # The tests themselves can run in a container.
    monkeypatch.setattr(renewal, "start", lambda *a, **kw: None)
    monkeypatch.setattr(auth, "DESKTOP_ROTATION_WAIT_SECONDS", 0.0)
    runtime_env.reset_clock_skew()


@pytest.fixture(autouse=True)
def no_real_tunnel(monkeypatch: pytest.MonkeyPatch) -> None:
    """A login whose portal fails goes on to the platform route. A test must never find the host's program for it."""
    from dot_bridge import compute_platform

    monkeypatch.setattr(compute_platform, "codex_candidates", lambda **options: [])


@pytest.fixture(autouse=True)
def no_helper_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """A login over the portal starts a helper that opens the next connection. Its process would ask the service."""
    from dot_bridge import compute_spare

    monkeypatch.setattr(compute_spare, "start", lambda *args: None)


@pytest.fixture(autouse=True)
def no_host_gateways(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never read the start lines of gateways that run on this computer. Their own test starts one and looks."""
    from dot_bridge import gateway_lines, updater

    monkeypatch.setattr(gateway_lines, "processes", lambda: iter(()))
    # The update asks the interpreter of the selected release, which has no stand-in.
    monkeypatch.setattr(updater, "serve_gateways", lambda *_: dict(version="0", gateways=[], notes=[]))


@pytest.fixture(autouse=True)
def no_host_claude_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never find the host's Claude desktop app CLI; a test that needs one passes --claude-cli or a stub."""
    from dot_bridge import hosts

    monkeypatch.setattr(hosts, "claude_desktop_cli", lambda environ=None: None)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Ensure tests never read the host user's real ~/.codex or ~/.cg_profiles.json."""
    # Discovery always adds Path.home()/.codex, even when the fixture omits "default".
    # Redirect both platform home variables before any installer can resolve that implicit target.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    fake_cfg = tmp_path / "cg_profiles.json"
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(fake_cfg))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_BASE_URL", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_ASB_URL", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_HTTP_TOKEN", raising=False)
    # Never the host's Claude Code profile: a test run from a Claude Code session inherits CLAUDE_CONFIG_DIR,
    # and Claude discovery would find and repair that real profile (rev-h10 B1, 2026-12-18).
    for name in [n for n in os.environ if n.upper().startswith("CLAUDE")]:
        monkeypatch.delenv(name, raising=False)
    # Wire overrides: never the host's wire.json, never a home bound by an earlier test's CLI run.
    from dot_bridge import wire

    monkeypatch.delenv(wire.ENV_WIRE_FILE, raising=False)
    monkeypatch.setattr(wire, "_bound_home", None)
    wire.reload()
    return tmp_path


@pytest.fixture(autouse=True)
def swap_gate(request, monkeypatch: pytest.MonkeyPatch) -> None:
    """`compute replace` is not offered yet. Its own tests go on running with the gate open, all others as a user has it."""
    from dot_bridge import compute_replace_gate

    if Path(str(request.node.path)).name.startswith("test_replace_"):
        # These make their lists once, at the import. Made with the gate open they would stay so for every later test.
        from dot_bridge import mcp_compute, recipes, reference  # noqa: F401

        monkeypatch.setattr(compute_replace_gate, "OFFERED", True)


@pytest.fixture
def two_profiles_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Create two isolated cg_profile homes ('alpha' and 'beta') with distinct auth.json files."""
    alpha_home = tmp_path / "profiles" / "alpha" / ".codex"
    beta_home = tmp_path / "profiles" / "beta" / ".codex"
    write_auth_json(alpha_home, email="alpha@example.com", account_id="acct-alpha", user_id="user-alpha")
    write_auth_json(beta_home, email="beta@example.com", account_id="acct-beta", user_id="user-beta")

    cfg_path = tmp_path / "cg_profiles.json"
    cfg_data = {
        "version": 1,
        "root": str(tmp_path / "profiles"),
        "profiles": {
            "alpha": {
                "email": "alpha@example.com",
                "aliases": ["a"],
                "codexHomeDir": str(alpha_home),
            },
            "beta": {
                "email": "beta@example.com",
                "aliases": ["b"],
                "userDataDir": str(tmp_path / "profiles" / "beta"),
            },
        },
    }
    cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(cfg_path))
    return {"config": cfg_path, "alpha": alpha_home, "beta": beta_home}


@pytest.fixture
def journal_fault(request, monkeypatch):
    """Keep the journal unavailable while the actual caller completes."""
    import errno
    import threading
    from contextlib import contextmanager
    from filelock import FileLock
    from dot_bridge import events

    @contextmanager
    def inject(home):
        path = events.journal(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        events._flush(5)
        release = threading.Event()
        lock = FileLock(str(path) + ".lock")
        fault = request.param
        if fault == "locked":
            lock.acquire()
        elif fault == "broken":
            path.write_bytes(b"{}\n")
        elif fault == "slow":
            tail = events._tail

            def stalled(file, **kwargs):
                if file == path:
                    release.wait(2)
                return tail(file, **kwargs)

            monkeypatch.setattr(events, "_tail", stalled)
        else:
            open_fd = events.os.open

            def full(file, flags, *args, **kwargs):
                if file == path and flags & events.os.O_APPEND:
                    raise OSError(errno.ENOSPC, "full")
                return open_fd(file, flags, *args, **kwargs)

            monkeypatch.setattr(events.os, "open", full)
        try:
            yield
        finally:
            release.set()
            lock.release()
            events._flush(5)

    return inject


@pytest.fixture
def windows_installer(tmp_path):
    """Give the real installer a disposable current-user environment key."""
    import uuid
    import winreg

    subkey = rf"Software\DotBridge-Test-{uuid.uuid4().hex}"
    script = tmp_path / "installer.ps1"
    source = (TESTS_DIR.parent / "install.ps1").read_text(encoding="utf-8")
    assert source.count("CreateSubKey('Environment')") == 1
    script.write_text(source.replace("CreateSubKey('Environment')", f"CreateSubKey('{subkey}')"), encoding="utf-8-sig")
    try:
        yield script, subkey
    finally:
        for path in (subkey + r"\DotBridge", subkey):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
            except FileNotFoundError:
                pass
