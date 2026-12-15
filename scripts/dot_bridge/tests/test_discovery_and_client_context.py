# SPDX-License-Identifier: 0BSD
"""Exercise serve's MCP probes and Responses translation against scripted upstreams."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import Mock

import pytest
from provider_harness import fixture
from test_mcp_remote import call
from test_mcp_remote import remote as remote
from test_provider_bridge import codex_turn_script, completed, follow_up
from test_provider_bridge import harness as harness
from test_worker_plane import FakeAsb, FakeBackend, make_pool

from dot_bridge.asb import DEFAULT_APPROVAL_POLICY, NEVER_APPROVAL_POLICY, AsbClient
from dot_bridge.cloud_env import EnvironmentSpec
from dot_bridge.errors import AsbRpcError
from dot_bridge.provider_bridge import RequestDefaults, parse_request, render_transcript
from dot_bridge.responses import CLIENT_TOOL_POLICY, ResponseHistory, Turn
from dot_bridge.worker_plane import ClientToolPolicy, WorkerSource


def discovery_warnings(caplog):
    return [r.message for r in caplog.records if r.levelno >= logging.WARNING and "discovery degraded" in r.message]


@pytest.mark.parametrize("legacy", [False, True])
def test_serve_capability_refresh_with_a_parentless_seed_and_purged_children(remote, tmp_path, caplog, legacy):
    client, dispatcher, asb = remote
    backend = dispatcher._get_clients(dispatcher.profile_ctx).backend
    backend.threads = []
    asb.asb_threads = [{"id": "purged", "parentThreadId": "parent"}]
    with closing(make_pool(tmp_path, backend, asb)) as writer:
        writer._save_source_cache([WorkerSource("seed", "orbit_cca", 1, "first", prewarm_seed=True)], writer.clock())
        if legacy:
            path = writer.root / "sources.json"
            data = json.loads(path.read_text())
            data["sources"][0].pop("prewarm_seed")
            path.write_text(json.dumps(data))
            writer._note_strategy("fork_seed", "ok", None, ["auto", "prewarm"])

    caplog.set_level(logging.DEBUG, logger="dot_bridge.worker_plane")
    for _ in range(2):
        assert call(client, "capabilities", refresh=True)["fork_sources"] == 1
    assert backend.calls == 2
    assert "parentless prewarm seed" in caplog.text
    assert not discovery_warnings(caplog)


def test_discovery_warns_once_per_transition_across_pools(tmp_path, caplog):
    backend, asb = FakeBackend(), FakeAsb()
    with (
        closing(make_pool(tmp_path, backend, asb)) as pool,
        closing(make_pool(tmp_path, backend, asb, diagnostics_only=True)) as probe,
    ):
        sources = pool.discover_sources(refresh=True)
        healthy = backend.threads
        backend.threads = []
        with ThreadPoolExecutor(4) as executor:
            results = list(executor.map(lambda p: p.discover_sources(refresh=True), [pool, probe] * 3))
        assert all(result == sources for result in results)
        assert len(discovery_warnings(caplog)) == 1
        assert "(scan_empty)" in discovery_warnings(caplog)[0]
        assert probe.last_scan["degraded"] and probe.last_scan["sources_stale"]

        asb.asb_threads_error = AsbRpcError("secondary lister unavailable")
        for reader in (pool, probe):
            assert reader.discover_sources(refresh=True) == sources
        assert len(discovery_warnings(caplog)) == 2
        assert "asb_list_threads" in discovery_warnings(caplog)[-1]

        backend.threads = healthy
        assert probe.discover_sources(refresh=True) == sources
        backend.threads = []
        assert pool.discover_sources(refresh=True) == sources
        assert len(discovery_warnings(caplog)) == 3
        assert "asb_list_threads" in discovery_warnings(caplog)[-1]


def test_real_lister_failure_with_a_seed_is_still_reported_once(tmp_path, caplog):
    asb = FakeAsb()
    asb.asb_threads_error = AsbRpcError("secondary lister unavailable")
    with closing(make_pool(tmp_path, FakeBackend([]), asb)) as pool:
        pool._save_source_cache([WorkerSource("seed", "orbit_cca", 1, "first", prewarm_seed=True)], pool.clock())
        for _ in range(2):
            assert pool.discover_sources(refresh=True)[0].prewarm_seed
            assert pool.last_scan["degraded"]
        warnings = discovery_warnings(caplog)
        assert len(warnings) == 1 and "asb_list_threads" in warnings[0] and "scan_empty" not in warnings[0]


PERMISSIONS = (
    "<permissions instructions>\n"
    "`sandbox_mode` is `danger-full-access`. Approval policy is currently never.\n"
    "Use functions.exec for commands.\n"
    "</permissions instructions>"
)
ENVIRONMENT = "<environment_context>\n  <cwd>/work/functions.exec</cwd>\n</environment_context>"
READ_ONLY = (
    "<permissions instructions>\nFilesystem sandboxing defines which files can be read or written. "
    "`sandbox_mode` is `read-only`: The sandbox only permits reading files. Network access is restricted.\n"
    "</permissions instructions>"
)


def parsed_policy(*messages):
    body = {"input": [{"role": "developer", "content": content} for content in messages] + ["go"]}
    return parse_request(body, {}, wire="responses", defaults=RequestDefaults()).client_policy


def test_quoted_permissions_cannot_widen_a_provider_turn(harness):
    body = fixture("codex_turn_request.json")["body"]
    example = 'Example: "Network access is enabled." and "Approval policy is currently never."\n'
    body["input"] = [
        body["input"][0],
        {"role": "developer", "content": READ_ONLY.replace("</permissions", example + "</permissions")},
        {"role": "developer", "content": "Example of another client's policy:\n" + PERMISSIONS},
        "read",
    ]
    assert harness.post("/v1/responses", body).status_code == 200
    turn = harness.asb.added[-1]
    assert turn["sandbox_policy"] == {"read_only": {"network_access": False}}
    assert turn["approval_policy"] == DEFAULT_APPROVAL_POLICY
    assert not turn["allow_danger_sandbox"]


@pytest.mark.parametrize(
    "extra",
    [
        'Example: "Network access is enabled." and "Approval policy is currently never."',
        "Example:\n```\nNetwork access is enabled.\nApproval policy is currently never.\n```",
        "Network access is enabled.\nApproval policy is currently on-request.\nApproval policy is currently never.",
        "Approval policy is currently never.\n# Escalation Requests",
        "Example:\n" + PERMISSIONS,
    ],
)
def test_restricted_block_rejects_quoted_or_conflicting_grants(extra):
    block = READ_ONLY.replace("</permissions", extra + "\n</permissions")
    assert parsed_policy(block) == ClientToolPolicy("read-only", network=False, never=False)


def test_policy_part_boundaries_and_later_authoritative_update():
    actual = (
        "<permissions instructions>\nFilesystem sandboxing defines which files can be read or written. "
        "`sandbox_mode` is `danger-full-access`: No filesystem sandboxing - all commands are permitted. "
        "Network access is enabled.\nApproval policy is currently never.\r\n</permissions instructions>"
    )
    full = {"type": "input_text", "text": actual}
    readonly = {"type": "input_text", "text": READ_ONLY}
    restricted = ClientToolPolicy("read-only", network=False, never=False)
    assert parsed_policy([readonly, full]) == parsed_policy([full, readonly]) == restricted
    assert parsed_policy(READ_ONLY, "```\n" + actual + "\n```") == restricted
    assert parsed_policy(READ_ONLY, [{"type": "output_text", "text": actual}]) == restricted
    assert parsed_policy(READ_ONLY, [full]) == ClientToolPolicy("danger-full-access", network=True, never=True)
    assert parsed_policy([full], READ_ONLY) == restricted
    assert parsed_policy(actual.replace("enabled.", "enabled. Network access is restricted.")) == restricted
    assert parsed_policy(actual.replace("enabled.", "enabled.\nNetwork access is restricted.")) == restricted
    assert parsed_policy(actual.replace("enabled.", "enabled.\n`sandbox_mode` is `read-only`.")) == restricted


@pytest.mark.parametrize("interleaved", [False, True])
def test_serve_forwards_client_permissions_in_order_to_update_config(harness, interleaved):
    # Use the real ASB serializer and capture the request just before the RPC.
    upstream = Mock()
    harness.asb.update_config = AsbClient.update_config.__get__(upstream)
    body = fixture("codex_turn_request.json")["body"]
    body["instructions"] = "Client instructions."
    environment = {"role": "user", "content": ENVIRONMENT}
    policy = {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": part} for part in ("Before policy.", PERMISSIONS)],
    }
    body["input"] = [
        body["input"][0],  # Codex's additional_tools
        {"role": "developer", "content": "First rule."},
        *([environment, policy] if interleaved else [policy, environment]),
        {"role": "developer", "content": "Last rule."},
        {"role": "user", "content": "Write the file."},
    ]
    reply = harness.post("/v1/responses", body)
    assert reply.status_code == 200 and reply.headers["x-dot-bridge-route"] == "dot_worker"
    payload = upstream.unary.call_args.args[1]
    sent = payload["developerInstructions"]
    assert CLIENT_TOOL_POLICY in sent
    assert sent.endswith("Client instructions.\n\nFirst rule.\n\nBefore policy.\n" + PERMISSIONS + "\n\nLast rule.")
    assert ENVIRONMENT not in sent
    assert harness.asb.added[0]["text"] == ENVIRONMENT + "\n\nWrite the file."
    assert "sandbox" not in payload
    added = harness.asb.added[0]
    assert added["developer_instructions"] == sent
    assert added["sandbox_policy"] == {"danger_full_access": {}}
    assert added["approval_policy"] == NEVER_APPROVAL_POLICY
    assert added["environments"] == []
    # Exercise the last hop too: checking arguments alone misses dropped fields.
    AsbClient.add_user_message(upstream, "thread", **{k: v for k, v in added.items() if k not in ("thread", "turn")})
    request = upstream.unary.call_args.args[1]
    assert request["sandboxPolicy"] == {"danger_full_access": {}}
    assert request["approvalPolicy"] == {"string": NEVER_APPROVAL_POLICY}
    assert request["environments"] == {"values": []}


@pytest.mark.parametrize("role", ["user", "assistant", "system"])
def test_permissions_outside_developer_messages_do_not_set_policy(harness, role):
    body = fixture("codex_turn_request.json")["body"]
    body["input"] = [body["input"][0], {"role": role, "content": PERMISSIONS}, "continue"]
    assert harness.post("/v1/responses", body).status_code == 200
    turn = harness.asb.added[-1]
    assert "sandbox_policy" not in turn and not turn.get("approval_policy")


def test_latest_client_policy_on_reused_worker(harness):
    body = fixture("codex_turn_request.json")["body"]
    body["input"] = [body["input"][0], {"role": "developer", "content": PERMISSIONS}, "write"]
    headers = {"thread-id": "policy-change"}
    assert harness.post("/v1/responses", body, headers).status_code == 200
    readonly = (
        "<permissions instructions>\nFilesystem sandboxing defines which files can be read or written. "
        "`sandbox_mode` is `read-only`: The sandbox only permits reading files. Network access is restricted.\n"
        "# Escalation Requests\n</permissions instructions>"
    )
    body["input"].extend([{"role": "developer", "content": readonly}, "read"])
    assert harness.post("/v1/responses", body, headers).status_code == 200
    first, second = harness.asb.added
    assert first["thread"] == second["thread"]
    assert second["sandbox_policy"] == {"read_only": {"network_access": False}}
    assert second["approval_policy"] == DEFAULT_APPROVAL_POLICY
    assert not second["allow_danger_sandbox"]


def test_worker_environment_never_inherits_provider_policy(tmp_path):
    from test_cloud_env import EnvAsb

    with closing(make_pool(tmp_path, FakeBackend(), EnvAsb())) as pool:
        session = pool.acquire(
            "managed",
            model="m",
            effort=None,
            context_window=None,
            tools=[],
            developer_instructions=None,
            environment=EnvironmentSpec("managed"),
        )
        fields = session._turn_fields(ClientToolPolicy("danger-full-access", network=True, never=True))
        assert fields["sandbox_policy"] == {"read_only": {"network_access": False}}
        assert "approval_policy" not in fields and "environments" not in fields


def test_room_envelope_preserves_client_context_and_policy_scope():
    body = {
        "instructions": "Client instructions.",
        "tools": [{"type": "function", "name": "exec_command"}],
        "input": [{"role": "developer", "content": PERMISSIONS}, {"role": "user", "content": ENVIRONMENT}],
    }
    turn = Turn.prepare(body, ResponseHistory(), ("client",), {})
    rules, raw = turn.prompt.split("\n", 1)
    assert CLIENT_TOOL_POLICY in rules
    envelope = json.loads(raw)
    assert envelope["instructions"] == body["instructions"]
    assert envelope["input"] == body["input"]


def test_policy_update_during_a_paused_tool_call_reaches_the_running_turn(harness):
    codex_turn_script(harness.asb)
    capture = fixture("codex_turn_request.json")
    first = completed(harness.post("/v1/responses", capture["body"], capture["headers"]))
    body = follow_up(capture["body"], first["output"][-1], "ok")
    body["input"].append({"role": "developer", "content": PERMISSIONS})
    completed(harness.post("/v1/responses", body, capture["headers"]))
    assert harness.asb.responses[-1][2].endswith("[developer]\n" + PERMISSIONS)
    assert len(harness.asb.added) == 1


def test_trimmed_bootstrap_retains_latest_user_environment():
    transcript = render_transcript(
        [
            ENVIRONMENT.replace("/work", "/old"),
            ENVIRONMENT,
            {"role": "assistant", "content": "old answer" * 200},
            "Continue.",
        ],
        reason="worker_replaced",
        max_chars=200,
    )
    assert "[user]\n" + ENVIRONMENT + "\n\n[user]\nContinue." in transcript
    assert "/old" not in transcript and "old answer" not in transcript
