# SPDX-License-Identifier: 0BSD
import json
import os
import subprocess
import threading
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix21_k1 import interrupted, orphan, terminal
from test_fix22_g3 import clients as clients
from test_fix22_g3 import exit_at, snapshot
from test_fix32_f5 import ALT, MODEL
from test_fix34_h3 import refuse_admission
from test_fix34_h3b import invoke
from test_fix34_h3b import services as services
from test_fix34_h3e import compute as compute
from test_fix34_h3e import put
from test_fix_f import finish_batch, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_w3_c import managed as managed

from dot_bridge import agents, cli, doc_spec, dot_limits, model_health, owned_compute
from dot_bridge.errors import AuthError
from dot_bridge.worker_plane import settings_mismatch


@pytest.mark.parametrize("queued", [False, True])
def test_literal_retry(dispatcher, monkeypatch, queued):
    from test_fix21_k1 import SEND, SPAWN

    monkeypatch.setitem(SEND if queued else SPAWN, "force", True)
    d, b = dispatcher
    initial, _, req = interrupted(dispatcher, monkeypatch, queued=queued)
    if queued:
        b.asb.listed_turns[req["thread"]] = [terminal(req["turn"])]
    else:
        orphan(d, initial)
    call(d, "adopt", name="team")
    wait_ready(d, ["team"], n=2 if queued else 1)
    page = call(d, "result", name="team", turn=2 if queued else 1)
    step = page["next_call"]
    retry = call(d, step["tool"].partition("_")[2], **step["arguments"])
    assert step["arguments"]["force"] is True
    assert retry["turn"] == (3 if queued else 2)


def test_attachment_retry_needs_input(dispatcher, monkeypatch):
    from test_fix21_k1 import SPAWN

    monkeypatch.setitem(SPAWN, "files", [dict(path="notes", content="private attachment body")])
    d, _ = dispatcher
    initial, _, _ = interrupted(dispatcher, monkeypatch)
    assert "private attachment body" not in json.dumps(initial["original_calls"])
    orphan(d, initial)
    call(d, "adopt", name="team")
    page = call(d, "result", name="team", turn=1)
    assert not page.get("next_call") and page["next_call_template"]["required"] == ["files"]
    assert "private attachment body" not in json.dumps(page["next_call_template"])


@pytest.mark.parametrize("known", [True, False])
def test_later_receipts(dispatcher, tmp_path, known):
    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    if known:
        for model, ok in [(MODEL, False), (ALT, True)]:
            model_health.observe(home, dot_limits.scope(home), model, accepted=ok)
    else:
        refuse_admission(b.asb)
    b.asb.script = respond("=== FILE: answer.txt ===\ncomplete\n=== END FILE ===")
    call(d, "spawn", name="job", prompt="one")
    first = wait_ready(d, ["job"])[0]["settings"]
    assert first["default_substituted_from"] == MODEL and first["reason"] == "model_unavailable"
    call(d, "send", name="job", message="two")
    finish_batch(d, "job", 2)
    second = wait_ready(d, ["job"], include_text=False)[0]
    assert second["turn"] == 2
    for page in [
        second,
        call(d, "list")["agents"][0],
        call(d, "list", compact=True)["agents"][0],
        call(d, "wait", names=["job"], timeout=0)["agents"][0],
        call(d, "result", name="job", turn=2),
        call(d, "result", name="job", turn=2, save_to="saved"),
        call(d, "result", name="job", turn=2, extract_files=True),
    ]:
        for k in ("default_substituted_from", "default_substituted_to", "reason"):
            assert page["settings"][k] == first[k]


