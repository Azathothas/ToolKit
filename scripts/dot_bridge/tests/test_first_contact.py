# SPDX-License-Identifier: 0BSD
"""What a new person meets first: no sign-in yet, a model that the service refuses, a tool list to read."""

import json
import os
import time
from types import SimpleNamespace

import pytest
from dot_bridge.post_install import sign_in_step
from conftest import write_auth_json

from dot_bridge import agents, cli, doc_spec, dot_limits, fileio, gateway, model_health, rescue
from dot_bridge.agent_spec import DEFAULT_MODEL, worker_tool
from dot_bridge.errors import SignInMissing, ValidationError, require_sign_in
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.model_aliases import choices
from dot_bridge.profiles import resolve_profile

STOP = SignInMissing("no sign-in")


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A real server on an empty home. Without a sign-in nothing is ever sent."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    d = McpDispatcher(resolve_profile(codex_home=tmp_path))
    d.handle_message({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "test", "version": "1"}}})
    yield d
    d.close()


def call(d, tool, **args):
    message = {"id": 3, "method": "tools/call", "params": {"name": worker_tool(tool), "arguments": args}}
    result = d.handle_message(message)["result"]
    return result["structuredContent"], result["isError"]


def failed_worker(d, monkeypatch):
    """The sign-in vanished after the start was accepted, or an earlier release accepted it without one."""
    with monkeypatch.context() as patch:
        patch.setattr(agents, "require_sign_in", lambda *a, **kw: None)
        assert call(d, "spawn", name="one", prompt="hello")[0]["status"] == "running"
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            page, _ = call(d, "wait", names=["one"], timeout=1)
            if page.get("ready"):
                break
    assert page["ready"][0]["error_code"] == "auth_error"


def test_a_spawn_without_a_sign_in_says_so_at_once(server, tmp_path):
    answer, failed = call(server, "spawn", name="one", prompt="hello")
    assert failed and answer["error_code"] == "auth_error" and "Nobody is signed in" in answer["error"]
    assert sign_in_step(tmp_path).command in answer["suggested_action"] and str(tmp_path) in answer["suggested_action"]
    assert call(server, "list")[0]["agents"] == []
    seen, failed = call(server, "capabilities")
    assert not failed and seen["sign_in"] == "missing" and sign_in_step(tmp_path).command in seen["suggested_action"]
    assert call(server, "capabilities", refresh=True)[1]


@pytest.mark.parametrize("found", [True, False])
def test_the_sign_in_command_names_a_program_that_exists(tmp_path, monkeypatch, found):
    """post-install can make a private copy. A shell does not find that one by the name codex."""
    from dot_bridge import model_cli, runtime_env

    own = tmp_path / "private copy" / "codex"
    own.parent.mkdir()
    own.write_text("")
    monkeypatch.setattr(runtime_env, "private_codex", lambda: own)
    monkeypatch.setattr(model_cli.shutil, "which", lambda name: "codex" if found else None)
    said = [model_cli.login_command(tmp_path), *map(str, model_cli.login_hints(tmp_path).values())]
    commands = [text for text in said if "login" in text]
    assert commands and all((f"'{own}'" in text) != found and text.endswith(" login") for text in commands)


def test_another_account_is_not_a_missing_sign_in(tmp_path):
    """A server keeps the account that it started with. A new sign-in would not help, so nobody is sent there."""
    from dot_bridge.auth import AuthManager
    from dot_bridge.errors import AuthError

    client = SimpleNamespace(auth=AuthManager(tmp_path))
    write_auth_json(tmp_path)
    require_sign_in(client, tmp_path)
    client.auth._pin._account = "another"
    with pytest.raises(AuthError, match="selected account") as error:
        require_sign_in(client, tmp_path)
    assert "codex login" not in str(error.value)
    (tmp_path / "auth.json").write_text("{", encoding="utf-8")
    with pytest.raises(SignInMissing, match="Cannot read the sign-in"):
        require_sign_in(client, tmp_path)


