# SPDX-License-Identifier: 0BSD
"""The default worker model: an operator's choice and a refusal by the account (issue 185)."""

import json
import re
import threading
import time
import tomllib
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_w3_f as pool_cases
from conftest import write_auth_json
from provider_harness import WORKER_CATALOG as CATALOG
from test_fix20_g2b import call
from test_fix32_f5 import ALT, ERROR, MODEL
from test_fix_f import finish_batch, server, tool, wait_ready
from test_qa_blind_fixes import make_bundle
from test_round3_core import dispatcher as dispatcher
from test_w3_c import managed as managed
from test_worker_plane import FakeAsb, done, notif

from dot_bridge import agent_spec, cli, dot_limits, hosts, install_mcp, model_health
from dot_bridge.analytics import ModelCapabilityResolver
from dot_bridge.asb import DEFAULT_ASB_MODEL, AsbTurnDriver
from dot_bridge.cli import main
from dot_bridge.pool import DotPool, ProbeResult

base = pool_cases.base
config = pool_cases.config

SAME_CLASS = "gpt-6.3-astra"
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
            ended = dict(id=turn, status="TURN_STATUS_FAILED", error=ERROR)
            bundle.asb.listed_turns.setdefault(thread, []).insert(0, ended)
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
    saved, save = [], d.team._save
    monkeypatch.setattr(d.team, "_save", lambda row: (saved.append(json.dumps(row, default=str)), save(row))[1])
    call(d, "spawn", name="first", prompt="work")
    finish_batch(d, "first")
    # An owner exit between the two submissions leaves no trace of an admitted turn.
    evidence = [((json.loads(row).get("submissions") or {}).get("1") or {}).get("first", {}) for row in saved]
    between = [e for e in evidence if e.get("state") == "prepared" and e.get("rejected_models")]
    assert between and not any(e.get(k) for e in between for k in ("turn_id", "admitted_at", "client_message_id"))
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
        page = call(d, "spawn", name="one", prompt="work", **named)
        assert page["model"] == MODEL
        finish_batch(d, "one")
        assert tool(d, "result", name="one", turn=1)["structuredContent"]["error_code"] == "model_unavailable"
        refused = tool(d, "spawn", name="two", prompt="work", **named)
        assert refused["isError"] and refused["structuredContent"]["code"] == "model_unavailable"
        assert models() == [MODEL]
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
        defaults = call(d, "capabilities")["defaults"]
        assert defaults["model"] == defaults["effective_model"] == ALT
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


@pytest.mark.parametrize(("backend", "effort"), [("dots", "high"), ("codex", "high"), ("codex", "ultra")])
def test_serve_defaults_reach_http_spawn(tmp_path, monkeypatch, backend, effort):
    from test_fix_f import codex_bundle
    from test_r17_p3 import remote

    class Checked(BaseException):
        pass

    def check(dispatcher, config, *, listener):
        bundle = codex_bundle()
        dispatcher._client_factory = lambda _: bundle
        account(dispatcher, bundle, tmp_path)
        page = remote(dispatcher, "principal", "spawn", backend=backend, name="work", prompt="hello")
        assert (page.get("model"), page.get("effort")) == (ALT, effort), page
        raise Checked

    monkeypatch.setattr(cli, "create_http_server", check)
    with pytest.raises(Checked):
        main(
            [
                "--codex-home",
                str(tmp_path),
                "serve",
                "--default-model",
                ALT,
                "--default-effort",
                effort,
                "--allow-codex-credits",
                "--mcp-tool-set",
                "workers",
            ]
        )


def test_order_stays_in_the_class_of_the_default(tmp_path):
    write_auth_json(tmp_path)
    key = dot_limits.scope(tmp_path)
    model_health.observe(tmp_path, key, ALT, accepted=True)
    model_health.observe(tmp_path, key, MODEL, accepted=False)

    def choices():
        health = model_health.default_health(tmp_path, MODEL, ROWS, on_refusal=True)
        return health["effective_model"], model_health.alternatives(health, {}, MODEL)[0]

    # Capabilities name the model that a spawn takes, also while that model is untried.
    assert choices() == (SAME_CLASS, [SAME_CLASS, ALT])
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
    assert hosts.claude_entry(tmp_path, "workers", default_model=ALT)["args"][-2:] == ["--default-model", ALT]
    assert main([*base, "--default-model", "two words", "--json"]) != 0
    assert "--default-model" in "".join(capsys.readouterr())


def test_only_the_built_in_default_moves_on(dispatcher, tmp_path):
    d, bundle = dispatcher
    home = tmp_path / "home"
    models = account(d, bundle, home, MODEL, SAME_CLASS)
    for remembered in (False, True):
        key = dot_limits.scope(home)
        dot_limits._update(home, model_health.STORE, key, lambda row: {})
        if remembered:  # The call starts with the replacement.
            model_health.observe(home, key, MODEL, accepted=False)
        bundle.asb.added.clear()
        name = f"job-{remembered}".lower()
        call(d, "spawn", name=name, prompt="work")
        finish_batch(d, name)
        result = tool(d, "result", name=name, turn=1)["structuredContent"]
        assert models() == ([SAME_CLASS] if remembered else [MODEL, SAME_CLASS])
        assert result["error_code"] == "model_unavailable"


