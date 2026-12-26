# SPDX-License-Identifier: 0BSD
"""Offline H2 checks. Exercise the public commands against a fake registry and executor."""

import io
import json
import signal
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest

from dot_bridge import cli, headless
from dot_bridge.auth import AuthManager
from dot_bridge.backend import DotsBackendClient


@pytest.fixture
def host(tmp_path, monkeypatch, capsys):
    home = tmp_path / "profile"
    home.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    claims = SimpleNamespace(chatgpt_user_id="private-user", chatgpt_account_id="private-account")
    login = SimpleNamespace(account_id=claims.chatgpt_account_id, claims=claims, access_token="fake")
    monkeypatch.setattr(AuthManager, "read", lambda *a, **kw: login)
    probe = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(headless, "platform", "linux")
    monkeypatch.setattr(headless, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(headless, "run", probe)
    monkeypatch.setattr(headless, "find_codex_binary", lambda **kw: "/bin/codex")
    monkeypatch.setattr(headless, "terminate_process_tree", Mock())
    monkeypatch.setattr(headless, "Popen", Mock(side_effect=AssertionError("unexpected launch")))
    row = dict(
        environment_id="private-env",
        kind="user",
        status="connected",
        is_attached=False,
        can_connect=True,
        can_use_for_tasks=False,
    )
    desktop = dict(environment_id="private-desktop", kind="user", is_attached=True)
    inventory = dict(thread_id="private-thread", computers=[desktop, row])
    calls = []
    registrations = []
    registry = SimpleNamespace(reply={"executor_id": "private-env"}, status=200)

    def respond(request):
        path = request.url.path.removeprefix("/backend-api")
        calls.append((request.method, path, dict(request.url.params), json.loads(request.content or b"{}")))
        if path == "/flora/cca/executor":
            registrations.append(calls[-1][-1])
            row["installation_id"] = registrations[-1]["installation_id"]
            return httpx.Response(registry.status, json=registry.reply)
        if path == "/tbo":
            return httpx.Response(
                200,
                json={
                    "items": [
                        dict(id="private-dot", is_primary=True, messaging_room_id="private-room", display_name="Main")
                    ]
                },
            )
        base = "/tbo/private-dot/computers"
        if path == base:
            return httpx.Response(200, json=inventory)
        assert path.startswith(base + "/private-env/")
        if path.endswith("/disconnect") and getattr(registry, "detach_once", False):
            registry.detach_once = False
            return httpx.Response(503, json={"error": "private-env"})
        if path.endswith("/disconnect") and getattr(registry, "detach_error", False):
            return httpx.Response(503, json={"error": "private-env"})
        row["is_attached"] = row["can_use_for_tasks"] = not path.endswith("/disconnect")
        return httpx.Response(204)

    def invoke(*args, ok=True):
        rc = cli.main(["--codex-home", str(home), "local-work", *args, "--json"])
        out, err = capsys.readouterr()
        assert "private-" not in out + err
        assert all(reg["installation_id"] not in out + err for reg in registrations)
        assert rc == (0 if ok else 1), out
        return json.loads(out)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:

        def backend(auth, **kwargs):
            return DotsBackendClient(auth, http_client=client, user_agent="fake", sleep_fn=lambda _: None, **kwargs)

        monkeypatch.setattr(headless, "DotsBackendClient", backend)
        yield SimpleNamespace(
            home=home,
            claims=claims,
            login=login,
            probe=probe,
            row=row,
            desktop=desktop,
            inventory=inventory,
            calls=calls,
            registrations=registrations,
            registry=registry,
            invoke=invoke,
            backend=backend,
        )


def test_register_reuses_installation_across_uncertain_result(host):
    assert not host.invoke("status")["registered"]
    assert not host.calls
    host.registry.status = 503
    host.invoke("register", "--display-name", "lab", ok=False)
    host.registry.status = 200
    host.registry.reply = {"executor_id": " "}
    host.invoke("register", ok=False)
    assert not host.invoke("status")["registered"]
    host.registry.reply = {"executor_id": "private-env"}
    assert host.invoke("register", "--display-name", "lab")["registered"]
    host.invoke("register", "--display-name", "lab")
    first, *rest = host.registrations
    assert first == {
        "installation_id": str(UUID(first["installation_id"])),
        "displayName": "lab",
        "selected_capability_roots": [],
    }
    assert len(rest) == 3
    assert all(item["installation_id"] == first["installation_id"] for item in rest)
    assert all(call[0] == "POST" for call in host.calls)


@pytest.mark.parametrize("failure", ["missing", "denied", "timeout", "windows"])
def test_no_registration_serve_or_attach_without_sandbox(host, monkeypatch, failure):
    host.invoke("register")
    host.calls.clear()
    if failure == "missing":
        monkeypatch.setattr(headless, "which", lambda _: None)
    elif failure == "denied":
        host.probe.return_value.returncode = 1
    elif failure == "timeout":
        host.probe.side_effect = subprocess.TimeoutExpired("fake", 1)
    else:
        monkeypatch.setattr(headless, "platform", "win32")
    for args in [("register",), ("attach",), ("serve",), ("serve", "--allow-unsandboxed")]:
        assert "sandbox" in host.invoke(*args, ok=False)["error"].lower()
    assert not host.calls
    assert host.invoke("status")["sandbox"] == "unavailable"
    host.invoke("detach")
    assert host.calls[-1][1].endswith("/disconnect")


@pytest.mark.parametrize("field", ["user", "account", "absent"])
def test_wrong_login_never_posts(host, field):
    host.invoke("register")
    host.calls.clear()
    if field == "account":
        host.claims.chatgpt_account_id = host.login.account_id = "another"
    else:
        host.claims.chatgpt_user_id = None if field == "absent" else "another"
    for cmd in ("serve", "attach", "detach", "register", "status"):
        assert "sign" in host.invoke(cmd, ok=False)["error"].lower()
    assert not host.calls


def test_status_checks_live_installation_and_usable(host):
    host.invoke("register")
    info = host.invoke("status")
    assert info["connected"] and not info["attached"] and not info["usable"]
    host.row.update(is_attached=True, can_use_for_tasks=True, status="offline")
    info = host.invoke("status")
    assert info["attached"] and not info["connected"] and not info["usable"]
    host.row["installation_id"] = "other"
    host.invoke("attach", ok=False)
    assert not any(path.endswith("/connect") for _, path, *_ in host.calls)
    host.inventory["computers"].remove(host.row)
    assert not host.invoke("status")["registered"]


class Child:
    pid = 123

    def __init__(self, url=b"ws://127.0.0.1:4567\n"):
        self.stdout = io.BytesIO(url)
        self.stopped = False

    def wait(self, timeout):
        self.stopped = True
        return 0

    def poll(self):
        return 0 if self.stopped else None


@pytest.mark.parametrize("replace", [False, True])
def test_serve_attach_status_and_detach(host, monkeypatch, replace):
    host.invoke("register")
    listen, forward = Child(), Child()
    launch = Mock(side_effect=[listen, forward])
    monkeypatch.setattr(headless, "Popen", launch)

    def active(seconds):
        assert seconds < 1
        host.inventory["thread_id"] = None
        host.invoke("attach", ok=False)
        assert not host.row["is_attached"]
        host.inventory["thread_id"] = "private-thread"
        host.invoke("attach", *(["--replace"] if replace else []))
        action = "connect-and-replace" if replace else "connect"
        assert host.calls[-1] == (
            "POST",
            "/tbo/private-dot/computers/private-env/" + action,
            {"expected_thread_id": "private-thread"},
            {},
        )
        assert host.invoke("status")["usable"]
        assert host.desktop["is_attached"]
        raise KeyboardInterrupt

    monkeypatch.setattr(headless, "sleep", active)
    host.invoke("serve")
    assert host.calls[-1][1].endswith("/private-env/disconnect")
    assert not host.row["is_attached"] and listen.stopped and forward.stopped
    first, second = launch.call_args_list
    listener, forwarder = first.args[0], second.args[0]
    for cmd in (listener, forwarder):
        assert 'approval_policy="never"' in cmd and 'sandbox_mode="read-only"' in cmd
        assert 'forced_login_method="chatgpt"' in cmd
    assert listener[0] == "/bin/bwrap" and "--unshare-all" in listener
    assert "ws://127.0.0.1:0" in listener
    assert any(call.args[0][-1] == "/bin/true" for call in host.probe.call_args_list)
    assert any(
        call.args[0] == listener[: listener.index("exec-server")] + ["exec-server", "--help"]
        and call.kwargs["env"] == first.kwargs["env"]
        for call in host.probe.call_args_list
    )
    assert str(host.home) not in listener
    assert second.kwargs["env"]["CODEX_HOME"] == str(host.home)
    assert forwarder[forwarder.index("forward") :] == [
        "forward",
        "--remote",
        "https://codex-cloud-environments.chatgpt.com/api",
        "--environment-id",
        "private-env",
        "--connect",
        "ws://127.0.0.1:4567",
    ]


def test_backoff_reaps_partial_pair_and_detaches(host, monkeypatch):
    host.invoke("register")
    bad = Child(b"ws://foreign:1234\n")
    listener, other, dead = Child(), Child(), Child()
    dead.stopped = True
    launch = Mock(side_effect=[bad, listener, OSError("private-failure"), other, dead])
    monkeypatch.setattr(headless, "Popen", launch)
    pauses = []

    def backoff(stop, delay):
        pauses.append(delay)
        if len(pauses) == 3:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            assert stop.is_set()

    monkeypatch.setattr(headless, "_backoff", backoff)
    host.invoke("serve")
    assert pauses == [1, 2, 4]
    assert bad.stopped and listener.stopped and other.stopped
    assert host.calls[-1][1].endswith("/disconnect")


def test_explicit_unsandboxed_and_signal_cleanup(host, monkeypatch):
    host.invoke("register")
    launch = Mock(side_effect=[Child(), Child()])
    monkeypatch.setattr(headless, "Popen", launch)
    previous = signal.getsignal(signal.SIGTERM)

    def stop(_):
        assert host.invoke("status")["sandbox"] == "unsandboxed"
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    monkeypatch.setattr(headless, "sleep", stop)
    host.invoke("serve", "--allow-unsandboxed")
    assert signal.getsignal(signal.SIGTERM) == previous
    assert host.calls[-1][1].endswith("/disconnect")
    assert 'sandbox_mode="danger-full-access"' in launch.call_args_list[0].args[0]


def test_flags_require_explicit_spelling():
    parser = cli._build_parser()
    for args in (["serve", "--allow-unsand"], ["attach", "--rep"], ["register", "--replace"]):
        with pytest.raises(SystemExit):
            parser.parse_args(["local-work", *args])


def test_service_lock_and_failed_exit_detach(host, monkeypatch):
    host.invoke("register")
    children = [Child(), Child()]
    monkeypatch.setattr(headless, "Popen", Mock(side_effect=children))

    def active(_):
        for command in ("register", "serve"):
            assert "already" in host.invoke(command, ok=False)["error"]
        host.invoke("attach")
        host.registry.detach_error = True
        raise KeyboardInterrupt

    monkeypatch.setattr(headless, "sleep", active)
    assert "dot_bridge local-work detach" in host.invoke("serve", ok=False)["error"]
    assert all(child.stopped for child in children)
    assert host.invoke("status")["sandbox"] == "ready"
    host.registry.detach_error = False
    host.invoke("detach")


def test_login_change_during_service_stops_without_wrong_user_post(host, monkeypatch):
    host.invoke("register")
    children = [Child(), Child()]
    monkeypatch.setattr(headless, "Popen", Mock(side_effect=children))
    clock = iter([0, 0, 6])
    monkeypatch.setattr(headless, "monotonic", lambda: next(clock))

    def change(_):
        host.claims.chatgpt_user_id = "another"

    monkeypatch.setattr(headless, "sleep", change)
    error = host.invoke("serve", ok=False)["error"]
    assert "sign" in error and "dot_bridge local-work detach" in error
    assert all(child.stopped for child in children)
    assert not any(path.endswith("/disconnect") for _, path, *_ in host.calls)


def test_damaged_local_record_never_targets_desktop(host):
    host.invoke("register")
    record = host.home / ".dot_bridge" / "computer.json"
    record.write_text("{", encoding="utf-8")
    host.calls.clear()
    for command in ("register", "serve", "attach", "detach", "status"):
        assert "invalid" in host.invoke(command, ok=False)["error"]
    assert not host.calls


def test_no_profile_exposure_or_implicit_attachment(host, monkeypatch):
    host.invoke("register")
    assert "serve" in host.invoke("attach", ok=False)["error"]
    monkeypatch.chdir(host.home.parent)
    assert "directory" in host.invoke("serve", ok=False)["error"]
    assert not any(path.endswith("/connect") for _, path, *_ in host.calls)


def test_legacy_replace_uses_inventory_thread(host):
    backend = host.backend(AuthManager(host.home))
    backend.computer_action("private-env", "connect-and-replace")
    assert host.calls[-1][2:] == ({"expected_thread_id": "private-thread"}, {})
    host.inventory["thread_id"] = None
    with pytest.raises(headless.BridgeError):
        backend.computer_action("private-env", "connect-and-replace")
    assert host.calls[-1][0] == "GET"


def test_action_errors_give_next_call(host):
    host.registry.reply = {}
    assert "local-work register" in host.invoke("register", ok=False)["error"]


def test_opt_in_help_and_no_default_execution(capsys):
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["local-work", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    for fact in ("opt-in", "codex login", "Bubblewrap", "ChatGPT UI", "computer.json", "network"):
        assert fact in help_text


def test_listener_must_work_inside_sandbox(host):
    host.invoke("register")
    host.probe.side_effect = lambda cmd, **kwargs: SimpleNamespace(returncode=int("--help" in cmd))
    assert "DOT_BRIDGE_CODEX_BIN" in host.invoke("serve", ok=False)["error"]
    assert not headless.Popen.called


def test_transient_detach_and_sandbox_loss_before_retry(host, monkeypatch):
    host.invoke("register")
    host.registry.detach_once = True
    listener = Child(b"ws://127.0.0.1:3456/\n")
    forward = Child()
    forward.stopped = True
    launch = Mock(side_effect=[listener, forward])
    monkeypatch.setattr(headless, "Popen", launch)
    monkeypatch.setattr(headless, "sleep", lambda _: None)

    def lose_sandbox(*_):
        host.probe.return_value.returncode = 1

    monkeypatch.setattr(headless, "_backoff", lose_sandbox)
    assert "sandbox" in host.invoke("serve", ok=False)["error"]
    assert launch.call_count == 2
    assert sum(path.endswith("/disconnect") for _, path, *_ in host.calls) == 2