@pytest.mark.parametrize("collecting", [False, True])
def test_adopter_reads(clients, managed, monkeypatch, collecting):
    owner, peer = clients(), clients()
    managed.asb.script = respond("ok")
    call(owner, "spawn", name="job", prompt="work")
    wait_ready(owner, ["job"])
    row = snapshot(owner)
    exit_at(owner, row)
    gate = threading.Event()
    resume = peer.team._recover_snapshot

    def hold(original):
        assert gate.wait(10)
        return resume(original)

    monkeypatch.setattr(peer.team, "_recover_snapshot", hold)
    try:
        call(peer, "adopt", name="job")
        if collecting:
            transfer = dict(name="job", turn=1, collector="fixture", files_done=0, files_total=1, paths=["report.txt"])
            monkeypatch.setattr(peer.team, "_transfer_progress", lambda *a, **k: [transfer])
        for compact in (False, True):
            listing = call(peer, "list", name="job", compact=compact)["agents"][0]
            assert listing["status"] == "recovering" and listing["next_call"]["tool"] == "worker_wait"
            if collecting:
                assert listing["transfer_call"]["tool"] == "worker_result" and listing["files_to_rescue"] == [transfer]
        for options in (dict(snapshot=True), {}, dict(save_to="saved")):
            page = tool(peer, "result", name="job", turn=1, **options)["structuredContent"]
            assert page["status"] == "recovering" and page["error_code"] == "recovering"
            assert page["next_call"]["tool"] == "worker_wait"
            assert page["next_call"]["arguments"]["expected_generation_id"] == row["id"]
    finally:
        gate.set()


def test_default_before_admission(dispatcher, tmp_path, monkeypatch):
    d, b = dispatcher
    home = tmp_path / "home"
    write_auth_json(home)
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    b.asb.script = respond("ok")
    clock = Mock(return_value=1700000000)
    monkeypatch.setattr(model_health, "time", Mock(time=clock))
    for model, ok in [(MODEL, False), (ALT, True)]:
        model_health.observe(home, dot_limits.scope(home), model, accepted=ok)
    clock.return_value += model_health.TTL_S + 1
    defaults = call(d, "capabilities", refresh=True)["defaults"]
    assert defaults["effective_model"] == ALT and defaults["effective_reason"] == "model_unavailable"
    page = call(d, "spawn", name="job", prompt="work")
    assert page["settings"]["default_substituted_to"] == ALT
    assert page["effective_model"] == ALT and page["effective_reason"] == "model_unavailable"
    finish_batch(d, "job")
    assert b.asb.added[-1]["model"] == ALT
    clock.return_value += defaults["reprobe_after_s"] + 1
    assert call(d, "capabilities")["defaults"]["effective_model"] == MODEL
    probe = call(d, "spawn", name="reprobe", prompt="work")
    assert probe["effective_model"] == MODEL and probe["effective_reason"] == "configured_default"
    finish_batch(d, "reprobe")
    assert b.asb.added[-1]["model"] == MODEL
    model_health.observe(home, dot_limits.scope(home), MODEL, accepted=False)
    assert call(d, "capabilities")["defaults"]["effective_model"] == ALT
    model_health.observe(home, dot_limits.scope(home), MODEL, accepted=True)
    assert call(d, "capabilities")["defaults"]["effective_model"] == MODEL


def test_settings_paths(dispatcher):
    d, b = dispatcher
    paths = call(d, "capabilities")["settings_paths"]
    b.asb.script = respond("done")
    page = call(d, "spawn", name="pair", assignments=[dict(name=n, prompt="ok") for n in ("one", "two")])
    assert paths["spawn"]["batch_requested"] == "helper_settings[<name>]"
    assert page["helper_settings"]["one"]["model"] and paths["spawn"]["confirmed"] is None
    ready = wait_ready(d, ["pair"], all=True, verbose=True)
    assert paths["wait"]["verbose_requested"] == "ready[].settings.requested" and ready[0]["settings"]["requested"]
    call(d, "spawn", name="compact", prompt="done")
    compact = wait_ready(d, ["compact"])[0]
    assert paths["wait"]["requested"] == "ready[].requested" and compact["requested"]
    assert paths["wait"]["batch_confirmed"] == "ready[].assignments[].confirmed"
    assert all(part["confirmed"] for part in ready[0]["assignments"] if part["status"] == "completed")
    finish_batch(d, "pair")
    page = call(d, "result", name="one", verbose=True)
    assert paths["member_result"]["verbose_confirmed"] == "settings.confirmed[<name>]"
    assert page["settings"]["confirmed"]["one"] and page["settings"]["requested"]["model"]
    assert page["confirmed"] and paths["member_result"]["compact_confirmed"] == "confirmed"


@pytest.mark.parametrize("status", ["failed", "refused", "interrupted"])
def test_no_unconfirmed_mismatch(status):
    c = dict(status=status, context_window=258400, effort="low", model_accepted=False)
    assert not settings_mismatch(dict(context_window=872000, effort="high"), c)
    assert agents._compact_one(c) == "unconfirmed"


