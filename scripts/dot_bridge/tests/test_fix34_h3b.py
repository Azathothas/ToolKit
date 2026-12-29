# SPDX-License-Identifier: 0BSD
import json
from unittest.mock import MagicMock

import pytest
from dot_bridge.post_install import sign_in_step
from test_fix20_g2b import call
from test_fix_f import finish_batch
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import cli, recovery
from dot_bridge.errors import AuthError


@pytest.fixture
def services(monkeypatch):
    backend, asb = MagicMock(), MagicMock()
    for name, fake in [("DotsBackendClient", backend), ("AsbClient", asb)]:
        factory = MagicMock()
        factory.return_value.__enter__.return_value = fake
        monkeypatch.setattr(cli, name, factory)
    return backend, asb


def invoke(home, capsys, *args):
    code = cli.main(["--codex-home", str(home), "--json", *args])
    return code, json.loads(capsys.readouterr().out)


def test_sources(tmp_path, capsys, services):
    backend, asb = services
    backend.get_wham_models.side_effect = asb.list_models.side_effect = AuthError("signed out")
    code, body = invoke(tmp_path, capsys, "models")
    assert code and body["status"] == "failed"
    assert (
        cli.main(["--codex-home", str(tmp_path), "models"])
        and sign_in_step(tmp_path).command in capsys.readouterr().err.splitlines()[0]
    )
    backend.get_wham_models.side_effect = None
    backend.get_wham_models.return_value = {"models": [{"slug": "example"}]}
    code, body = invoke(tmp_path, capsys, "models")
    assert code == 0 and body["status"] == "partial" and body["count"] == 1


def test_worker_models(tmp_path, capsys, services):
    backend, asb = services
    asb.list_models.return_value = {}
    backend.get_wham_models.return_value = {
        "models": [
            dict(
                slug="gpt-6.2-sol",
                context_window=500000,
                max_context_window=872000,
                supported_reasoning_levels=[dict(effort=e) for e in ["low", "ultra"]],
            )
        ]
    }
    code, body = invoke(tmp_path, capsys, "models", "--workers")
    assert code == 0
    row = body["models"][0]
    assert row["context_window"] == 500000 and row["worker"]["max_context_window"] == 272000
    assert row["worker"]["efforts"] == ["low"] and body["cost"]["quote"]["status"] == "unpriced"


def test_defaults(tmp_path, capsys, services):
    services[0].get_wham_models.return_value = {"models": [{"slug": "gpt-6.2-sol"}]}
    services[1].list_models.return_value = {}
    path = tmp_path / "config.toml"
    path.write_text("# keep\n[other]\nx = 1\n")
    cmd = ["models", "defaults"]
    _, plan = invoke(tmp_path, capsys, *cmd, "--model", "gpt-6.2-sol", "--effort", "low", "--dry-run")
    assert plan["changed"] and "model =" not in path.read_text()
    assert invoke(tmp_path, capsys, *cmd, "--model", "gpt-6.2-sol", "--effort", "low")[0] == 0
    assert invoke(tmp_path, capsys, *cmd)[1]["model"] == "gpt-6.2-sol"
    assert invoke(tmp_path, capsys, *cmd, "--reset", "model")[1]["effort"] == "low"
    assert invoke(tmp_path, capsys, *cmd, "--reset")[1]["effort"] is None
    assert path.read_text() == "# keep\n[other]\nx = 1\n"


@pytest.mark.parametrize(
    "args,argument,value",
    [
        (["dot", "cloud-computer", "typo"], "action", "typo"),
        (["delegate", "--mode", "elsewhere", "work"], "--mode", "elsewhere"),
        (["dot-worker", "probe", "--context-window", "abc"], "--context-window", "abc"),
        (["dot-worker", "probe", "--worker-strategy", "typo"], "--worker-strategy", "typo"),
        (["env", "stop"], "--worker", None),
        (["pool", "create", "name"], "--members", None),
        (["configuration", "pool", "delete"], "action", "delete"),
        (["analytics", "--by", "credits"], "--by", "credits"),
    ],
)
def test_parser_errors(tmp_path, capsys, args, argument, value):
    code, body = invoke(tmp_path, capsys, *args)
    assert code == 2 and body["pre_admission"] and argument in body["argument"]
    assert body["rejected_value"] == value and body["expected"]


