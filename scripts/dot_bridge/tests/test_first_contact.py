# SPDX-License-Identifier: 0BSD
"""What a new person meets first: no sign-in yet, a model that the service refuses, a tool list to read."""

import json
import os
import time
from types import SimpleNamespace

import pytest
from conftest import write_auth_json

from dot_bridge import agents, cli, doc_spec, dot_limits, fileio, gateway, model_health, rescue
from dot_bridge.agent_spec import DEFAULT_MODEL
from dot_bridge.errors import SignInMissing, ValidationError, require_sign_in
from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.model_aliases import choices
from dot_bridge.profiles import resolve_profile


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A real server on an empty home. Without a sign-in nothing is ever sent."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    d = McpDispatcher(resolve_profile(codex_home=tmp_path))
    d.handle_message({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "test", "version": "1"}}})
    yield d
    d.close()


def call(d, tool, **args):
    message = {"id": 3, "method": "tools/call", "params": {"name": "agent_" + tool, "arguments": args}}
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
    assert "codex login" in answer["suggested_action"] and str(tmp_path) in answer["suggested_action"]
    assert call(server, "list")[0]["agents"] == []
    seen, failed = call(server, "capabilities")
    assert not failed and seen["sign_in"] == "missing" and "codex login" in seen["suggested_action"]
    assert call(server, "capabilities", refresh=True)[1]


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
    assert "codex login" in said.err + said.out and "null" not in said.out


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
def test_a_record_that_is_replaced_at_this_moment_is_read_again(tmp_path, monkeypatch):
    path = tmp_path / "one.json"
    path.write_text("{}", encoding="utf-8")
    reads = []
    real = type(path).read_text

    def busy(self, *a, **kw):
        reads.append(self)
        if len(reads) < 3:
            raise PermissionError(13, "denied", str(self), 5)
        return real(self, *a, **kw)

    monkeypatch.setattr(type(path), "read_text", busy)
    monkeypatch.setattr(fileio, "REPLACE_BACKOFF_SECONDS", 0.001)
    assert fileio.read_shared(path) == "{}" and len(reads) == 3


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
    assert failed and all(word in answer["error"] for word in ("agent_send", "agent_close", "another name"))


def test_the_status_says_who_answers_on_the_port(tmp_path, monkeypatch):
    out = {"advisories": []}
    monkeypatch.setattr(gateway, "_port_free", lambda port: False)
    monkeypatch.setattr(gateway, "_occupied", lambda port, home: {"pid": 1, "message": "serve", "own_serve": True})
    gateway._warn_occupied(out, 1, tmp_path)
    assert out["serving"] == "serve" and out["own_serve"]["pid"] == 1


NEEDED = {
    "agent_spawn": ("force", "request_key", "outputs", "require_fresh", "ephemeral"),
    "agent_send": ("interrupt", "steer"),
    "agent_wait": ("include_text",),
    "agent_result": (
        "expected_generation_id",
        "last_completed",
        "ack",
        "turn",
        "offset",
        "save_to",
        "extract_files",
        "dest",
    ),
    "agent_close": ("discard_unread",),
}


def test_the_parameters_that_go_wrong_are_described():
    for mode, tools in doc_spec.listings():
        if mode != "stdio/agents":
            continue
        for tool in tools:
            fields = tool["inputSchema"]["properties"]
            assert all(fields[name].get("description") for name in NEEDED.get(tool["name"], ()))
            # A sentence for a reader, not a row of key words.
            assert tool["description"][0].isupper() and "=" not in tool["description"].split(".")[0]


def test_dispatch_still_checks_what_the_list_leaves_out(server):
    for args in ({"name": "not a name"}, {"name": "one", "turn": 0}, {"name": "one", "expected_files": []}):
        assert call(server, "result", **args)[1]