@pytest.mark.parametrize("read", ["first", "silence", "reattached"])
def test_a_refusal_after_lost_events_is_never_submitted_again(dispatcher, tmp_path, monkeypatch, read):
    d, bundle = dispatcher
    asb = bundle.asb
    models = account(d, bundle, tmp_path / "home", MODEL)
    answer = asb.script

    def lost(thread, turn, text):
        if len(asb.added) > 1:
            return answer(thread, turn, text)
        status = "TURN_STATUS_FAILED" if read == "first" else "TURN_STATUS_IN_PROGRESS"
        asb.listed_turns[thread] = [dict(id=turn, status=status, error=ERROR)]
        # The stream ends, or stays open and silent.
        return [None] if read == "reattached" else []

    asb.script = lost
    items = [{"commandExecution": {"id": "x", "command": "git push"}}]
    monkeypatch.setattr(asb, "list_items", lambda *a, **k: {"data": {"values": items}})
    monkeypatch.setattr(AsbTurnDriver, "_probe_interval", lambda self: 0.2)
    call(d, "spawn", name="job", prompt="work")
    if read != "first":
        end = time.monotonic() + 30
        while not (asb.added and asb.added[0]["thread"] in asb.listed_turns) and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.5)
        first = asb.added[0]
        if read == "silence":
            asb.listed_turns[first["thread"]][0]["status"] = "TURN_STATUS_FAILED"
        else:
            refusal = notif("error", threadId=first["thread"], turnId=first["turn"], willRetry=False, error=ERROR)
            asb.feed(first["thread"]).put(refusal)
    finish_batch(d, "job")
    assert models() == [MODEL]
    assert tool(d, "result", name="job", turn=1)["structuredContent"]["error_code"] == "model_unavailable"


@pytest.mark.parametrize("outcome", ["steered", "unconfirmed", "rejected"])
def test_a_steer_is_never_dropped_by_the_second_submission(dispatcher, tmp_path, outcome):
    d, bundle = dispatcher
    asb = bundle.asb
    models = account(d, bundle, tmp_path / "home", MODEL)
    answer, submit = asb.script, asb.add_user_message
    asb.script = lambda thread, turn, text: [] if len(asb.added) == 1 else answer(thread, turn, text)

    def add(thread, text, **fields):
        if fields.get("mode") != "steer":
            return submit(thread, text, **fields)
        if outcome == "unconfirmed":
            raise ConnectionError
        if outcome == "rejected":
            return {"admissionOutcome": "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_REJECTED"}
        return {
            "turn": {"id": asb.added[0]["turn"]},
            "admissionOutcome": "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STEERED",
        }

    asb.add_user_message = add
    call(d, "spawn", name="job", prompt="write the report")
    end = time.monotonic() + 10
    while not any(c.handle for group in d.team._controls.values() for c in group.values()):
        assert time.monotonic() < end
        time.sleep(0.02)
    call(d, "send", name="job", message="write it in French", steer=True)
    first = asb.added[0]
    refusal = notif("error", threadId=first["thread"], turnId=first["turn"], willRetry=False, error=ERROR)
    asb.feed(first["thread"]).put(refusal)
    finish_batch(d, "job")
    result = tool(d, "result", name="job", turn=1)["structuredContent"]
    if outcome == "rejected":  # The steer became the next message, so the fallback loses nothing.
        finish_batch(d, "job", 2)
        assert models() == [MODEL, SAME_CLASS, SAME_CLASS] and result["status"] == "completed"
        assert "write it in French" in asb.added[-1]["text"]
    else:
        assert models() == [MODEL] and result["error_code"] == "model_unavailable"


@pytest.mark.parametrize("outputs", [[], ["one"]], ids=["inputs", "outputs"])
@pytest.mark.parametrize("refused", ["before_upload", "during_upload", "after_upload"])
def test_a_managed_job_with_files_succeeds_after_the_fallback(tmp_path, managed, monkeypatch, refused, outputs):
    asb = managed.asb
    d = server(tmp_path, managed, result_root=tmp_path)
    uploading, answered = threading.Event(), threading.Event()
    unary = asb.unary

    def rpc(method, request=None, **kwargs):
        if method.endswith("/WriteFile") and refused == "during_upload":
            uploading.set()
            assert answered.wait(10)
        return unary(method, request, **kwargs)

    asb.unary = rpc

    def ready(thread):
        return any(path.endswith(".dot-bridge-inputs") for path in asb.files[asb.container_of[thread]])

    def events(thread, turn, text):
        first = asb.added[-1]["model"] == MODEL

        def run():
            end = time.monotonic() + 10
            if first and refused == "during_upload":
                uploading.wait(10)
            elif not first or refused == "after_upload":
                # The worker of the second turn waits for the marker, as its prompt says.
                while not ready(thread) and time.monotonic() < end:
                    time.sleep(0.02)
                time.sleep(0.2)
            if first:
                asb.listed_turns[thread] = [dict(id=turn, status="TURN_STATUS_FAILED", error=ERROR)]
                asb.feed(thread).put(notif("error", threadId=thread, turnId=turn, willRetry=False, error=ERROR))
                return
            asb.feed(thread).put(notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="ok"))
            asb.feed(thread).put(done(thread, turn))

        if not first:
            answered.set()
        threading.Thread(target=run, daemon=True).start()
        return []

    try:
        models = account(d, managed, d.team.root.parent.parent, MODEL)
        asb.script = events
        fields = dict(outputs=outputs, allow_writes=True) if outputs else {}
        files = [dict(path="one", content="one")]
        call(d, "spawn", name="job", prompt="work", environment="managed", files=files, **fields)
        page = wait_ready(d, ["job"])[0]
        assert page["status"] == "completed", page
        assert models() == [MODEL, SAME_CLASS]
        result = call(d, "result", name="job", turn=1)
        assert result["effective_model"] == SAME_CLASS and result["text"] == "ok"
        # One upload serves both turns.
        assert sum(m == "WriteFile" and r["path"].endswith("/one") for m, r in asb.unary_calls) == 1
    finally:
        answered.set()
        d.close()


