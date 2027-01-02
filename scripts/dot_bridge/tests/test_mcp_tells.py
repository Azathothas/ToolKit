# SPDX-License-Identifier: 0BSD
"""What the tools say about themselves: a caller learns what works here before it tries, and why something does not."""

import json

import pytest
from test_agent_answers import launch

from dot_bridge.mcp_stdio import McpDispatcher
from dot_bridge.profiles import resolve_profile

TRANSFERS = {
    "full": ("dot_upload_file", "dot_download_file", "compute_push", "compute_pull", "env_push", "env_pull"),
    "compute": ("compute_push", "compute_pull", "env_push", "env_pull"),
}
HTTP = {"http_client": ("test", "1"), "scope": json.dumps(["owner", "session"])}


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A real server on an empty home. Without a sign-in nothing is ever sent."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    made = []

    def start(**options):
        made.append(McpDispatcher(resolve_profile(codex_home=tmp_path), **options))
        return made[-1]

    yield start
    for dispatcher in made:
        dispatcher.close()


def ask(d, method, http=False, **params):
    more = dict(HTTP, profile_override=d.profile_ctx) if http else {}
    return d.handle_message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, **more)["result"]


def listing(d, http=False):
    return {tool["name"]: tool for tool in ask(d, "tools/list", http)["tools"]}


def call(d, tool, http=False, **arguments):
    answer = ask(d, "tools/call", http, name=tool, arguments=arguments)
    return answer["structuredContent"], answer["isError"]


@pytest.mark.parametrize("http", [False, True])
@pytest.mark.parametrize("tool_set", ["full", "compute"])
def test_a_file_tool_that_is_off_says_so_in_the_list_and_in_its_answer(server, tmp_path, tool_set, http):
    cause = "--allowed-file-root" if http else "--disable-file-tools"
    off, on = server(tool_set=tool_set), server(tool_set=tool_set, allowed_file_root=tmp_path)
    shown, usual = listing(off, http), listing(on, http)
    assert shown.keys() == usual.keys()
    for name, tool in shown.items():
        marked = tool["description"].startswith("Disabled (")
        assert marked == (name in TRANSFERS[tool_set]), name
        assert not marked or cause in tool["description"]
        assert not usual[name]["description"].startswith("Disabled (")
    arguments = {
        "dot_upload_file": dict(path="a"),
        "dot_download_file": dict(file_id="a", dest_path="b"),
        "env_push": dict(worker="a", local="b", remote="c"),
        "env_pull": dict(worker="a", local="b", remote="c"),
    }
    for name in TRANSFERS[tool_set]:
        if http and name.startswith("compute_"):
            continue  # Over HTTP the lease of the session is asked first.
        answer, failed = call(off, name, http, **arguments.get(name, dict(lease="a", local="b", remote="c")))
        assert failed and answer["code"] == "file_tools_disabled" and cause in answer["error"], name


def test_the_folder_for_uploads_is_shown_before_a_path_is_chosen(server, tmp_path):
    d = server(tool_set="full", allowed_file_root=tmp_path, result_root=tmp_path)
    assert call(d, "bridge_capabilities")[0]["file_tools"] == {"state": "on", "root": str(tmp_path.resolve())}
    # A client of a gateway learns that they work, and no path of that computer.
    assert call(d, "bridge_capabilities", http=True)[0]["file_tools"] == {"state": "on"}
    assert call(server(tool_set="full"), "bridge_capabilities")[0]["file_tools"] == {
        "state": "off",
        "reason": "--disable-file-tools",
    }
    wrong = call(server(tool_set="full", allowed_file_root=tmp_path / "no"), "bridge_capabilities")[0]["file_tools"]
    assert wrong["state"] == "off" and "names no folder" in wrong["reason"] and wrong["root"].endswith("no")
    answer, failed = call(server(tool_set="full", allowed_file_root=tmp_path / "no"), "dot_upload_file", path="a")
    assert failed and answer["code"] == "file_tools_disabled" and "names no folder" in answer["error"]
    assert "file_tools" not in call(server(), "bridge_capabilities")[0]  # This set has none.
    # The set compute has no bridge_capabilities.
    assert call(server(tool_set="compute", allowed_file_root=tmp_path), "compute_list", offline=True)[0][
        "file_root"
    ] == str(tmp_path.resolve())


