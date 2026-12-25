# SPDX-License-Identifier: 0BSD
"""A model that the service refuses for Dot workers: what the reports say, and how its return is noticed (issue 189)."""

import json
import time
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from filelock import FileLock
from provider_harness import CATALOG, Harness
from test_fix20_g2b import call
from test_fix_f import finish_batch, server, tool
from test_qa_blind_fixes import make_bundle
from test_second_submission import error_for
from test_worker_plane import FakeAsb, done, notif

from dot_bridge import agent_spec, cli, dot_limits, model_cli, model_health, status, worker_plane

REFUSED = "gpt-6.3-astra"
DEFAULT = agent_spec.DEFAULT_MODEL
ROWS = [dict(CATALOG[0], slug=slug) for slug in (REFUSED, DEFAULT, "gpt-6.2-sol")]
HOUR = 3600
LIMIT = {
    "codexErrorInfo": {"string": "CODEX_ERROR_INFO_STRING_USAGE_LIMIT_EXCEEDED"},
    "message": "You've hit the preview limit. Try again at 3:36 AM.",
}


@pytest.fixture
def team(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    bundle = make_bundle(FakeAsb())
    bundle.backend.get_wham_models = Mock(return_value={"models": ROWS})
    d = server(tmp_path, bundle, result_root=tmp_path)
    home = d.team.root.parent.parent
    write_auth_json(home)
    clock = Mock(return_value=1800000000.0)
    monkeypatch.setattr(model_health, "time", Mock(time=clock))
    model_health.remember_catalog(home, dot_limits.scope(home), [r["slug"] for r in ROWS])
    yield d, bundle.asb, home, clock
    d.close()


def service(asb, answer):
    """`answer` of a turn on the refused model: refused, taken, limit or the name of another model."""

    def run(thread, turn, text):
        model = asb.added[-1]["model"]
        ids = dict(threadId=thread, turnId=turn)
        events = []
        if model == REFUSED and answer in ("refused", "limit"):
            error = error_for(REFUSED) if answer == "refused" else LIMIT
            return [notif("error", **ids, willRetry=False, error=error)]
        if model == REFUSED and answer != "taken":
            events.append(notif("modelRerouted", **ids, fromModel=model, toModel=answer))
        return [*events, notif("itemAgentMessageDelta", **ids, delta="ok"), done(thread, turn)]

    asb.script = run


def refuse(d, asb, name="named"):
    service(asb, "refused")
    call(d, "spawn", name=name, prompt="work", model=REFUSED)
    finish_batch(d, name)
    return tool(d, "result", name=name, turn=1)["structuredContent"]


def refresh(d):
    return tool(d, "capabilities", refresh=True)["structuredContent"]


def asked(asb):
    return sum(turn["model"] == REFUSED for turn in asb.added)


def test_a_named_model_gets_the_reason_and_the_model_that_works(team):
    d, asb, home, clock = team
    result = refuse(d, asb)
    assert result["error_code"] == "model_unavailable" and asked(asb) == len(asb.added) == 1
    assert REFUSED in result["error"] and f"Use {DEFAULT}." in result["error"]
    assert "does not take for Dot workers" in result["error"]
    # Hours later the receipt still says it, before the turn has run.
    clock.return_value += 5 * HOUR
    reply = tool(d, "spawn", name="again", prompt="work", model=REFUSED)
    [known] = reply["structuredContent"]["model_refusals"]
    assert (known["model"], known["use"], known["age_s"]) == (REFUSED, DEFAULT, 5 * HOUR)
    assert DEFAULT in reply["content"][0]["text"].splitlines()[0]
    finish_batch(d, "again")
    assert reply["structuredContent"]["model"] == REFUSED and asked(asb) == 2


def test_checks_follow_the_growing_pause_and_only_a_fresh_view(team):
    d, asb, home, clock = team
    refuse(d, asb)
    start, checks = clock.return_value, []
    for quarter in range(1, 4 * 36):
        clock.return_value = start + quarter * HOUR / 4
        before = asked(asb)
        call(d, "capabilities")
        assert asked(asb) == before
        report = refresh(d)
        if asked(asb) > before:
            checks.append(quarter / 4)
            assert report["model_check"] == {"model": REFUSED, "outcome": "refused"}
        else:
            assert "model_check" not in report
    assert checks == [1, 4, 10, 22, 34]
    row = report["refused_models"][REFUSED]
    assert row["refused_since"].startswith("2027-01-15T08:00") and row["next_check_at"] > row["last_refused_at"]
    # Each check worker is archived, and nothing but the refused model was asked.
    assert asked(asb) == len(asb.added) and set(asb.archived) >= {t["thread"] for t in asb.added[1:]}


def test_a_return_is_reported_and_the_default_stays(team, capsys):
    d, asb, home, clock = team
    refuse(d, asb)
    clock.return_value += 2 * HOUR
    service(asb, "taken")
    report = refresh(d)
    assert report["model_check"] == {"model": REFUSED, "outcome": "taken"}
    assert list(report["returned_models"]) == [REFUSED] and "refused_models" not in report
    assert report["defaults"]["model"] == report["defaults"]["effective_model"] == DEFAULT
    assert next(m for m in report["models"] if m["model"] == REFUSED)["worker_status"] == "taken"
    call(d, "spawn", name="plain", prompt="work")
    finish_batch(d, "plain")
    assert asb.added[-1]["model"] == DEFAULT
    clock.return_value += 24 * HOUR
    text = status.status_text(status.status_screen(home))
    assert f"takes {REFUSED} for Dot workers again" in text and f"default stays {DEFAULT}" in text
    before = asked(asb)
    assert REFUSED in refresh(d)["returned_models"] and asked(asb) == before
    clock.return_value += model_health.NOTICE_S
    assert model_health.returned_models(home) == {}


@pytest.mark.parametrize("answer", ["gpt-6.2-sol", "limit"])
def test_a_reroute_or_a_limit_is_no_return(team, answer):
    d, asb, home, clock = team
    refuse(d, asb)
    clock.return_value += 2 * HOUR
    service(asb, answer)
    check = refresh(d)["model_check"]
    if answer == "limit":
        assert check == {"model": REFUSED, "outcome": "limit", "error_code": "dot_worker_limit"}
    else:
        assert check == {"model": REFUSED, "outcome": "rerouted", "rerouted_to": answer}
    row = model_health.refused_models(home)[REFUSED]
    assert row["last_check"] == check["outcome"] and not model_health.returned_models(home)
    # Such a check counts for the pause too.
    clock.return_value += HOUR
    before = asked(asb)
    assert "model_check" not in refresh(d) and asked(asb) == before


def test_no_check_while_the_account_is_at_its_limit(team, monkeypatch):
    d, asb, home, clock = team
    refuse(d, asb)
    clock.return_value += 2 * HOUR
    monkeypatch.setattr(dot_limits, "health", lambda home: {"state": "refused"})
    assert refresh(d)["model_check"] == {"model": REFUSED, "outcome": "postponed", "reason": "dot_worker_limit"}
    assert asked(asb) == 1


@pytest.mark.parametrize("seen", [True, False], ids=["busy", "taken_in_between"])
def test_a_check_never_waits_behind_the_work_of_the_user(team, monkeypatch, seen):
    d, asb, home, clock = team
    refuse(d, asb)
    clock.return_value += 2 * HOUR
    pool = d.team._pool
    slots = [FileLock(str(pool.root / f"fork-slot-{index}.lock")) for index in range(pool.fork_concurrency)]
    if not seen:  # Another start takes the last slot right after the look.
        monkeypatch.setattr(type(pool), "fork_slot_free", lambda self: True)
        monkeypatch.setattr(worker_plane, "CHECK_QUEUE_S", 0.5)
    for slot in slots:
        slot.acquire(timeout=0)
    try:
        start = time.monotonic()
        check = refresh(d)["model_check"]
        assert time.monotonic() - start < 5 and asked(asb) == 1
    finally:
        for slot in slots:
            slot.release()
    assert check == {"model": REFUSED, "outcome": "postponed", "reason": "fork_queue"}
    assert refresh(d)["model_check"]["outcome"] == "refused"  # It stayed due.


def test_one_process_checks_and_a_failed_check_never_fails_the_view(team, monkeypatch):
    d, asb, home, clock = team
    refuse(d, asb)
    clock.return_value += 2 * HOUR
    assert model_health.claim_check(home) == REFUSED
    assert model_health.claim_check(home) is None and "model_check" not in refresh(d)
    assert model_health.refused_models(home)[REFUSED]["last_check"] == "running"
    clock.return_value += 4 * HOUR
    assert model_health.refused_models(home)[REFUSED]["last_check"] == "unknown"
    monkeypatch.setattr(asb, "fork_thread", Mock(side_effect=ConnectionError))
    report = refresh(d)
    assert report["model_check"]["outcome"] == "unknown" and report["models"]


def test_a_model_outside_the_catalog_and_the_default_have_no_check(team):
    d, asb, home, clock = team
    key = dot_limits.scope(home)
    for name in ("gone-model", DEFAULT):
        model_health.observe(home, key, name, accepted=False)
    clock.return_value += 2 * HOUR
    model_health.remember_catalog(home, key, [r["slug"] for r in ROWS])
    assert model_health.due_check(home) is None


def test_an_old_refusal_stays_out_of_the_fallback(team):
    d, asb, home, clock = team
    refuse(d, asb)
    clock.return_value += 7 * HOUR
    key = dot_limits.scope(home)
    model_health.observe(home, key, DEFAULT, accepted=False)
    health = model_health.default_health(home, DEFAULT, ROWS, on_refusal=True)
    assert model_health.alternatives(health, {}, DEFAULT)[0] == ["gpt-6.2-sol"]
    # When each alternative was refused at some time, an old refusal does not block for good.
    model_health.observe(home, key, "gpt-6.2-sol", accepted=False)
    health = model_health.default_health(home, DEFAULT, ROWS, on_refusal=True)
    assert model_health.alternatives(health, {}, DEFAULT)[0] == [REFUSED]


def test_the_catalog_and_the_worker_status_are_separate(team, monkeypatch):
    d, asb, home, clock = team
    refuse(d, asb)
    service(asb, "refused")
    call(d, "spawn", name="plain", prompt="work")
    finish_batch(d, "plain")
    wanted = {REFUSED: "refused", DEFAULT: "taken", "gpt-6.2-sol": "untested"}
    clock.return_value += 5 * HOUR
    assert {m["model"]: m["worker_status"] for m in call(d, "capabilities")["models"]} == wanted
    discovery = dict(
        models=[
            dict(id=r["slug"], context_window=272000, max_context_window=872000, supported_efforts=["low"])
            for r in [*ROWS, dict(slug="asb-only")]
        ],
        sources={"wham": {"ok": True}},
    )
    view = model_cli.worker_view(home, discovery, ROWS)
    assert {m["id"]: m["worker_status"] for m in view["models"]} == {**wanted, "asb-only": "catalog_only"}
    text = model_cli.render_models(view)
    assert f"{REFUSED} | refused | " in text and f"{DEFAULT} | taken | " in text
    assert f"refuses {REFUSED} for Dot workers" in text


def test_doctor_reports_the_refusal_and_its_live_part_checks_it(team, capsys):
    d, asb, home, clock = team
    refuse(d, asb)
    cli.main(["--codex-home", str(home), "doctor", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert list(report["worker_models"]["refused"]) == [REFUSED] and report["worker_models"]["default"] == DEFAULT
    assert any(f"refuses {REFUSED}" in line for line in report["advisories"])
    clock.return_value += 2 * HOUR
    service(asb, "taken")
    section, _ = worker_plane.doctor_section(d.team._pool)
    assert section["model_check"] == {"model": REFUSED, "outcome": "taken"}


def test_an_alias_serves_a_client_that_still_names_the_refused_model(tmp_path, team):
    """An option of the user. Both names are in the answer."""
    alias = json.dumps({REFUSED: DEFAULT})
    h = Harness(tmp_path / "gateway")
    try:
        h.bundle.backend.get_wham_models.return_value = {"models": ROWS}
        (h.home / ".dot_bridge").mkdir(exist_ok=True)
        (h.home / ".dot_bridge/model-aliases.json").write_text(alias)
        for stream in (False, True):
            body = dict(model=REFUSED, input="hi", stream=stream, reasoning={"effort": "xhigh"})
            reply = h.post("/v1/responses", body)
            assert reply.status_code == 200
            assert reply.headers["x-dot-bridge-model-alias"] == f"{REFUSED}->{DEFAULT}"
        assert {(t["model"], t["effort"]) for t in h.asb.added} == {(DEFAULT, "xhigh")}
    finally:
        h.stop()
    d, asb, home, _ = team
    (home / ".dot_bridge/model-aliases.json").write_text(alias)
    receipt = call(d, "spawn", name="job", prompt="work", model=REFUSED)
    finish_batch(d, "job")
    result = call(d, "result", name="job", turn=1)
    for page in (receipt, result):
        assert (page["requested_model"], page["effective_model"]) == (REFUSED, DEFAULT), page
    assert asb.added[-1]["model"] == DEFAULT


def test_the_effective_default_is_the_model_that_the_next_spawn_takes(team):
    d, asb, home, clock = team
    refuse(d, asb)
    model_health.observe(home, dot_limits.scope(home), DEFAULT, accepted=False)
    defaults = call(d, "capabilities")["defaults"]
    assert (defaults["effective_model"], defaults["effective_reason"]) == ("gpt-6.2-sol", "model_unavailable")
    call(d, "spawn", name="plain", prompt="work")
    finish_batch(d, "plain")
    assert asb.added[-1]["model"] == "gpt-6.2-sol"
