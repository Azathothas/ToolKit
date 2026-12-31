# SPDX-License-Identifier: 0BSD
"""A cached session that calls nothing does not load the program, and one that calls something notices no difference."""

import json
import os
import subprocess
import sys

import pytest

HELLO = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "codex", "version": "1"}},
}
READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}
LIST = {"jsonrpc": "2.0", "id": "one", "method": "tools/list"}
CALL = {
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {"name": "worker_list", "arguments": {}},
}


def plain_environment(tmp_path):
    # An inherited MSYSTEM routes even native arguments through the full parser.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DOT_BRIDGE_", "CG_PROFILE", "CODEX_", "MSYSTEM"))}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    return env


@pytest.fixture
def session(tmp_path):
    (tmp_path / "codex" / ".dot_bridge").mkdir(parents=True)
    env = plain_environment(tmp_path)

    def run(*messages, options=(), prefix=(), wire=False, imports=False, code=0, **more):
        """The answers, and whether the program was loaded."""
        payload = "".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in messages).encode()
        done = subprocess.run(
            [sys.executable, "-X", "importtime", "-P", "-m", "dot_bridge", "--codex-home", str(tmp_path / "codex")]
            + [*prefix, "mcp", *options],
            input=payload,
            env=env | more,
            cwd=tmp_path,
            capture_output=True,
            timeout=60,
        )
        assert done.returncode == code, done.stderr[-2000:]
        if imports:
            modules = [line.split(b"|")[-1].strip() for line in done.stderr.splitlines()]
            if imports == "modules":
                return modules
            return modules.count(b"dot_bridge.agents"), modules.count(b"dot_bridge.cli")
        if wire:
            return done.stdout
        return [json.loads(line) for line in done.stdout.splitlines()], b"dot_bridge.agents" in done.stderr

    return run


def test_the_second_session_answers_without_the_program(session):
    first, loaded = session(HELLO, READY, LIST)
    assert loaded and [m["id"] for m in first] == [0, "one"]
    again, loaded = session(HELLO, READY, LIST)
    assert again == first and not loaded
    # Another number for the same question, and a session that ends at once.
    assert session(dict(HELLO, id="x"))[0][0] == dict(first[0], id="x")
    assert session() == ([], False)


def test_a_call_gets_the_whole_handshake_and_one_answer_for_each_message(session):
    whole, _ = session(HELLO, READY, LIST, CALL)
    late, loaded = session(HELLO, READY, LIST, CALL, dict(LIST, id=3))
    assert loaded
    assert [m["id"] for m in late if m["id"] != 2] == [0, "one", 3]
    assert next(m for m in late if m["id"] == 2)["result"] == next(m for m in whole if m["id"] == 2)["result"]
    assert next(m for m in late if m["id"] == 3)["result"] == whole[1]["result"]


def test_the_client_is_asked_for_its_folders_before_any_call(session):
    hello = json.loads(json.dumps(HELLO))
    hello["params"]["capabilities"] = {"roots": {}}
    session(hello, READY, LIST)
    messages, loaded = session(hello, READY, LIST)
    assert loaded and [m["method"] for m in messages if "method" in m] == ["roots/list"]


@pytest.mark.parametrize("message", ["{broken", {"jsonrpc": "2.0", "id": 5, "method": "no/such"}, [1], {"id": 6}])
def test_what_it_does_not_know_goes_to_the_server(session, message):
    session(HELLO, LIST)
    answers, loaded = session(HELLO, message)
    assert loaded and len(answers) == 2 and answers[1]["error"]


def test_other_options_and_settings_have_their_own_listing(session):
    session(HELLO, LIST)
    full, loaded = session(HELLO, LIST, options=("--tool-set", "full"))
    assert loaded and len(full[1]["result"]["tools"]) > 20
    assert session(HELLO, LIST, options=("--tool-set", "full")) == (full, False)
    assert session(HELLO, LIST, DOT_BRIDGE_DEFAULT_EFFORT="high")[1]


def test_a_damaged_listing_is_made_again(session, tmp_path):
    first, _ = session(HELLO, LIST)
    (listing,) = (tmp_path / "codex" / ".dot_bridge" / "mcp-front").iterdir()
    listing.write_text("{", encoding="utf-8")
    assert session(HELLO, LIST) == (first, True)
    assert session(HELLO, LIST) == (first, False)


