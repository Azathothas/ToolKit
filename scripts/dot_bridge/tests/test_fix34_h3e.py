# SPDX-License-Identifier: 0BSD
import hashlib
import json
import os
from pathlib import Path

import pytest
from test_fix20_g2b import call
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services
from test_fix_f import finish_batch
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import cli, env_access, owned_compute
from dot_bridge.container_lock import ContainerLock
from dot_bridge.errors import AuthError


def put(home, path, value):
    target = home / ".dot_bridge" / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value))


@pytest.fixture
def compute(tmp_path, services, monkeypatch):
    home = tmp_path / "sample profile"
    account = tmp_path / "account"
    home.mkdir()
    monkeypatch.setattr(owned_compute, "compute_root", lambda *_: account)
    monkeypatch.setattr(env_access, "compute_root", lambda *_: account)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    return home, account, lambda offline=True: owned_compute.inventory(home, *services, offline=offline)


def test_foreign_draft(compute, monkeypatch):
    home, account, ls = compute
    lock = ContainerLock.compute(account, "foreign")
    lock.acquire(client="fixture", session="other", worker="other")
    monkeypatch.setattr(env_access.Environments, "_draft_entry", lambda *_: pytest.fail("foreign journal lookup"))
    rows = ls()["resources"]
    assert not any(r["kind"] == "draft" or r["name"].startswith("draft-") for r in rows)


@pytest.mark.parametrize("binding", ["name_only", "stale", "valid"])
def test_named_slot(compute, binding):
    home, _, ls = compute
    slot = ContainerLock(home)
    held = slot.acquire(
        client="fixture", session="owner", worker="job", generation=None if binding == "name_only" else "new"
    )
    name = hashlib.sha256(b"job").hexdigest()
    put(
        home,
        f"agents/{name}.json",
        dict(
            name="job",
            id="new",
            helpers=["job"],
            status="running",
            slot_owner="owner",
            slot_id=held.get("slot_id") if binding != "stale" else "previous",
        ),
    )
    row = next(r for r in ls()["resources"] if r["name"] == "profile")
    assert bool(row.get("action_tool")) == (binding == "valid")


@pytest.mark.parametrize(
    "owner,account_match,can_close", [("bound", True, True), ("stale", True, False), ("bound", False, False)]
)
def test_account_worker_reservation(compute, owner, account_match, can_close):
    home, account, ls = compute
    key = "b" * 64
    ContainerLock.compute(account).acquire(client="fixture", session="bound", worker=key)
    worker = dict(status="idle", compute_owner=owner, compute_account=account.name if account_match else "other")
    put(home, "workers/registry.json", dict(schema_version=1, workers={key: worker}))
    row = next(r for r in ls()["resources"] if r["name"] == "account")
    assert row["state"] == "held" and bool(row.get("action_argv")) == can_close


def test_config_provenance(compute, services):
    home, account, ls = compute
    put(
        home,
        "env/leases.json",
        {"env-" + "a" * 32: dict(mode="draft", state="running", account=account.name, environment_config_id="local")},
    )
    services[1].unary.return_value = {
        "data": {"values": [dict(id=i, name=i, is_owner=True, draft={"id": "unbound"}) for i in ("local", "other")]}
    }
    rows = ls(False)["resources"]
    assert [r["name"] for r in rows if r["kind"] == "configuration"] == ["local"]
    assert not any(r["kind"] == "draft" and r["name"] in ("local", "other") for r in rows)


@pytest.mark.parametrize("source,path", [("leases", "env/leases.json"), ("workers", "workers/registry.json")])
def test_slot_missing_source(compute, source, path):
    home, _, ls = compute
    put(home, path, "damaged")
    report = ls()
    row = next(r for r in report["resources"] if r["name"] == "account")
    assert row["state"] == "unverified" and source in row["reason"] and source in report["errors"]


def setup_pool(home):
    put(home, "dot-pools.json", [dict(id="pool1", members=["first", "second"])])


@pytest.mark.skipif(os.name != "nt", reason="Windows shells")
def test_windows_action(compute):
    home, _, ls = compute
    setup_pool(home)
    row = next(r for r in ls()["resources"] if r["kind"] == "gateway_pool")
    assert row["action_shell"] == "powershell" and "'" + str(home) + "'" in row["action"]
    assert '"' + str(home) + '"' in row["action_cmd"] and row["action_argv"][2] == str(home)


