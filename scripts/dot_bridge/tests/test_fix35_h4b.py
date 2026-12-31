# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix32_f5 import ALT, MODEL
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services
from test_fix34_h3e import compute as compute
from test_fix34_h3e import put
from test_fix_f import finish_batch, tool
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import cli, dot_limits, model_health, owned_compute
from dot_bridge.analytics import AnalyticsLedger


@pytest.mark.parametrize("preview", [False, True])
def test_unknown_default(tmp_path, services, capsys, preview):
    services[0].get_wham_models.return_value = {"models": CATALOG}
    services[1].list_models.return_value = {}
    args = ["models", "defaults", "--model", "cli2-no-model", "--effort", "low"]
    code, result = invoke(tmp_path, capsys, *args, *(["--dry-run"] if preview else []))
    assert code and MODEL in result["error"] and ALT in result["error"]
    assert not (tmp_path / "config.toml").exists()


def test_hidden_default_is_accepted_with_a_warning(tmp_path, services, capsys):
    """A hidden catalogued model is a valid choice (the gateway accepts it); say it is hidden instead of refusing."""
    hidden = dict(CATALOG[0], slug="gpt-hidden-test", visibility="hide")
    services[0].get_wham_models.return_value = {"models": [*CATALOG, hidden]}
    services[1].list_models.return_value = {}
    code, result = invoke(tmp_path, capsys, "models", "defaults", "--model", "gpt-hidden-test", "--dry-run")
    assert code == 0, result
    assert result["catalog"]["status"] == "hidden" and result["status"] == "warning"
    assert any("hidden" in w for w in result.get("warnings", []))


@pytest.mark.parametrize("status", ["unverified", "refused", "accepted"])
def test_default_observation(tmp_path, services, capsys, status):
    write_auth_json(tmp_path)
    services[0].get_wham_models.return_value = {"models": CATALOG}
    services[1].list_models.return_value = {}
    if status != "unverified":
        model_health.observe(tmp_path, dot_limits.scope(tmp_path), MODEL, accepted=status == "accepted")
    code, result = invoke(tmp_path, capsys, "models", "defaults", "--model", MODEL, "--dry-run")
    assert code == 0 and result["observation"]["status"] == status
    assert bool(result.get("warnings")) == (status != "accepted")
    assert (result["observation"]["age_s"] is None) == (status == "unverified")


def test_alias_and_expired_observation(tmp_path, services, capsys, monkeypatch):
    from dot_bridge.model_health import TTL_S

    write_auth_json(tmp_path)
    clock = Mock(return_value=1700000000)
    monkeypatch.setattr(model_health, "time", Mock(time=clock))
    model_health.observe(tmp_path, dot_limits.scope(tmp_path), MODEL, accepted=False)
    clock.return_value += TTL_S + 1
    put(tmp_path, "model-aliases.json", {"friendly*": {"model": MODEL}})
    services[0].get_wham_models.return_value = {"models": CATALOG}
    services[1].list_models.return_value = {}
    code, result = invoke(tmp_path, capsys, "models", "defaults", "--model", "friendly-one", "--dry-run")
    assert code == 0 and result["catalog"]["resolved_model"] == MODEL and result["status"] == "warning"
    assert result["observation"]["age_s"] == TTL_S + 1 and result["observation"]["status"] == "unverified"


def test_catalog_unavailable_preserves_profile(tmp_path, services, capsys):
    from dot_bridge.post_install import sign_in_step
    from dot_bridge.errors import AuthError

    config = tmp_path / "config.toml"
    config.write_bytes(b"# existing settings\n")
    original = config.read_bytes()
    services[0].get_wham_models.side_effect = services[1].list_models.side_effect = AuthError("signed out")
    code, result = invoke(tmp_path, capsys, "models", "defaults", "--model", "missing")
    assert code and sign_in_step(tmp_path).command in result["error"] and config.read_bytes() == original


def test_probe_standard(tmp_path, services, capsys, monkeypatch):
    from dot_bridge import worker_plane

    pool = Mock()
    monkeypatch.setattr(worker_plane, "WorkerPool", Mock(return_value=pool))
    fake = Mock(return_value={"ok": True})
    monkeypatch.setattr(worker_plane, "workers_command", fake)
    code, _ = invoke(tmp_path, capsys, "dot-worker", "probe", "--model", MODEL, "--context-window", "default")
    assert code == 0 and fake.call_args.kwargs["context_window"] is None


