# SPDX-License-Identifier: 0BSD
"""`compute extend --all` leaves alone what is ending, and says about a dead lease that it skipped it."""

import json
import time

import pytest

from dot_bridge import cli
from dot_bridge import compute_lifecycle as life

HANDLE = "env-" + "0" * 32


def run(tmp_path, monkeypatch, capsys, answer, *, stop=False, grant=3600, words=("--json",), **fields):
    home = tmp_path / "first"
    path = home / ".dot_bridge/env/leases.json"
    path.parent.mkdir(parents=True)
    member = dict(schema=2, admission="admitted", grant=time.time() + grant, ttl_seconds=3600, alias="dev")
    member.update({"class": "dot_draft", "keep": {"set_at": 1}})
    row = dict(mode="draft", state="running", compute=member)
    for key, value in fields.items():
        (row if key in ("release_pending", "state") else member)[key] = value
    path.write_text(json.dumps({HANDLE: row}))
    if stop:
        (path.parent / (HANDLE + ".stop")).write_text("")
    (tmp_path / "cg_profiles.json").write_text(json.dumps({"profiles": {"first": {"codexHomeDir": str(home)}}}))
    calls = []

    def extend(manager, handle, ttl=None):
        calls.append(handle)
        return dict(answer), int(answer["reason"] != "lease_extended")

    monkeypatch.setattr("dot_bridge.compute_maintenance.spawn", lambda home: None)
    monkeypatch.setattr(life, "compute_extend", extend)
    code = cli.main(["--codex-home", str(home), *words, "compute", "extend", "--all", "--to-most"])
    return code, calls, capsys.readouterr().out


EXTENDED = {"reason": "lease_extended"}


@pytest.mark.parametrize(
    "begun",
    [
        {"stop": True},
        {"release_pending": True},
        {"replacement_old": {"id": "r1"}},
        {"replacement_retire": "r1"},
    ],
    ids=["stop", "release", "old", "retire"],
)
def test_a_lease_whose_end_has_begun_is_left_alone(tmp_path, monkeypatch, capsys, begun):
    code, calls, out = run(tmp_path, monkeypatch, capsys, EXTENDED, **begun)
    (row,) = json.loads(out)["machines"]
    assert code == 0 and not calls
    assert row["skipped"] and row["exit_code"] == 0 and "has begun" in row["detail"]


def test_a_replaced_machine_is_skipped_with_its_reason(tmp_path, monkeypatch, capsys):
    code, calls, out = run(tmp_path, monkeypatch, capsys, EXTENDED, replaced={"at": 1, "unmarked": False})
    (row,) = json.loads(out)["machines"]
    assert code == 0 and not calls and row["skipped"] and "replaced" in row["detail"]


def test_a_dead_lease_is_skipped_and_no_failure(tmp_path, monkeypatch, capsys):
    dead = {"reason": "lease_expired", "detail": "Compute lease has expired.", "error_class": "definitive_refusal"}
    code, calls, out = run(tmp_path, monkeypatch, capsys, dead, grant=-3600, words=())
    assert code == 0 and calls == [HANDLE]
    assert "skipped" in out and "expired" in out


@pytest.mark.parametrize("grant,error_class", [(3600, "definitive_refusal"), (-3600, "transient")])
def test_another_failure_stays_one(tmp_path, monkeypatch, capsys, grant, error_class):
    refused = {"reason": "renewal_refused", "error_class": error_class}
    code, calls, out = run(tmp_path, monkeypatch, capsys, refused, grant=grant)
    assert code == 1 and calls == [HANDLE] and not json.loads(out)["machines"][0].get("skipped")


def test_the_command_for_one_lease_names_its_profile(tmp_path, monkeypatch, capsys):
    _, _, out = run(tmp_path, monkeypatch, capsys, EXTENDED, release_pending=True)
    detail = json.loads(out)["machines"][0]["detail"]
    assert "--codex-home" in detail and str((tmp_path / "first").resolve()) in detail
    assert detail.endswith("compute extend dev --to-most.")


@pytest.mark.parametrize(
    "fields, said",
    [({"state": "starting"}, "state starting"), ({"schema": 99}, "another build"), ({"class": "x"}, "another build")],
)
def test_a_kept_lease_that_is_left_out_has_a_line(tmp_path, monkeypatch, capsys, fields, said):
    code, calls, out = run(tmp_path, monkeypatch, capsys, EXTENDED, **fields)
    (row,) = json.loads(out)["machines"]
    assert code == 0 and not calls and row["skipped"] and said in row["detail"]


def test_an_old_cached_grant_cannot_hide_a_sign_in_failure(tmp_path, monkeypatch, capsys):
    refused = {"reason": "reauth_required", "error_class": "definitive_refusal"}
    code, calls, out = run(tmp_path, monkeypatch, capsys, refused, grant=-3600)
    (row,) = json.loads(out)["machines"]
    assert calls == [HANDLE] and code == 1
    assert row["reason"] == "reauth_required" and not row.get("skipped")


@pytest.mark.parametrize("pc,service,active", [(100_000, 10_000, True), (10_000, 100_000, False)])
def test_timed_keep_selection_uses_service_time(tmp_path, monkeypatch, capsys, pc, service, active):
    monkeypatch.setattr(time, "time", lambda: pc)
    monkeypatch.setattr(life, "local", lambda *args: None)
    monkeypatch.setattr(life, "renewal_clock", lambda *args: service)
    code, calls, out = run(tmp_path, monkeypatch, capsys, EXTENDED, keep={"until": 50_000})
    assert code == 0 and calls == ([HANDLE] if active else [])
    assert bool(json.loads(out)["machines"]) is active
