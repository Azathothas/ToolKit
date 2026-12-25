# SPDX-License-Identifier: 0BSD
"""The default worker model: an operator's choice and a refusal by the account (issue 185)."""

import tomllib
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from provider_harness import CATALOG
from test_fix20_g2b import call
from test_fix32_f5 import ALT, ERROR, MODEL
from test_fix_f import finish_batch, server, tool
from test_qa_blind_fixes import make_bundle
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import FakeAsb, done, notif

from dot_bridge import cli, dot_limits, hosts, install_mcp, model_health
from dot_bridge.cli import main

SAME_CLASS = "gpt-6.2-astra"
# Another class stands first, as in a catalog in service order.
ROWS = [*CATALOG, dict(CATALOG[0], slug=SAME_CLASS)]


def account(d, bundle, home, *refused, before=()):
    """A service that accepts the message and then ends the turn of each refused model."""
    write_auth_json(home)
    bundle.backend.get_wham_models = Mock(return_value={"models": ROWS})
    states = []

    def run(thread, turn, text):
        states.append(turn)
        if bundle.asb.added[-1]["model"] in refused:
            events = [make(thread, turn) for make in before]
            return [*events, notif("error", threadId=thread, turnId=turn, willRetry=False, error=ERROR)]
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="ok"), done(thread, turn)]

    bundle.asb.script = run
    return lambda: [turn["model"] for turn in bundle.asb.added]


def test_refused_default_moves_on_once_and_the_account_remembers(dispatcher, tmp_path, monkeypatch):
    d, bundle = dispatcher
    home = tmp_path / "home"
    models = account(d, bundle, home, MODEL)
    clock = Mock(return_value=1800000000)
    monkeypatch.setattr(model_health, "time", Mock(time=clock))
    call(d, "spawn", name="first", prompt="work")
    finish_batch(d, "first")
    result = call(d, "result", name="first", turn=1)
    assert result["status"] == "completed" and result["text"] == "ok"
    assert (result["requested_model"], result["effective_model"]) == (MODEL, SAME_CLASS)
    assert models() == [MODEL, SAME_CLASS]
    # Two different messages: the second went out only after the service had closed the first turn.
    assert len({turn["client_user_message_id"] for turn in bundle.asb.added}) == 2
    row = d.team._load(d.team._path("first"))
    rejected = row["turns"][0]["submission_evidence"]["first"]["rejected_models"]
    assert rejected[MODEL]["turn_id"] == bundle.asb.added[0]["turn"]

    second = call(d, "spawn", name="second", prompt="work")
    assert (second["requested_model"], second["effective_model"]) == (MODEL, SAME_CLASS)
    finish_batch(d, "second")
    assert models() == [MODEL, SAME_CLASS, SAME_CLASS]
    clock.return_value += model_health.DEFAULT_REPROBE_S
    call(d, "spawn", name="later", prompt="work")
    finish_batch(d, "later")
    assert models()[3:] == [MODEL, SAME_CLASS]


def test_each_member_and_a_follow_up_move_on(dispatcher, tmp_path):
    d, bundle = dispatcher
    models = account(d, bundle, tmp_path / "home")
    call(d, "spawn", name="team", assignments=[dict(name=n, prompt=n) for n in ("one", "two")])
    finish_batch(d, "team")
    assert models() == [MODEL, MODEL]
    models = account(d, bundle, tmp_path / "home", MODEL)
    call(d, "send", name="one", message="again")
    finish_batch(d, "team", 2)
    page = call(d, "result", name="one", turn=2)
    assert page["status"] == "completed" and page["effective_model"] == SAME_CLASS
    assert models() == [MODEL, MODEL, MODEL, SAME_CLASS]
    assert "requested_model" not in call(d, "result", name="two", turn=1)


@pytest.mark.parametrize(
    "before",
    [
        lambda t, u: notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="started"),
        lambda t, u: notif("itemStarted", threadId=t, turnId=u, item={"commandExecution": {"id": "x"}}),
        lambda t, u: notif(
            "threadTokenUsageUpdated",
            threadId=t,
            turnId=u,
            tokenUsage={"last": {"inputTokens": "9", "totalTokens": "9"}, "total": {"totalTokens": "9"}},
        ),
    ],
    ids=["text", "command", "usage"],
)
def test_a_turn_with_any_work_is_never_submitted_again(dispatcher, tmp_path, before):
    d, bundle = dispatcher
    models = account(d, bundle, tmp_path / "home", MODEL, before=[before])
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    result = tool(d, "result", name="job", turn=1)["structuredContent"]
    assert models() == [MODEL] and result["error_code"] == "model_unavailable"