@pytest.mark.parametrize("extra", [[], ["--model", "uncatalogued-model"]])
def test_plain_probe_keeps_its_released_behaviour(tmp_path, services, capsys, monkeypatch, extra):
    """Without --context-window, probe sends no window and does not validate model or effort (as in 0.1.10)."""
    from dot_bridge import worker_plane

    monkeypatch.setattr(worker_plane, "WorkerPool", Mock(return_value=Mock()))
    fake = Mock(return_value={"ok": True})
    monkeypatch.setattr(worker_plane, "workers_command", fake)
    code, _ = invoke(tmp_path, capsys, "dot-worker", "probe", *extra)
    assert code == 0 and fake.call_args.kwargs["context_window"] is None


@pytest.mark.parametrize("args", [["serve"], ["gateway", "configure"]])
def test_gateway_standard_parser(args):
    parsed = cli._build_parser().parse_args([*args, "--default-context-window", "default"])
    assert parsed.default_context_window == "default"


def test_gateway_standard_catalog():
    from dot_bridge.catalog import codex_models

    row = dict(slug=MODEL, context_window=272000, max_context_window=872000)
    assert codex_models([row], worker=True, window="default")[0]["context_window"] == 272000


def test_gateway_standard_submission(tmp_path):
    from provider_harness import Harness

    from dot_bridge.gateway import gateway_settings, serve_argv

    settings, _ = gateway_settings("worker", 18426, default_context_window="default", environ={})
    args = serve_argv(settings, tmp_path)
    assert args[args.index("--default-context-window") + 1] == "default"
    h = Harness(tmp_path, default_context_window=settings.default_context_window)
    h.bundle.backend.get_wham_models.return_value = {"models": CATALOG}
    try:
        response = h.post("/v1/responses", {"model": MODEL, "input": "ok"})
        assert response.status_code == 200
        assert h.asb.forks[-1]["config"]["model_context_window"] == 272000
    finally:
        h.stop()


def test_offline_coverage(compute):
    _, _, listing = compute
    result = listing()
    assert result["status"] == "partial" and result["coverage"]["requested"] == "offline"
    assert "configuration" in result["coverage"]["skipped_resource_classes"]


def test_pool_listing(tmp_path, capsys):
    put(tmp_path, "dot-pools.json", [dict(id="fleet", members=["first", "second"])])
    put(tmp_path, "gateway-settings.json", dict(dot_pool="fleet"))
    code, result = invoke(tmp_path, capsys, "pool", "list", "--json")
    assert code == 0 and result["pools"] == [dict(name="fleet", member_count=2, selected=True)]


def test_configuration_listing(compute, services, capsys, monkeypatch):
    home, _, _ = compute
    monkeypatch.setattr(owned_compute, "read_selection", lambda _: "blue")
    services[1].unary.return_value = {
        "data": {"values": [dict(id=n, name=n, is_owner=True) for n in ("blue", "other")]}
    }
    code, result = invoke(home, capsys, "configuration", "list", "--json")
    assert code == 0 and result["status"] == "complete"
    assert [(r["name"], r["linked"], r["selected"]) for r in result["configurations"]] == [
        ("blue", True, True),
        ("other", False, False),
    ]


@pytest.mark.parametrize("name", ["pool", "configuration"])
def test_missing_verb_names_listing(tmp_path, capsys, name):
    code, result = invoke(tmp_path, capsys, name)
    assert code == 2 and f"{name} list" in result["error"]