def test_cached_listing_is_byte_exact_and_two_calls_are_answered(session):
    first = session(HELLO, READY, LIST, wire=True)
    assert first == session(HELLO, READY, LIST, prefix=("--address-family", "auto"), wire=True)
    assert session(HELLO, READY, LIST, wire=True) == first
    replies, loaded = session(HELLO, LIST, CALL, dict(CALL, id=3))
    assert loaded and sorted(r["id"] for r in replies if isinstance(r["id"], int)) == [0, 2, 3]


def test_invalid_profile_configuration_is_reported_before_any_call(session, tmp_path):
    session(HELLO, LIST)
    (tmp_path / ".cg_profiles.json").write_text("{", encoding="utf-8")
    # A broken profile file follows the real server's discovery and warning path.
    answers, loaded = session(HELLO, LIST, code=1)
    assert loaded and answers == []


def test_listing_cleans_abandoned_agent_lease(session, tmp_path):
    session(HELLO, LIST)
    agents = tmp_path / "codex" / ".dot_bridge" / "agents"
    agents.mkdir(exist_ok=True)
    lease = agents / ("a" * 32 + ".owner")
    lease.touch()
    session(HELLO, LIST)
    assert not lease.exists()


def test_a_damaged_tool_description_is_never_advertised(session, tmp_path):
    first = session(HELLO, LIST, wire=True)
    (listing,) = (tmp_path / "codex" / ".dot_bridge" / "mcp-front").iterdir()
    raw = listing.read_bytes()
    assert b"worker_list" in raw
    listing.write_bytes(raw.replace(b"worker_list", b"worker_lost"))
    assert session(HELLO, LIST, wire=True) == first


def test_unknown_protocol_version_is_negotiated_without_recording_client_input(session, tmp_path):
    original, _ = session(HELLO, LIST)
    (listing,) = (tmp_path / "codex" / ".dot_bridge" / "mcp-front").iterdir()
    saved = listing.read_bytes()
    hello = dict(HELLO, params={**HELLO["params"], "protocolVersion": "unrecognized-client-value"})
    assert session(hello, LIST)[0] == original
    assert listing.read_bytes() == saved


def test_cleaning_old_listings_preserves_unrelated_files(tmp_path, monkeypatch):
    from dot_bridge import mcp_front

    folder = tmp_path / "mcp-front"
    folder.mkdir()
    settings = folder / "settings.json"
    settings.write_text("{}", encoding="utf-8")
    os.utime(settings, (1, 1))
    monkeypatch.setattr(mcp_front, "KEPT", 1)
    old = folder / ("0" * 64 + ".json")
    new = folder / ("1" * 64 + ".json")
    mcp_front._save(old, {"first": {}})
    os.utime(old, (2, 2))
    mcp_front._save(new, {"second": {}})
    assert settings.exists() and settings.read_text(encoding="utf-8") == "{}"
    assert new.exists() and not old.exists()