def test_inventory(tmp_path, capsys, services):
    (tmp_path / ".dot_bridge/workers").mkdir(parents=True)
    digest = "a" * 64
    (tmp_path / ".dot_bridge/workers/registry.json").write_text(
        json.dumps({"schema_version": 1, "workers": {digest: {"status": "idle", "strategy": "fork"}}})
    )
    services[1].auth.read.return_value.account_id = "fixture"
    code, doc = invoke(tmp_path, capsys, "compute", "list", "--offline")
    assert code == 0
    workers = [r for r in doc["resources"] if r["kind"] == "worker"]
    assert len(workers) == 1 and digest[:12] in workers[0]["action"]
    assert all(r.get("reason") for r in doc["resources"] if r["state"] == "unverified")
    services[1].unary.assert_not_called()


def test_help(capsys):
    def help_for(*args):
        with pytest.raises(SystemExit):
            cli.main([*args, "--help"])
        return " ".join(capsys.readouterr().out.split())

    for name in ["delegate", "dot-worker"]:
        text = help_for(name)
        assert "56000" in text and "32000" in text
    assert "--haiku-model" not in help_for("use", "dots")
    assert "--haiku-model" in help_for("use", "claude")


def test_cost(tmp_path, capsys):
    _, doc = invoke(tmp_path, capsys, "usage", "--credits", "--offline", "--source", "bridge")
    assert doc["cost"]["balance"]["status"] == "unverified"
    assert doc["cost"]["quote"]["status"] == "unpriced"
    assert doc["cost"]["historical_estimate"]["basis"]