def test_model_cost_observations(tmp_path, services, capsys):
    services[0].get_wham_models.return_value = {"models": CATALOG}
    services[1].list_models.return_value = {}
    ledger = AnalyticsLedger(tmp_path)
    for route, inp, out, estimated in [
        ("none", 10, 0, False),
        ("none", 20, 7, False),
        ("managed", 40, 8, False),
        ("none", 800, 800, True),
    ]:
        ledger.record_turn(
            profile="fixture",
            plane="dot_worker",
            status="completed",
            model=MODEL,
            environment=route,
            usage=dict(input_tokens=inp, output_tokens=out),
            estimated_tokens=estimated,
        )
    # Aggregated batch totals, unknown output and estimated counters cannot become model samples.
    ledger.record_turn(
        profile="fixture",
        plane="dot_worker",
        model=MODEL,
        status="completed",
        usage=dict(input_tokens=999, output_tokens=999),
        member_usage=[
            dict(
                model=MODEL,
                model_source="confirmed",
                status="completed",
                route="dot_worker_shared",
                usage=dict(input_tokens=13, output_tokens=6),
            ),
            dict(model=ALT, status="failed", usage_partial=True, usage={}),
        ],
    )
    ledger.record_turn(
        profile="fixture", plane="dot_worker", model=MODEL, status="completed", usage=dict(input_tokens=888)
    )
    _, result = invoke(tmp_path, capsys, "models", "--workers")
    observations = next(r for r in result["models"] if r["id"] == MODEL)["token_observations"]
    values = {r["environment"]: r for r in observations}
    assert values["none"]["input_tokens"] == [10, 20] and values["none"]["output_tokens"] == [0, 7]
    assert values["none"]["samples"] == 2 and values["managed"]["samples"] == 1
    assert values["none"]["route"] == values["managed"]["route"] == "dot_worker"
    assert values["unspecified"] == dict(
        route="dot_worker_shared", environment="unspecified", samples=1, input_tokens=[13, 13], output_tokens=[6, 6]
    )
    assert result["cost"]["quote"]["amount"] is None and result["cost"]["debit"]["amount"] is None
    assert cli.main(["--codex-home", str(tmp_path), "models", "--workers"]) == 0
    assert "10-20" in capsys.readouterr().out


@pytest.mark.parametrize("batch", [False, True])
def test_explicit_spawn_warning(dispatcher, tmp_path, batch, monkeypatch):
    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    model_health.observe(home, dot_limits.scope(home), MODEL, accepted=False)
    model_health.observe(home, dot_limits.scope(home), ALT, accepted=True)
    b.asb.script = respond("ok")
    args = dict(name="job", model=MODEL, prompt="run", request_key="once")
    if batch:
        args["assignments"] = [dict(name="a", prompt="run"), dict(name="b", model=ALT, prompt="run")]
    refusal = tool(d, "spawn", **args)
    assert refusal["isError"] and ALT in refusal["structuredContent"]["error"]
    now = model_health.time.time()
    monkeypatch.setattr(model_health, "time", Mock(time=lambda: now + 61))
    reply = tool(d, "spawn", **args)
    finish_batch(d, "job")
    for receipt in (reply, tool(d, "spawn", **args)):
        obs = receipt["structuredContent"]["model_refusals"][0]
        assert obs["model"] == MODEL and obs["accepted_alternative"] == ALT and obs["age_s"] >= 0
        first = receipt["content"][0]["text"].splitlines()[0]
        assert MODEL in first and ALT in first and "ago" in first


@pytest.mark.parametrize("offline", [True, None])
def test_section_ages(dispatcher, monkeypatch, offline):
    from dot_bridge import capability_cache

    d, b = dispatcher
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    monkeypatch.setattr(d.team._models, "rows", lambda *_: (CATALOG, "live_stale"))
    monkeypatch.setattr(d.team._models, "cache_age", lambda *_: 425)
    monkeypatch.setattr(
        capability_cache,
        "capability_snapshot",
        lambda *_a, **_kw: dict(
            cache=dict(age_s=0, refreshing=False),
            quota=dict(allowed=True),
            fork_sources=1,
            cloud_configs=dict(managed=True, offline=offline),
        ),
    )
    receipt = call(d, "capabilities", refresh=True)
    assert receipt["status"] == ("stale" if offline else "partial")
    result = receipt["freshness"]
    assert result["model_catalog"]["age_s"] == 425 and result["model_catalog"]["retry_after_s"] > 0
    assert result["capability_cache"] == dict(age_s=0, decision="use_cached")
    assert result["cloud_offline"]["decision"] == ("use_cached" if offline else "retry_after")
    assert result["cloud_managed"]["decision"] == "use_cached"