def test_blank_home_option_checks_agent_state_in_the_environment_profile(tmp_path, monkeypatch):
    from dot_bridge import mcp_front

    default = tmp_path / ".codex"
    default.mkdir()
    chosen = tmp_path / "chosen"
    agents = chosen / ".dot_bridge" / "agents"
    agents.mkdir(parents=True)
    (agents / ("a" * 32 + ".owner")).touch()
    monkeypatch.setenv("CODEX_HOME", str(chosen))
    monkeypatch.delenv("DOT_BRIDGE_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("MSYSTEM", raising=False)
    monkeypatch.delenv("DOT_BRIDGE_MSYS_ARGS", raising=False)
    assert mcp_front._place(["--codex-home", "", "mcp"]) is None


@pytest.mark.parametrize("roots", [False, True])
@pytest.mark.parametrize("call", [False, True])
def test_cold_session_loads_the_runtime_once(session, roots, call):
    hello = dict(HELLO, params={**HELLO["params"], "capabilities": {"roots": {}}})
    messages = [hello if roots else HELLO, READY, LIST]
    if call:
        messages.append(CALL)
    assert session(*messages, imports=True) == (1, 0)
    assert session(HELLO, READY, LIST, imports=True) == (0, 0)


def test_cold_roots_keeps_buffered_input_and_standard_replies(session):
    hello = dict(HELLO, params={**HELLO["params"], "capabilities": {"roots": {}}})
    messages, loaded = session(hello, READY, LIST, CALL)
    assert loaded and [m["method"] for m in messages if "method" in m] == ["roots/list"]
    replies = [m for m in messages if "result" in m]
    assert [m["id"] for m in replies] == [0, "one", 2]
    assert (
        replies[-1]["result"] == session(hello, READY, LIST, CALL, prefix=("--address-family", "auto"))[0][-1]["result"]
    )


def test_cold_front_negotiates_uncached_version_once(session):
    hello = dict(HELLO, params={**HELLO["params"], "protocolVersion": "unknown"})
    messages, _ = session(hello, READY, LIST)
    assert [m["id"] for m in messages] == [0, "one"]


def test_invalid_cold_profile_exits_while_input_is_still_open(tmp_path):
    home = tmp_path / "codex"
    (home / ".dot_bridge").mkdir(parents=True)
    (tmp_path / ".cg_profiles.json").write_text("{", encoding="utf8")
    with subprocess.Popen(
        [sys.executable, "-P", "-m", "dot_bridge", "--codex-home", str(home), "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=plain_environment(tmp_path),
    ) as child:
        try:
            assert child.wait(timeout=15) == 1
            assert not child.stdout.read()
            assert b".cg_profiles.json" in child.stderr.read()
        finally:
            child.kill()


@pytest.mark.parametrize("tool_set", ["workers", "compute", "full"])
def test_every_quick_listing_matches_the_general_parser(session, tool_set):
    options = ("--tool-set", tool_set)
    expected = session(HELLO, READY, LIST, options=options, prefix=("--address-family", "auto"), wire=True)
    for _ in range(2):
        assert session(HELLO, READY, LIST, options=options, wire=True) == expected


def test_invalid_tool_set_still_goes_to_the_parser(session):
    assert session(HELLO, LIST, options=("--tool-set", "invalid"), code=2, wire=True) == b""


@pytest.mark.parametrize(
    ("failure", "code", "reason"),
    [
        (None, 0, "standard input reached EOF"),
        (ConnectionResetError(), 1, "ConnectionResetError"),
        (KeyboardInterrupt(), 130, "interrupted"),
    ],
)
def test_cached_handshake_reports_why_it_ended(tmp_path, monkeypatch, capsys, failure, code, reason):
    from dot_bridge import mcp_front
    from io import BytesIO, TextIOWrapper

    def messages():
        yield json.dumps(LIST)
        if failure is not None:
            raise failure

    listing = tmp_path / "listing"
    monkeypatch.setattr(mcp_front, "_place", lambda args: listing)
    monkeypatch.setattr(mcp_front, "_read_listing", lambda _: {mcp_front._question(LIST): {"tools": []}})
    monkeypatch.setattr(sys, "stdin", messages())

    class Output(TextIOWrapper):
        def write(self, line):
            # Some file-like outputs accept the whole line without returning a count.
            super().write(line)

    wire = Output(BytesIO(), encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", wire)
    assert mcp_front.quick(["mcp"]) == code
    assert json.loads(wire.buffer.getvalue())["id"] == LIST["id"]
    assert capsys.readouterr().err.splitlines() == [f"MCP server closed: {reason}."]


def test_first_session_caches_before_any_call_in_a_new_profile(session, tmp_path):
    (tmp_path / "codex" / ".dot_bridge").rmdir()
    first, loaded = session(HELLO, READY, LIST, CALL)
    assert loaded
    again, loaded = session(HELLO, READY, LIST)
    assert again == first[:2]
    assert not loaded


def test_listing_defers_unrelated_imports(session):
    cold = session(HELLO, READY, LIST, imports="modules")
    warm = session(HELLO, READY, LIST, imports="modules")
    assert b"dot_bridge.machine_workers" not in cold
    assert b"dot_bridge.distribution" not in cold
    assert b"dot_bridge.profile_paths" not in warm
    assert b"dot_bridge.profiles" not in warm


def test_listing_hashes_the_spec_once_for_all_protocol_versions(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from dot_bridge import agents, mcp_front, mcp_stdio, profiles

    digest = Mock(wraps=agents.spec_hash)
    monkeypatch.setattr(agents, "spec_hash", digest)
    dispatcher = mcp_stdio.McpDispatcher(profiles.resolve_profile(codex_home=str(tmp_path)))
    try:
        mcp_front._prepare_listing(tmp_path / "cache" / "listing", dispatcher)
        assert "server_version" in dispatcher.handle_message(HELLO)["result"]["serverInfo"]
        digest.assert_called_once_with()
    finally:
        dispatcher.close()