def test_capabilities_name_the_model_that_a_spawn_takes(dispatcher, tmp_path, monkeypatch):
    d, bundle = dispatcher
    home = tmp_path / "home"
    models = account(d, bundle, home)
    clock = Mock(return_value=1800000000)
    monkeypatch.setattr(model_health, "time", Mock(time=clock))
    key = dot_limits.scope(home)
    model_health.observe(home, key, ALT, accepted=True)
    model_health.observe(home, key, MODEL, accepted=False)
    clock.return_value += 3700  # The refusal is no longer fresh, but it still selects the default.
    defaults = call(d, "capabilities", refresh=True)["defaults"]
    assert (defaults["effective_model"], defaults["effective_reason"]) == (SAME_CLASS, "model_unavailable")
    call(d, "spawn", name="job", prompt="work")
    finish_batch(d, "job")
    assert models() == [SAME_CLASS]


@pytest.mark.parametrize("target", ["claude-code", "claude-desktop"])
def test_the_option_reaches_the_other_clients(tmp_path, capsys, target):
    folder = "--claude-config-dir" if target == "claude-code" else "--claude-desktop-dir"
    command = ["--codex-home", str(tmp_path), "install-mcp", "--target", target, folder, str(tmp_path / "client")]
    assert main([*command, "--default-model", SAME_CLASS, "--dry-run", "--json"]) == 0
    entry = json.loads(capsys.readouterr().out)["results"][0]["entry"]
    assert entry["args"][-2:] == ["--default-model", SAME_CLASS]


def test_a_follow_up_with_files_succeeds_after_the_fallback(tmp_path, managed):
    d = server(tmp_path, managed, result_root=tmp_path)
    try:
        home = d.team.root.parent.parent
        account(d, managed, home)
        files = [dict(path="one", content="one")]
        call(d, "spawn", name="job", prompt="work", environment="managed", files=files)
        assert wait_ready(d, ["job"])[0]["status"] == "completed"
        models = account(d, managed, home, MODEL)
        call(d, "send", name="job", message="again", files=[dict(path="two", content="two")])
        page = wait_ready(d, ["job"])[0]
        assert page["status"] == "completed", page
        assert models() == [MODEL, MODEL, SAME_CLASS]
    finally:
        d.close()


def test_dot_workers_start_on_a_model_that_the_service_takes(config):
    """The service refuses gpt-6.3-astra for Dot workers. Codex credits keep their own default."""
    assert agent_spec.DEFAULT_MODEL == "gpt-6.2-astra"
    seen = []

    def probe(member, settings):
        seen.append(settings["model"])
        return ProbeResult("completed")

    # A pool member that failed once returns only after its canary passed.
    pool_cases.prior_canary_failure(config)
    pool = DotPool(replace(config, probe=True, members=config.members[:1]), probe=probe)
    assert pool_cases.run(pool, pool_cases.request())
    assert seen == [agent_spec.DEFAULT_MODEL]
    models = ModelCapabilityResolver.__new__(ModelCapabilityResolver)
    models.get_catalog = Mock(return_value=[dict(id=r["slug"]) for r in ROWS])
    assert models.resolve()[0] == ALT == DEFAULT_ASB_MODEL


def test_the_shipped_texts_name_the_built_in_default():
    package = Path(agent_spec.__file__).parents[2]
    texts = [package / "README.md", *(package.parents[1] / "skills").glob("dot-bridge*/SKILL.md")]
    assert len(texts) > 3
    # Measurements, and the alias for clients that still name a refused model.
    measured = ("| 272,000 | 258,400 |", "overhead_input_tokens.measured", '{"gpt-6.3-astra":"')
    other = [
        f"{path.parent.name}/{path.name}: {line[:120]}"
        for path in texts
        for line in path.read_text(encoding="utf-8").splitlines()
        if set(re.findall(r"gpt-[0-9.]+-astra", line)) - {agent_spec.DEFAULT_MODEL}
        and not any(mark in line for mark in measured)
    ]
    assert not other
