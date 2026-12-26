# SPDX-License-Identifier: 0BSD
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix21_k1 import SPAWN, interrupted, orphan, snapshot
from test_fix32_f5 import ALT, MODEL
from test_fix34_h3 import refuse_admission
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher

from dot_bridge import cli, dot_limits, model_health, recovery


@pytest.mark.parametrize("size", [600, 20000])
def test_retry_reply_size(dispatcher, monkeypatch, size):
    d, _ = dispatcher
    # Each prompt exceeds the display preview length.
    prompt = ("caller-supplied prompt " * (size // 22 + 1))[:size]
    monkeypatch.setitem(SPAWN, "prompt", prompt)
    initial, _, _ = interrupted(dispatcher, monkeypatch, batch=True)
    orphan(d, initial)
    call(d, "adopt", name="team")
    pages = {
        op: tool(d, op, **args)
        for op, args in [("result", dict(name="team", turn=1)), ("list", {}), ("wait", dict(names=["team"], timeout=0))]
    }
    for op, reply in pages.items():
        body = json.dumps(reply["structuredContent"])
        wire = json.dumps(reply)
        print(f"SIZE {size} {op} structured={len(body.encode())} wire={len(wire.encode())}")
    adoption = tool(d, "adopt", name="team")
    for reply in [adoption, *pages.values()]:
        wire = json.dumps(reply)
        assert len(wire.encode()) < 12_000
        if size > 2048:
            assert prompt not in wire and '"next_call_template"' in wire and '"prompt"' in wire
        else:
            # Only count literal retry arguments, since previews can also show this short prompt.
            assert wire.replace('\\"', '"').count(json.dumps(prompt)) == 1
    if size > 2048:
        assert prompt not in json.dumps(initial["original_calls"])


def test_retry_size_includes_generation_pin():
    from dot_bridge.advice import RETRY_ARGUMENT_BYTES, call_fields

    original = dict(name="one", prompt="\u00e9" * 330)
    args = dict(original, request_key="once", expected_generation_id="g" * 32)
    assert len(json.dumps(original).encode()) < RETRY_ARGUMENT_BYTES < len(json.dumps(args).encode())
    fields = call_fields(dict(tool="worker_spawn", arguments=args, template=True, required=list(original)))
    assert fields["next_call"] is None and fields["next_call_template"]["required"] == ["prompt"]
    assert fields["next_call_template"]["arguments"] == {k: v for k, v in args.items() if k != "prompt"}


def test_superseded_arguments_and_provenance(dispatcher, tmp_path, monkeypatch):
    d, b = dispatcher
    write_auth_json(tmp_path / "home")
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    initial, _, _ = interrupted(dispatcher, monkeypatch)
    orphan(d, initial)
    call(d, "adopt", name="team")
    page = call(d, "result", name="team", turn=1)
    refuse_admission(b.asb)
    call(d, "spawn", **page["next_call"]["arguments"])
    finish_batch(d, "team", 2)
    later = call(d, "result", name="team", turn=2)
    assert later["settings"]["default_substituted_to"] != MODEL
    earlier = call(d, "result", name="team", turn=1)
    assert "default_substituted_to" not in earlier["settings"]
    assert all("arguments" not in entry for entry in snapshot(d)["original_calls"].values())


def test_retained_refusal(dispatcher, tmp_path, monkeypatch):
    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    key = dot_limits.scope(home)
    now = Mock(return_value=1700000000)
    monkeypatch.setattr(model_health, "time", Mock(time=now))
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    for model, accepted in [(MODEL, False), (ALT, True)]:
        model_health.observe(home, key, model, accepted=accepted)
    ref = model_health.refused_models(home)[MODEL]["clear_ref"]
    now.return_value += model_health.TTL_S + 1
    health = call(d, "capabilities", refresh=True)["defaults"]
    assert health["effective_model"] == ALT and health["clear_ref"] == ref
    assert recovery.status(home)["refused_models"][MODEL]["clear_ref"] == ref
    assert model_health.observations(home)[MODEL]["clear_ref"] == ref
    assert MODEL not in model_health.default_health(home, ALT, CATALOG, on_refusal=True)["catalog_alternatives"]
    assert model_health.clear_refusal(home, ref)["status"] == "cleared"
    assert model_health.default_health(home, MODEL, CATALOG)["effective_model"] == MODEL


def test_refused_alternative_never_substitutes_to_itself(dispatcher, tmp_path, monkeypatch):
    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    key = dot_limits.scope(home)
    now = Mock(return_value=1700000000)
    monkeypatch.setattr(model_health, "time", Mock(time=now))
    b.backend.get_wham_models = Mock(return_value={"models": [r for r in CATALOG if r["slug"] in (MODEL, ALT)]})
    model_health.observe(home, key, MODEL, accepted=False)
    model_health.observe(home, key, ALT, accepted=True)
    now.return_value += model_health.TTL_S + 1
    attempts = refuse_admission(b.asb, always=True)
    call(d, "spawn", name="job", prompt="run")
    finish_batch(d, "job")
    page = tool(d, "result", name="job")["structuredContent"]
    assert attempts == [ALT]
    assert page["settings"]["default_substituted_from"] == MODEL
    assert page["settings"]["default_substituted_to"] == ALT


def test_legacy_provenance_after_reset():
    from dot_bridge.agents import AgentTeam

    receipt = dict(default_substituted_from=MODEL, default_substituted_to=ALT, reason="model_unavailable")
    row = dict(helpers=["one"], generation_substitutions={}, substitutions={"1": {"one": receipt}, "3": {}})
    assert AgentTeam._substitution_receipt(row, 2, "one") == receipt
    assert AgentTeam._substitution_receipt(row, 3, "one") == {}
    row["substitutions"]["4"] = {"one": dict(receipt, default_substituted_to=MODEL)}
    assert AgentTeam._substitution_receipt(row, 4, "one") == {}


def test_replay_transport(dispatcher, monkeypatch, tmp_path):
    d, _ = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch)
    saved = initial["original_calls"]["1"]
    saved["arguments"]["workspace_root"] = str(tmp_path)
    saved["required"].append("workspace_root")
    orphan(d, initial)
    call(d, "adopt", name="team")
    # Install the no-root HTTP variant's spawn properties on the serving dispatcher.
    from dot_bridge.doc_spec import listings

    properties = next(
        t["inputSchema"]["properties"]
        for mode, rows in listings()
        if mode.startswith("http")
        for t in rows
        if t["name"] == "worker_spawn" and "workspace_root" not in t["inputSchema"]["properties"]
    )
    monkeypatch.setitem(d._tools, "worker_spawn", replace(d._tools["worker_spawn"], properties=properties))
    page = call(d, "result", name="team", turn=1)
    assert not page.get("next_call")
    template = page["next_call_template"]
    assert template["unsupported_here"] == ["workspace_root"]
    assert "workspace_root" in template["required"] and "workspace_root" not in template["arguments"]


def test_large_member_retry(dispatcher, monkeypatch):
    from test_fix22_g3 import snapshot as job_snapshot
    from test_fix32_f4 import reject
    from test_fix33_h2c import unsubmitted
    from test_round12_integrity import respond

    from dot_bridge.worker_plane import WorkerPool

    d, b = dispatcher
    b.asb.script = respond("ok")
    long = "large prompt " * 1800
    tasks = [dict(name=name, prompt=long) for name in ("left", "right")]
    args = dict(name="job", assignments=tasks, request_key="initial")
    with monkeypatch.context() as patch:
        patch.setattr(WorkerPool, "_inherited_turns", reject)
        call(d, "spawn", **args)
        finish_batch(d, "job")
        first = call(d, "result", name="job")["next_call_template"]
        call(d, "spawn", **(args | first["arguments"]))
        finish_batch(d, "job", 2)
    row = job_snapshot(d)
    assert [key for key, value in row.items() if long in json.dumps(value)] == []
    template = unsubmitted(d, "right")
    assert template["template"] and "assignments" in template["required"]
    retry = template["arguments"] | {"assignments": [tasks[1]]}
    assert tool(d, "spawn", **(retry | {"assignments": [dict(name="right", prompt="changed")]}))["isError"]
    assert call(d, "spawn", **retry)["turn"] == 3
    finish_batch(d, "job", 3)


def test_close_discards_replay_arguments(dispatcher, monkeypatch):
    d, _ = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch)
    orphan(d, initial)
    call(d, "adopt", name="team")
    assert snapshot(d)["original_calls"]["1"]["arguments"]["prompt"] == SPAWN["prompt"]
    saved = []
    save = d.team._save

    def record(row):
        save(row)
        if row.get("closing"):
            saved.append("arguments" in row["original_calls"]["1"])

    monkeypatch.setattr(d.team, "_save", record)
    call(d, "close", name="team", discard_unread=True)
    assert saved and not any(saved)


def test_unmatched_punctuation(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--version", "status"])
    assert "Use --version without a command. No work was admitted." in capsys.readouterr().err