def test_failed_turn_keeps_direct_evidence():
    c = dict(
        status="failed",
        effort="low",
        effort_evidence="configuration_update",
        context_window=258400,
        context_window_evidence="previous_turn",
        model_accepted=False,
    )
    assert settings_mismatch(dict(effort="high", context_window=872000), c) == {
        "effort": {"requested": "high", "confirmed": "low"}
    }


def test_short_windows(dispatcher):
    d, b = dispatcher
    b.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    caps = call(d, "capabilities", refresh=True)
    windows = caps["model_windows"]
    row = dict(zip(caps["window_columns"], windows.get(MODEL, windows.get("*")), strict=True))
    assert caps["defaults"]["context_window"]["omit"] == "max"
    assert row["estimated_effective_at_max"] == 828400 and row["estimated_explicit_default"] == 258400


def test_short_cli_windows(tmp_path, services, capsys):
    services[0].get_wham_models.return_value = {"models": CATALOG}
    services[1].list_models.return_value = {}
    assert cli.main(["--codex-home", str(tmp_path), "models", "--workers"]) == 0
    output = capsys.readouterr().out
    assert "omitted / explicit default" in output
    assert any(MODEL in line and "828400/258400" in line for line in output.splitlines())


@pytest.mark.parametrize(
    "args,expected",
    [(["--version", "status"], "Use --version without a command."), (["status", "--co", "x"], "ambiguous option")],
)
def test_parser(capsys, args, expected):
    with pytest.raises(SystemExit):
        cli.main(args)
    assert expected in capsys.readouterr().err


@pytest.mark.skipif(os.name != "nt", reason="Windows shell")
def test_powershell_quotes():
    value = "home \u2018curly\u2019"
    command = owned_compute._display_command(["Write-Output", value])["action"]
    command = "[Console]::OutputEncoding=[Text.Encoding]::GetEncoding(437); " + command
    command += " | ForEach-Object { ([int[]][char[]]$_) -join ',' }"
    raw = subprocess.check_output(["pwsh", "-NoProfile", "-Command", command], encoding="ascii")
    assert [int(point) for point in raw.strip().split(",")] == list(map(ord, value))


@pytest.mark.parametrize("installed", [False, True])
def test_signin_hint(tmp_path, services, capsys, installed, monkeypatch):
    import shlex
    from dot_bridge import runtime_env

    monkeypatch.delenv("MSYSTEM", raising=False)
    binary = str(tmp_path / "private client") if installed else None
    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: binary)
    services[0].get_wham_models.side_effect = services[1].list_models.side_effect = AuthError("signed out")
    _, page = invoke(tmp_path, capsys, "models")
    if os.name == "nt":
        assert page["next_command_shell"] == "powershell"
        command = page["next_command_sh"]
    else:
        assert page["next_command_shell"] == "sh"
        command = page["next_command"]
    expected = (
        [f"CODEX_HOME={tmp_path}", binary, "login"]
        if installed
        else ["dot_bridge", "--codex-home", str(tmp_path), "post-install"]
    )
    assert shlex.split(command) == expected


@pytest.mark.parametrize("duplicates", [False, True])
def test_selected_name(compute, services, monkeypatch, duplicates):
    _, _, listing = compute
    monkeypatch.setattr(owned_compute, "read_selection", lambda _: "sample")
    configs = [dict(id=i, name="sample", is_owner=True) for i in ("one", "two")[: 2 if duplicates else 1]]
    services[1].unary.return_value = {"data": {"values": configs}}
    rows = [r for r in listing(False)["resources"] if r["kind"] == "configuration"]
    assert [r["selected"] for r in rows] == ([] if duplicates else [True])


@pytest.mark.parametrize("fields", [dict(mode="draft"), dict(mode="fork", account="other")])
def test_standalone_slot(compute, fields):
    home, _, listing = compute
    put(home, "env/leases.json", {"env-" + "a" * 32: dict(fields, state="running")})
    slot = next(r for r in listing()["resources"] if r["name"] == "account")
    assert slot["state"] == "held" and not slot.get("action")


def test_listing_headroom():
    for mode, listing in doc_spec.listings():
        if "/workers" in mode:
            limit = 8022 if mode.startswith("stdio/") else 8040
            assert len(json.dumps({"tools": listing}).encode()) <= limit, mode