@pytest.mark.parametrize("source", ["call", "option", "environment"])
def test_a_named_model_is_never_replaced(tmp_path, monkeypatch, source):
    if source == "environment":
        monkeypatch.setenv("DOT_BRIDGE_DEFAULT_MODEL", MODEL)
    bundle = make_bundle(FakeAsb())
    d = server(tmp_path, bundle)
    try:
        if source == "option":
            d.team.default_model = MODEL
        models = account(d, bundle, d.team.root.parent.parent, MODEL)
        named = {"model": MODEL} if source == "call" else {}
        for name in ("one", "two"):  # The second call runs with a remembered refusal.
            page = call(d, "spawn", name=name, prompt="work", **named)
            assert page["model"] == MODEL
            finish_batch(d, name)
            assert tool(d, "result", name=name, turn=1)["structuredContent"]["error_code"] == "model_unavailable"
        assert models() == [MODEL, MODEL]
        if source != "call":
            defaults = call(d, "capabilities")["defaults"]
            assert defaults["model"] == defaults["effective_model"] == MODEL
    finally:
        d.close()


def test_the_configured_default_is_used_and_a_call_overrides_it(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_DEFAULT_MODEL", ALT)
    bundle = make_bundle(FakeAsb())
    d = server(tmp_path, bundle)
    try:
        models = account(d, bundle, d.team.root.parent.parent)
        first = call(d, "spawn", name="plain", prompt="work")
        assert first["effective_model"] == ALT and "requested_model" not in first
        call(d, "spawn", name="named", prompt="work", model=SAME_CLASS)
        mixed = [dict(name="own", prompt="x", model=SAME_CLASS), dict(name="inherits", prompt="y")]
        call(d, "spawn", name="team", assignments=mixed)
        for name in ("plain", "named", "team"):
            finish_batch(d, name)
        assert sorted(models()) == sorted([ALT, SAME_CLASS, SAME_CLASS, ALT])
    finally:
        d.close()


def test_the_option_reaches_the_server(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setenv("DOT_BRIDGE_DEFAULT_MODEL", ALT)
    monkeypatch.setattr(cli, "run_stdio_server", lambda d: seen.append(d.team.default_model) or 0)
    for extra in ([], ["--default-model", SAME_CLASS]):
        assert main(["--codex-home", str(tmp_path), "mcp", "--disable-file-tools", *extra]) == 0
    assert seen == [ALT, SAME_CLASS]


def test_order_stays_in_the_class_of_the_default(tmp_path):
    write_auth_json(tmp_path)
    key = dot_limits.scope(tmp_path)
    model_health.observe(tmp_path, key, ALT, accepted=True)
    model_health.observe(tmp_path, key, MODEL, accepted=False)

    def choices():
        health = model_health.default_health(tmp_path, MODEL, ROWS, on_refusal=True)
        return health["effective_model"], model_health.alternatives(health, {}, MODEL)[0]

    # Capabilities never announce the other class while the same class is untried.
    assert choices() == (MODEL, [SAME_CLASS, ALT])
    model_health.observe(tmp_path, key, SAME_CLASS, accepted=True)
    assert choices() == (SAME_CLASS, [SAME_CLASS, ALT])
    model_health.observe(tmp_path, key, SAME_CLASS, accepted=False)
    assert choices() == (ALT, [ALT])


def test_the_saved_entries_hold_the_model(tmp_path, capsys):
    base = ["--codex-home", str(tmp_path), "install-mcp"]
    assert main([*base, "--default-model", SAME_CLASS, "--default-effort", "high", "--json"]) == 0
    capsys.readouterr()

    def entry():
        return tomllib.loads((tmp_path / "config.toml").read_text())["mcp_servers"]["dot_bridge"]

    saved = entry()
    assert saved["args"][-4:] == ["--default-effort", "high", "--default-model", SAME_CLASS]
    # An upgrade and a profile setup keep the choice.
    install_mcp.update_codex_config(tmp_path, preserve_settings=True, default_effort="low")
    kept = entry()["args"]
    assert kept[kept.index("--default-model") + 1] == SAME_CLASS and kept.count("--default-model") == 1
    install_mcp.update_codex_config(tmp_path, preserve_settings=True, default_model=ALT)
    kept = entry()["args"]
    assert kept[kept.index("--default-model") + 1] == ALT and kept.count("--default-model") == 1
    assert hosts.claude_entry(tmp_path, "agents", default_model=ALT)["args"][-2:] == ["--default-model", ALT]
    assert main([*base, "--default-model", "two words", "--json"]) != 0
    assert "--default-model" in "".join(capsys.readouterr())