def test_selected_pool(compute):
    home, _, ls = compute
    setup_pool(home)
    put(home, "gateway-settings.json", {"dot_pool": "POOL1"})
    row = next(r for r in ls()["resources"] if r["kind"] == "gateway_pool")
    assert row["action_argv"][-3:] == ["gateway", "configure", "--no-dot-pool"]


def test_thread_mismatch(compute, services):
    home, _, ls = compute
    put(
        home,
        "workers/registry.json",
        dict(schema_version=1, workers={"a" * 64: dict(thread_id="before", status="idle", strategy="fork")}),
    )
    services[1].unary.return_value = {"data": {"values": []}}
    services[1].read_thread.return_value = {"thread": {"id": "after"}}
    report = ls(False)
    assert report["status"] == "partial" and "worker " + "a" * 12 in report["errors"]
    affected = [r for r in report["resources"] if r["kind"] in ("fork", "worker")]
    assert len(affected) == 2 and all(
        r["remote_state"] == "unverified" and not r["action"] and not r["action_argv"] for r in affected
    )


def test_wham_outage(tmp_path, services, capsys):
    from conftest import write_auth_json

    from dot_bridge import agent_spec, dot_limits, model_health

    write_auth_json(tmp_path)
    key = dot_limits.scope(tmp_path)
    model_health.observe(tmp_path, key, agent_spec.DEFAULT_MODEL, accepted=False)
    model_health.observe(tmp_path, key, "asb-only", accepted=True)
    backend, asb = services
    backend.get_wham_models.side_effect = AuthError("unavailable")
    asb.list_models.return_value = {"models": [{"model": "asb-only", "id": "asb-only"}]}
    code, view = invoke(tmp_path, capsys, "models", "--workers")
    assert code == 0 and view["worker_catalog_source"] == "unavailable"
    (row,) = view["models"]
    assert row["id"] == "asb-only" and row["worker"] is None and row["worker_status"] == "unknown"
    assert not view["defaults"].get("accepted_alternative")


def test_legacy_requested(dispatcher):
    d, b = dispatcher
    b.asb.script = respond("ok")
    call(d, "spawn", name="job", prompt="work", context_window="default")
    finish_batch(d, "job")
    result = call(d, "result", name="job", verbose=True)["settings"]
    with d.team.lock:
        stored = d.team._load(d.team._path("job"))["turns"][0]["settings"]["requested"]
    assert result["requested"] == stored and result["raw"] == {"context_window": "default"}
    assert (
        result["selected_model"]
        and result["selected_effort"]
        and result["resolved_window"]
        and result["selection_reason"]
    )


def test_help_short_circuit(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["use", "dots", "--help", "--port"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--signed-in" in out and "--haiku-model" not in out


def test_scoped_login(tmp_path, services, capsys):
    from dot_bridge.post_install import sign_in_step

    services[0].get_wham_models.side_effect = services[1].list_models.side_effect = AuthError("signed out")
    code, data = invoke(tmp_path, capsys, "models")
    assert code and str(tmp_path) in data["next_command"] and data["next_command"] == sign_in_step(tmp_path).command
    assert cli.main(["--codex-home", str(tmp_path), "models"])
    assert str(tmp_path) in capsys.readouterr().err.splitlines()[0]


@pytest.mark.parametrize(
    "args,kind,shown",
    [
        (["models", "--typo", "value"], "unknown option", "--typo"),
        (["version", "surplus"], "extra positional argument", "surplus"),
        (["version", "two words"], "extra positional argument", "[redacted]"),
    ],
)
def test_extra_tokens(tmp_path, capsys, args, kind, shown):
    code, data = invoke(tmp_path, capsys, *args)
    assert code == 2 and data["code"] == "validation_error" and data["pre_admission"]
    assert data["rejected_value"] == shown and kind in data["error"].lower()


def test_external_draft_shows_ownership_without_a_stop_action(compute):
    from dot_bridge.compute_machine import table

    home, account, ls = compute
    handle = "env-" + "a" * 32
    put(home, "env/leases.json", {handle: dict(mode="draft", state="running", account=account.name)})
    report = ls()
    for row in report["resources"]:
        if row.get("name") == handle:
            assert "stop" not in (row.get("action_argv") or ())
            assert not row.get("action_tool")
    assert f"{handle}: leased by another program, not managed here" in table(report)
    from dot_bridge.mcp_compute import _listing

    scoped = _listing(report, 0, verbose=False, http=True, owned={handle})
    assert scoped["resources"][0]["reason"] == "leased by another program, not managed here"
    assert "action_argv" not in scoped["resources"][0]