@pytest.mark.parametrize("tool_set", ["full", "compute"])
def test_each_env_tool_names_the_targets_that_it_takes(server, tool_set):
    from dot_bridge.env_access import PC_VERBS

    told = {
        name: tool["inputSchema"]["properties"]["target"]["description"]
        for name, tool in listing(server(tool_set=tool_set)).items()
        if "target" in tool["inputSchema"]["properties"]
    }
    assert {"env_ls", "env_read", "env_exec", "env_push"} <= told.keys()
    for name, text in told.items():
        if name.removeprefix("env_") not in PC_VERBS:
            assert "pc: env_status, env_info only" in text, name


@pytest.mark.parametrize(
    "tool, more",
    [("env_ls", dict(path="a")), ("env_read", dict(path="a")), ("env_exec", dict(argv=["true"]))],
)
def test_a_wrong_target_is_told_before_any_sign_in(server, tool, more):
    d = server(tool_set="full")
    answer, failed = call(d, tool, target="pc", **more)
    assert failed and answer["code"] == "environment_unsupported" and "status and info" in answer["error"]
    for given in ({}, {"target": "dot-workspace", "worker": "one"}):
        answer, failed = call(d, tool, **given, **more)
        assert failed and answer["code"] == "validation_error"
        assert "--" not in answer["error"] and "worker" in answer["error"] and "target" in answer["error"]


@pytest.mark.parametrize("line", ["ls folder", "read file", "exec -- true", "push here there", "pull there here"])
def test_the_command_line_says_it_before_any_sign_in_too(tmp_path, line):
    verb, _, rest = line.partition(" ")
    answer = json.loads(launch(tmp_path, "env", verb, "--target", "pc", "--json", *rest.split()).stdout)
    assert answer["code"] == "environment_unsupported" and "status and info" in answer["error"]


@pytest.mark.parametrize("http", [False, True])
def test_the_number_of_names_is_in_the_schema(server, http):
    d = server()
    names = listing(d, http)["worker_wait"]["inputSchema"]["properties"]["names"]
    assert (names["minItems"], names["maxItems"]) == (1, 32)
    for wrong in ([], ["a"] * 33):
        answer, failed = call(d, "worker_wait", http, names=wrong)
        assert failed and "1 to 32" in answer["error"]
    assert call(d, "worker_wait", http, names=["a"] * 32)[0]["code"] == "unknown_id"


@pytest.mark.parametrize(
    "tool, arguments, said",
    [
        ("bridge_capabilities", dict(extra=1), "Unknown option arguments.extra. It takes refresh, slot_only."),
        ("env_history", dict(limit=0), "arguments.limit must be from 1 to 1000."),
        ("env_history", dict(limit=1001), "arguments.limit must be from 1 to 1000."),
        ("dot_delegate_status", dict(id=""), "arguments.id must not be empty."),
        ("dot_upload_file", dict(path=" "), "arguments.path must not be empty."),
        ("worker_send", dict(name="a", message="b", request_key=""), "arguments.request_key must not be empty."),
        ("worker_result", dict(name="a", save_to=""), "arguments.save_to must not be empty."),
        ("worker_spawn", dict(name="a", prompt="b", backend="nope"), "Use one of dots, codex."),
    ],
)
def test_a_wrong_value_is_answered_with_the_right_ones(server, tmp_path, tool, arguments, said):
    d = server(tool_set="full", allowed_file_root=tmp_path, allow_codex_credits=True)
    answer, failed = call(d, tool, **arguments)
    assert failed and answer["code"] == "validation_error" and said in answer["error"]


@pytest.mark.parametrize("root", [False, True])
@pytest.mark.parametrize("http", [False, True])
def test_a_refused_option_names_only_what_the_list_shows(server, tmp_path, http, root):
    d = server(tool_set="full", **({"allowed_file_root": tmp_path} if root else {}))
    for name, tool in listing(d, http).items():
        required = {key: "a" for key in tool["inputSchema"].get("required", ())}
        answer, failed = call(d, name, http, **required, no_such_option=1)
        if not failed or "It takes " not in answer["error"]:
            continue  # Another wrong value was met first.
        told = answer["error"].partition("It takes ")[2].rstrip(".").split(", ")
        if not tool["inputSchema"]["properties"]:
            assert told == ["none"], name
            continue
        assert set(told) <= tool["inputSchema"]["properties"].keys(), name


def test_an_answer_of_the_job_tool_has_a_code(server, monkeypatch):
    from dot_bridge import compute_job

    quiet = {"state": "quiet", "reason": "lease_quiet", "detail": "-"}
    monkeypatch.setattr(compute_job, "tool", lambda *_, **__: (dict(quiet), 1))
    assert call(server(tool_set="compute"), "compute_job", lease="a", action="list")[0]["code"] == "lease_quiet"
