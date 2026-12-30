# SPDX-License-Identifier: 0BSD
"""Dots route must stay explicit, scoped to the request and independent of ASB."""

import json

import pytest
from test_agent_tools import call, client, long_waits

from dot_bridge.errors import BackendError

pytest_plugins = ["test_agent_tools"]


def test_resource_discovery_and_scoped_replies(tmp_path, bundle):
    from dot_bridge.dots_workers import parse_report
    from dot_bridge.errors import BridgeError

    a = client(tmp_path, "host", bundle)
    for method, key in (("resources/list", "resources"), ("resources/templates/list", "resourceTemplates")):
        assert a.handle_message({"id": 2, "method": method})["result"] == {key: []}
    assert parse_report('{"run":"foreign","workers":[]}', "own", ["x"]) is None
    with pytest.raises(BridgeError, match="incomplete"):
        parse_report('{"run":"own","workers":[{"name":"x","answer":"hello","status":"completed"}]}', "own", ["x", "y"])
    with pytest.raises(BridgeError, match="launch"):
        parse_report('{"run":"own","error":"declined"}', "own", ["x"])
    a.close()


def test_adopt_inflight_dots_only_observes_original_submission(tmp_path, bundle, monkeypatch):
    a = client(tmp_path, "owner", bundle)
    bundle.backend.resolve_dot.return_value = ({"id": "dot"}, "room")
    original = a.team
    original.root.mkdir(parents=True, exist_ok=True)
    row = dict(
        v=1,
        name="alpha",
        id="old",
        turn=1,
        turns=[],
        requests=[],
        backend="dots",
        helpers=["one"],
        created_at="2026-01-01",
        timeout=60,
        status="running",
        phase="waiting",
        workspace="off",
        model="m",
        effort="xhigh",
        context_window=None,
        dot_receipt={"run": "same", "after": "cursor", "room": "room", "input_tokens": 1},
    )
    original._own(row)
    original._save(row)
    original.lease.release()
    b = client(tmp_path, "other", bundle)

    def answer(*args, **kwargs):
        assert kwargs["after"] == "cursor"
        return [
            {
                "id": "r",
                "is_from_dot": True,
                "text": json.dumps(
                    dict(run="same", workers=[dict(name="one", status="completed", answer="recovered")])
                ),
            }
        ]

    monkeypatch.setattr("dot_bridge.dots_workers.wait_for_dot_reply", answer)
    reply = call(b, "adopt", name="alpha")
    assert reply["structuredContent"]["turn"] == 1
    result = call(b, "wait", timeout=2)
    assert result["content"][0]["text"].endswith("\none\nrecovered")
    assert result["content"][0]["text"].startswith("[route dot_coordinator:")
    bundle.backend.send_message.assert_not_called()
    call(b, "close", name="alpha")
    b.close()


def tasks():
    return [dict(name=n, prompt="question " + n, ephemeral=True) for n in ("alpha", "bravo")]


def test_depleted_codex_refuses_before_dispatch(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    bundle.quota.preflight.return_value = {
        "allowed": False,
        "weekly_window": {"used_percent": 100, "reset_at": "later"},
    }
    reply = call(a, "spawn", name="low", prompt="test", ephemeral=True)
    assert reply["isError"] and reply["structuredContent"]["code"] == "out_of_credits"
    assert reply["structuredContent"]["reset_at"] == "later"
    bundle.asb.run_turn.assert_not_called()
    assert not call(a, "list")["structuredContent"]["agents"]
    a.close()


class _UnavailablePool:
    def acquire(self, key, **kwargs):
        from dot_bridge.worker_plane import WorkerUnavailable

        raise WorkerUnavailable("No Dot worker source could be forked.", ["fork:no_source"])

    def release(self, key, **kwargs):
        return {"remote_archive": "not_needed"}

    def close(self, **kwargs):
        pass


def test_coordinator_fallback_is_labelled_when_no_worker_can_be_forked(tmp_path, bundle, monkeypatch):
    a = client(tmp_path, "host", bundle)
    a.team.pool_factory = lambda b: _UnavailablePool()
    bundle.quota.preflight.return_value = {"allowed": False}
    bundle.backend.resolve_dot.return_value = ({"id": "dot"}, "room")
    bundle.backend.send_message.return_value = {"message_id": "m"}

    def answer(*args, **kwargs):
        req = json.loads(bundle.backend.send_message.call_args.args[0].splitlines()[-1])
        return [
            {"id": "noise", "is_from_dot": True, "text": '{"run":"different","workers":[]}'},
            {
                "id": "m2",
                "is_from_dot": True,
                "text": json.dumps(
                    dict(
                        run=req["run"],
                        workers=[
                            dict(
                                name=r["name"],
                                answer="answer " + r["name"],
                                status="completed",
                                model="gpt-6.3-astra",
                                effort="xhigh",
                            )
                            for r in reversed(req["assignments"])
                        ],
                    )
                ),
            },
        ]

    monkeypatch.setattr("dot_bridge.dots_workers.wait_for_dot_reply", answer)
    opts = dict(name="coordinator", prompt="check", backend="dots", assignments=tasks(), ephemeral=True)
    for invalid in (
        dict(workspace="read", workspace_root=str(tmp_path)),
        dict(service_tier="fast"),
        dict(context_window=1000),
        dict(assignments=[tasks()[0]] * 2),
        dict(assignments=[{"name": "one", "prompt": "not ephemeral", "ephemeral": False}]),
        dict(ephemeral=False),
    ):
        assert call(a, "spawn", **{**opts, **invalid})["isError"]
    assert not call(a, "spawn", **opts)["isError"]
    with long_waits(a):
        result = call(a, "wait", timeout=30)
    assert "answer alpha" in result["content"][0]["text"]
    assert "answer bravo" in result["content"][0]["text"]
    assert result["content"][0]["text"].startswith("[route dot_coordinator:")
    ready = result["structuredContent"]["ready"][0]
    assert ready["backend"] == "dots"
    assert ready["settings"]["route"] == "dot_coordinator"
    assert ready["settings"]["fallback_reasons"] == ["fork:no_source"]
    assert ready["dot_reported"][0]["model"] == "gpt-6.3-astra"
    assert call(a, "list")["structuredContent"]["agents"][0]["route"] == "dot_coordinator"
    bundle.asb.run_turn.assert_not_called()
    bundle.sessions.model_resolver.resolve.assert_not_called()
    bundle.quota.preflight.assert_not_called()
    assert call(a, "close", name="coordinator")["structuredContent"]["remote_archive"] == "not_needed"
    bundle.asb.archive_thread.assert_not_called()
    a.close()
    assert not list((tmp_path / ".dot_bridge" / "agents").glob("*.owner"))


def test_failed_agent_preflight_on_followup(tmp_path, bundle):
    a = client(tmp_path, "host", bundle)
    bundle.asb.run_turn.side_effect = BackendError("internal /oaiproto.path")
    call(a, "spawn", name="alpha", prompt="first", ephemeral=True)
    with long_waits(a):
        out = call(a, "wait", timeout=30)
    assert "oaiproto" not in str(out)
    assert out["structuredContent"]["ready"][0]["error_code"] == "backend_error"
    assert "preview" not in str(out["structuredContent"]["agents"])
    bundle.quota.preflight.return_value = {"allowed": False}
    assert call(a, "send", name="alpha", message="later")["structuredContent"]["code"] == "out_of_credits"
    assert bundle.asb.run_turn.call_count == 1
    call(a, "close", name="alpha")
    a.close()