@pytest.mark.parametrize("backend", ["dots", "codex"])
def test_only_a_dot_worker_needs_the_sign_in_of_chatgpt(tmp_path, monkeypatch, backend):
    """A Codex worker runs the Codex program, which can use an API key or the key store of the system."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "auth.json").write_text('{"OPENAI_API_KEY": "test"}', encoding="utf-8")
    d = McpDispatcher(resolve_profile(codex_home=tmp_path), allow_codex_credits=True)
    d.handle_message({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "test", "version": "1"}}})
    asked = []
    monkeypatch.setattr(agents, "require_sign_in", lambda *a, **kw: asked.append(a) or (_ for _ in ()).throw(STOP))
    monkeypatch.setattr(d.team, "_workspace", lambda args: (_ for _ in ()).throw(ValidationError("went on")))
    try:
        answer, failed = call(d, "spawn", name="one", prompt="hello", backend=backend)
        assert failed and ("went on" in answer["error"]) == (backend == "codex") and bool(asked) == (backend == "dots")
    finally:
        d.close()


def test_a_remote_client_gets_no_path_of_this_computer(tmp_path):
    from dot_bridge.auth import AuthManager

    client = SimpleNamespace(auth=AuthManager(tmp_path))
    with pytest.raises(SignInMissing) as error:
        require_sign_in(client, tmp_path, local=False)
    assert str(tmp_path) not in str(error.value) and "codex login" not in str(error.value)
    write_auth_json(tmp_path)
    require_sign_in(client, tmp_path)


def test_a_worker_that_never_had_anything_remote_closes_without_the_service(server, monkeypatch):
    failed_worker(server, monkeypatch)
    monkeypatch.setattr(agents, "release_dot_workers", lambda *a, **kw: pytest.fail("the service was asked"))
    answer, failed = call(server, "close", name="one")
    assert not failed and answer["status"] == "closed" and answer["name_free"]
    assert answer["remote_archive"] == "not_needed" and call(server, "list")[0]["agents"] == []
    # A repeated close says the same.
    assert not call(server, "close", name="one")[1]


CLEAN = {"remote_thread_created": False, "remote_archive": "not_needed"}


@pytest.mark.parametrize(
    "row, turn",
    [
        ({}, {"remote_thread_created": None}),
        ({}, {"remote_thread_created": True}),
        ({}, {"remote_archive": "unknown"}),
        ({}, {"uncertain_forks": ["one"]}),
        ({}, {"thread_reused": True}),
        ({}, {"cleanup": {"worker": "env"}}),
        ({"threads": {"one": "thread"}}, {}),
        ({"workers": {"one": "key"}}, {}),
        ({"inflight": {"1": ["one"]}}, {}),
        ({"pending_turns": {"2": ["one"]}}, {}),
        ({}, {"container_lease": {"id": "env"}}),
        ({"turns": [{"turn": 1, "helpers": ["two"], "diagnostics": CLEAN}]}, {}),
        ({"slot_owner": "me"}, {}),
        ({"backend": "codex"}, {}),
        ({"turns": []}, {}),
    ],
)
def test_the_service_is_asked_whenever_something_can_be_left(row, turn):
    base = {"backend": "dots", "name": "one", "helpers": ["one"], "turns": [{"turn": 1, "diagnostics": CLEAN | turn}]}
    assert not rescue.never_remote(base | row, ["one"])
    assert rescue.never_remote(base | {"turns": [{"turn": 1, "diagnostics": CLEAN}]}, ["one"])


def test_quota_without_a_sign_in_fails_with_the_command(tmp_path, capsys):
    assert cli.main(["--codex-home", str(tmp_path), "quota"]) != 0
    said = capsys.readouterr()
    assert sign_in_step(tmp_path).command in said.err + said.out and "null" not in said.out


def test_usage_without_a_sign_in_says_so_on_one_line(tmp_path, capsys):
    assert cli.main(["--codex-home", str(tmp_path), "usage", "--no-color"]) == 0
    assert "Nobody is signed in to this profile. dot_bridge models prints the command." in capsys.readouterr().out


def test_the_doctor_invents_no_cleanup(tmp_path, monkeypatch, capsys):
    """The check of leases needs a sign-in. That it could not run is no lease that is left."""
    monkeypatch.setattr(
        "dot_bridge.env_access.doctor_cleanup", lambda *a: {"pending": True, "error_code": "auth_error"}
    )
    cli.main(["--codex-home", str(tmp_path), "doctor", "--json"])
    text = capsys.readouterr().out
    issues = json.loads(text[text.index("{") :])["issues"]
    assert not any("cleanup" in issue or "env gc" in issue for issue in issues) and any("login" in i for i in issues)


def test_a_probe_without_an_entry_names_the_missing_step(tmp_path, capsys):
    cli.main(["--codex-home", str(tmp_path), "doctor", "--probe-mcp", "--json"])
    assert "no MCP entry to probe. Run dot_bridge install-mcp" in capsys.readouterr().out


def test_a_refused_model_comes_last_and_is_never_suggested(tmp_path):
    write_auth_json(tmp_path)
    other = "gpt-6.9-astra"
    model_health.observe(tmp_path, dot_limits.scope(tmp_path), other, accepted=False)
    rows = [{"slug": name, "visibility": "list", "supported_in_api": True} for name in (other, DEFAULT_MODEL)]
    assert model_health.refused_last(tmp_path, [other, DEFAULT_MODEL]) == [DEFAULT_MODEL, other]
    assert [row["model"] for row in model_health.worker_catalog(tmp_path, rows)[0]][-1] == other
    assert other not in choices([other, DEFAULT_MODEL], (), tmp_path)
    # If nothing else is left, an honest list is better than none.
    assert other in choices([other], (), tmp_path)
    from dot_bridge.dots_workers import _one_setting

    with pytest.raises(ValidationError) as error:
        _one_setting("gpt-9-nothing", None, None, tmp_path, lambda: rows)
    assert DEFAULT_MODEL in str(error.value) and other not in str(error.value)


@pytest.mark.skipif(os.name != "nt", reason="Only Windows refuses a read during a replacement")
def test_a_record_that_another_program_holds_is_read_again(tmp_path):
    """With a real hold, because open() does not report the Windows code that a made-up error would have."""
    import ctypes
    import threading
    from ctypes import wintypes

    path = tmp_path / "one.json"
    path.write_text("{}", encoding="utf-8")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    held = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
    with pytest.raises(PermissionError):
        path.read_text(encoding="utf-8")
    threading.Timer(0.1, kernel.CloseHandle, (wintypes.HANDLE(held),)).start()
    assert fileio.read_shared(path) == "{}"


def test_a_worker_record_uses_the_patient_read(server, monkeypatch):
    failed_worker(server, monkeypatch)
    seen = []
    real = agents.read_shared
    monkeypatch.setattr(agents, "read_shared", lambda path: seen.append(path) or real(path))
    call(server, "list")
    assert seen


def test_a_taken_name_says_what_to_do(server, monkeypatch):
    failed_worker(server, monkeypatch)
    monkeypatch.setattr(agents, "require_sign_in", lambda *a, **kw: None)
    answer, failed = call(server, "spawn", name="one", prompt="another")
    assert failed and all(word in answer["error"] for word in ("worker_send", "worker_close", "another name"))


def test_the_status_says_who_answers_on_the_port(tmp_path, monkeypatch):
    out = {"advisories": []}
    monkeypatch.setattr(gateway, "_port_free", lambda port: False)
    monkeypatch.setattr(gateway, "_occupied", lambda port, home: {"pid": 1, "message": "serve", "own_serve": True})
    gateway._warn_occupied(out, 1, tmp_path)
    assert out["serving"] == "serve" and out["own_serve"]["pid"] == 1


NEEDED = {
    "worker_spawn": ("force", "request_key", "outputs", "require_fresh", "ephemeral"),
    "worker_send": ("interrupt", "steer"),
    "worker_wait": ("include_text",),
    "worker_result": (
        "expected_generation_id",
        "last_completed",
        "ack",
        "turn",
        "offset",
        "save_to",
        "extract_files",
        "dest",
    ),
    "worker_close": ("discard_unread",),
}


def test_the_parameters_that_go_wrong_are_described():
    for mode, tools in doc_spec.listings():
        if mode != "stdio/workers":
            continue
        for tool in tools:
            fields = tool["inputSchema"]["properties"]
            assert all(fields[name].get("description") for name in NEEDED.get(tool["name"], ()))
            # A sentence for a reader, not a row of key words.
            assert tool["description"][0].isupper() and "=" not in tool["description"].split(".")[0]


def test_dispatch_still_checks_what_the_list_leaves_out(server):
    for args in ({"name": "not a name"}, {"name": "one", "turn": 0}, {"name": "one", "expected_files": []}):
        assert call(server, "result", **args)[1]


def test_doctor_checks_absolute_launcher_without_a_path_search(tmp_path, monkeypatch, capsys):
    from dot_bridge import install_mcp

    other = tmp_path / "second installation" / "dot_bridge.exe"
    other.parent.mkdir()
    other.touch(mode=0o755)
    entry = install_mcp.build_mcp_server_entry(tmp_path, command=str(other))
    monkeypatch.setattr(install_mcp.shutil, "which", lambda *a, **k: None)
    report = install_mcp.inspect_server(entry, tmp_path, probe=True)
    assert report["command_resolves"] and report["different_install"] and report["reachable"] is None
    assert report["probe_skipped"]
    missing = r"C:\missing folder\dot_bridge.exe"
    (tmp_path / "config.toml").write_text("[mcp_servers.dot_bridge]\ncommand = " + json.dumps(missing))
    cli.main(["--codex-home", str(tmp_path), "doctor", "--local-only", "--json"])
    assert any(missing in issue for issue in json.loads(capsys.readouterr().out)["issues"])