def test_requested(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("ok")
    call(d, "spawn", name="job", prompt="test", context_window="default")
    finish_batch(d, "job")
    view = call(d, "result", name="job", verbose=True)
    req = view["settings"]
    assert req["raw"] == {"context_window": "default"} and req["selection_reason"] == "configured_default"
    assert req["selected_model"] and req["resolved_window"]


def test_hints(tmp_path, capsys):
    assert "recovery status" in recovery.reconcile(tmp_path, "unknown")["next_command"]
    with pytest.raises(SystemExit):
        cli.main(["configuration", "pool", "--help"])
    assert "configuration select default" in " ".join(capsys.readouterr().out.split())


def test_account_evidence_and_human_view(tmp_path, capsys, services):
    from conftest import write_auth_json
    from test_fix32_f5 import ALT, MODEL

    from dot_bridge import dot_limits, model_health

    write_auth_json(tmp_path)
    key = dot_limits.scope(tmp_path)
    model_health.observe(tmp_path, key, MODEL, accepted=False)
    model_health.observe(tmp_path, key, ALT, accepted=True)
    backend, asb = services
    asb.list_models.return_value = {}
    backend.get_wham_models.return_value = {"models": [dict(slug=m) for m in [MODEL, ALT]]}
    code, view = invoke(tmp_path, capsys, "models", "--workers")
    assert code == 0 and view["defaults"]["accepted_alternative"] == ALT
    rows = {r["id"]: r for r in view["models"]}
    assert rows[MODEL]["observation"]["status"] == "refused" and rows[MODEL]["worker"]["clear_ref"]
    assert rows[ALT]["observation"]["status"] == "accepted"
    assert cli.main(["--codex-home", str(tmp_path), "models", "--workers"]) == 0
    text = capsys.readouterr().out
    assert "recovery reconcile" in text and "unpriced" in text and ALT in text


def test_inventory_live_and_pool_removal(tmp_path, capsys, services, monkeypatch):
    from pathlib import Path

    from dot_bridge import env_access
    from dot_bridge.container_lock import compute_root

    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    backend, asb = services
    asb.auth.read.return_value.account_id = "fixture"
    account = compute_root(tmp_path, asb)
    handle = "env-" + "a" * 32
    base = tmp_path / ".dot_bridge"
    (base / "env").mkdir(parents=True)
    (base / "env/leases.json").write_text(
        json.dumps(
            {
                handle: dict(
                    mode="draft",
                    state="running",
                    account=account.name,
                    environment_config_id="one",
                    environment_id="machine",
                )
            }
        )
    )
    (base / "dot-pools.json").write_text(
        json.dumps([dict(id="one", members=["first", "second"]), dict(id="two", members=["third", "fourth"])])
    )
    monkeypatch.setattr(env_access.EnvService, "status", lambda self, env, timeout: {"phase": "running"})
    asb.unary.return_value = {
        "data": {
            "values": [
                {"id": "one", "name": "owned", "is_owner": True},
                {"id": "two", "name": "foreign", "is_owner": False},
            ]
        }
    }
    code, out = invoke(tmp_path, capsys, "compute", "list")
    assert code == 0
    by_kind = {r["kind"]: r for r in out["resources"]}
    assert by_kind["lease"]["action_argv"][-1] == handle and by_kind["draft"]["source"] == "live"
    assert [r["name"] for r in out["resources"] if r["kind"] == "configuration"] == ["owned"]
    assert by_kind["configuration"]["action"] is None
    assert invoke(tmp_path, capsys, "pool", "remove", "one")[0] == 0
    assert [p["id"] for p in json.loads((base / "dot-pools.json").read_bytes())] == ["two"]


def test_quota_and_lookup_hint(tmp_path, capsys, services, monkeypatch):
    monkeypatch.setattr(
        cli.QuotaInspector,
        "snapshot",
        lambda *a, **kw: {"dot": {"remaining": None}, "reset_credits": {"available_count": 4}},
    )
    code, view = invoke(tmp_path, capsys, "quota")
    assert code == 0 and view["cost"]["balance"]["remaining"] is None
    assert view["cost"]["quote"]["status"] == "unpriced" and view["cost"]["first_turn_input_tokens"]["min"] >= 15000
    code, view = invoke(tmp_path, capsys, "env", "preflight", "--worker", "unknown")
    assert code and view["next_command"] == "dot_bridge dot-worker list"
    assert view["error_code"] == "unknown_id" and "Unknown worker" in view["detail"]
    assert invoke(tmp_path, capsys, "dot-worker", "list")[0] == 0
    code, view = invoke(tmp_path, capsys, "env", "preflight", "--worker", "env-" + "a" * 32)
    assert code and view["next_command"] == "dot_bridge compute list"
    with pytest.raises(SystemExit):
        cli.main(["delegate", "--help"])
    short = " ".join(capsys.readouterr().out.split()).split("--no-wait ")[-1]
    assert "--allow-codex-credits" in short


def test_receipt_after_model_substitution(dispatcher, tmp_path):
    from unittest.mock import Mock

    from conftest import write_auth_json
    from provider_harness import WORKER_CATALOG as CATALOG
    from test_fix32_f5 import ALT, MODEL

    from dot_bridge import dot_limits, model_health

    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    for model, accepted in [(MODEL, False), (ALT, True)]:
        model_health.observe(home, dot_limits.scope(home), model, accepted=accepted)
    b.asb.script = respond("ok")
    call(
        d,
        "spawn",
        name="team",
        assignments=[
            dict(name="auto", prompt="ok", context_window="default"),
            dict(name="pin", prompt="ok", model=ALT),
        ],
    )
    finish_batch(d, "team")
    batch = call(d, "result", name="team", turn=1, all=True, verbose=True)["settings"]
    with d.team.lock:
        stored = d.team._load(d.team._path("team"))["turns"][0]["settings"]["requested"]
    assert batch["requested"] == stored
    assert batch["selected_model"] == {"auto": ALT, "pin": ALT}
    assert batch["raw"]["auto"] == {"context_window": "default"}
    for member, reason in [("auto", "model_unavailable"), ("pin", "explicit")]:
        result = call(d, "result", name=member, turn=1, verbose=True)
        req = result["settings"]
        assert req["raw"] == ({"context_window": "default"} if member == "auto" else {"model": ALT})
        assert req["selected_model"] == ALT and req["selection_reason"] == reason and req["resolved_window"] > 0
        assert not result.get("fallback")


def test_invalid_worker_window_before_pool(tmp_path, capsys, services, monkeypatch):
    from dot_bridge import worker_plane

    monkeypatch.setattr(worker_plane, "WorkerPool", MagicMock(side_effect=AssertionError("unexpected pool creation")))
    code, err = invoke(tmp_path, capsys, "dot-worker", "probe", "--context-window", "1024")
    assert code and err["pre_admission"] and err["argument"] == "--context-window"
    assert err["expected"]["minimum"] == 56000 and err["rejected_value"] == 1024
    services[1].unary.assert_not_called()


def test_model_view_uses_worker_catalog_efforts(tmp_path):
    from dot_bridge.model_cli import worker_view

    discovery = {
        "models": [
            dict(
                id="m",
                supported_efforts=["high", "ultra"],
                default_effort="high",
                context_window=100000,
                max_context_window=200000,
            )
        ],
        "sources": {"asb": {"ok": True}, "wham": {"ok": True}},
    }
    result = worker_view(
        tmp_path,
        discovery,
        [dict(slug="m", supported_reasoning_levels=["low"], context_window=100000, max_context_window=200000)],
    )
    assert result["models"][0]["supported_efforts"] == ["high", "ultra"]
    assert result["models"][0]["worker"]["efforts"] == ["low"]
