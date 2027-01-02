import json
import time

from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401
from conftest import write_auth_json
from test_compute_top import facts
from dot_bridge import cli, slot_holders


def test_health_reports_a_stale_running_timer_and_partial_read(live, monkeypatch, capsys, tmp_path):  # noqa: F811
    write_auth_json(live.m.home)
    facts(live.m)
    row = live.m.record(HANDLE)
    row["compute"]["timer"]["last_tick"] = time.time() - 1500
    row["compute"]["checks_completed_at"] = row["create_at"] = time.time() - 1500
    live.m._store(HANDLE, row)
    monkeypatch.setattr(slot_holders, "_profiles", lambda: {live.m.home: "first"})
    monkeypatch.setattr("dot_bridge.compute_maintenance.alive", lambda home: True)
    owner = {"pid": 10, "since": time.time() - 5000, "action": "lease timer"}
    monkeypatch.setattr(
        "dot_bridge.compute_maintenance.holder", lambda p: owner if str(p).endswith("compute-timer.lock") else None
    )
    now = [time.time()]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "time", lambda: now[0])
    args = ["--codex-home", str(live.m.home), "compute", "health", "--json"]
    cli.main(args)
    assert "timer_stale" not in {f["code"] for f in json.loads(capsys.readouterr().out)["faults"]}
    now[0] += 8 * 3600
    cli.main(args)
    assert "timer_stale" not in {f["code"] for f in json.loads(capsys.readouterr().out)["faults"]}
    now[0] += 240
    assert cli.main(args) == 1
    out = json.loads(capsys.readouterr().out)
    fault = next(f for f in out["faults"] if f["code"] == "timer_stale")
    assert fault["lease"] == "dev" and fault["repair_argv"][-2:] == ["autostart", "check"]
    bad = tmp_path / "bad"
    (bad / ".dot_bridge/env/leases.json").mkdir(parents=True)
    monkeypatch.setattr(slot_holders, "_profiles", lambda: {live.m.home: "first", bad: "second"})
    assert cli.main(args) == 2
    assert json.loads(capsys.readouterr().out)["unread"][0]["profile"] == "second"


def test_empty_profile_is_healthy(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(slot_holders, "_profiles", lambda: {tmp_path: "first"})
    assert cli.main(["--codex-home", str(tmp_path), "compute", "health", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and report["remarks"][0]["code"] == "local_memory"


def test_all_repairs_parse_and_have_instructions(tmp_path):
    from dot_bridge import compute_health

    parser = cli._build_parser()
    for code in compute_health.ACTIONS:
        issue = compute_health.issue(tmp_path, "profile", "dev", code)
        assert issue["text"] and issue["cause"]
        if issue["repair_argv"]:
            parser.parse_args(issue["repair_argv"][1:])


def test_guide_lists_each_fault_and_repair():
    from dot_bridge import compute_health, reference

    for code, (action, words) in compute_health.ACTIONS.items():
        assert f"`{code}`" in reference.COMPUTE
        expected = "dot_bridge compute " + " ".join(words) if words else action
        assert expected in reference.COMPUTE
    for command in ("health", "history", "find", "note"):
        section = reference.COMPUTE.split(f"### Compute {command}\n", 1)[1].split("\n### ", 1)[0]
        assert "```json" in section


def test_readable_signin_and_update_observations(tmp_path, monkeypatch):
    from dot_bridge import compute_health as health, updater

    now = int(time.time())
    write_auth_json(tmp_path, exp=now - 10, refresh_token=None)
    assert health.signin(tmp_path, "p", now, now + 100)["code"] == "signin_ended"
    write_auth_json(tmp_path, exp=now + 20, refresh_token=None)
    assert health.signin(tmp_path, "p", now, now + 100)["code"] == "signin_ending"
    monkeypatch.setattr(updater, "install_root", lambda: tmp_path)
    monkeypatch.setattr(updater, "replacement_stage", lambda _: tmp_path)
    monkeypatch.setattr(updater, "blocking_owners", lambda _: ["held-program"])
    (tmp_path / "pending.json").write_text('{"blocked":{"launcher":[42]}}')
    issue = health.publication()
    assert issue["code"] == "publication_deferred" and "held-program" in issue["text"]


def test_busy_visit_is_only_a_remark(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_health as health

    m = live.m
    row = facts(m)
    timer = row["compute"]["timer"]
    timer["skipped"] = {"at": time.time() + 0.1, "reason": "lease_busy", "holder": "saving work"}
    remarks = []
    faults = list(health.lease_faults(m.home, "p", HANDLE, row, time.time(), True, remarks))
    assert "timer_hindered" not in {f["code"] for f in faults}
    assert any(r["code"] == "timer_hindered" for r in remarks)


def test_bad_autostart_receipt_is_unread(live, monkeypatch, tmp_path):  # noqa: F811
    from dot_bridge import compute_autostart, compute_health

    facts(live.m)
    write_auth_json(live.m.home)
    path = tmp_path / "receipt.json"
    path.write_text("{")
    monkeypatch.setattr(compute_autostart, "receipt", lambda _: path)
    report = compute_health.look(live.m.home, places={live.m.home: "p"}, local=False)
    assert any(r["name"] == "autostart" for r in report["unread"])
    assert report["counts"]["machines"] == 1


def test_health_reads_each_profile_registration_once(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_autostart, compute_health
    from unittest.mock import Mock

    m = live.m
    row = facts(m)
    write_auth_json(m.home)
    second = "env-" + "2" * 32
    other = json.loads(json.dumps(row))
    other["compute"].update(alias="second", generation=second)
    m._store(second, other)
    state = Mock(return_value=compute_autostart.ON)
    monkeypatch.setattr(compute_autostart, "state", state)
    report = compute_health.look(m.home, places={m.home: "work"}, local=False)
    assert not report["unread"] and report["counts"]["machines"] == 2
    assert state.call_count == 1


def test_health_checks_recorded_lease_faults_without_contact(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_health, compute_session
    import copy

    m = live.m
    row = facts(m)
    now = time.time()

    def refuse(*args, **kwargs):
        raise AssertionError("health attempted a live request")

    monkeypatch.setattr("dot_bridge.cloud_env.EnvService._unary", refuse)
    monkeypatch.setattr("dot_bridge.auth.AuthManager.read", refuse)

    def codes(*, state=None, tls=None, **fields):
        record = copy.deepcopy(row)
        record["compute"].update(fields)
        if state:
            record["state"] = state
        if tls is not None:
            record["tls"] = tls
        return {f["code"] for f in compute_health.lease_faults(m.home, "work", HANDLE, record, now, True, [])}

    assert "traffic_readable" not in codes()
    assert "traffic_readable" not in codes(tls="readable")  # The usual way. `look` has one remark for all.
    assert "traffic_readable" in codes(tls="readable", guest_options={"via": "warp"})
    assert "traffic_readable" not in codes(tls=True)
    assert "ends_soon" in codes(grant=now + 300, keep={"off": True}, ttl_seconds=1)
    assert "renewal_failed" in codes(renewal={"verified_grant": now + 2000, "observed_grant": now + 2000})
    assert "lost" in codes(stopped_since=now - 50)
    assert "replaced" in codes(replaced={"at": now - 60})
    assert "new_disk" in codes(replaced={"reason": compute_session.NEW_DISK, "at": now - 60})
    assert "start_incomplete" in codes(state="starting")
    assert "down_incomplete" in codes(state="cleanup_pending")


def test_save_counts_as_visit(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_maintenance as timer, compute_record

    m = live.m
    row = facts(m)

    def saving(*args, **kwargs):
        raise compute_record.LeaseBusy("lock", {"action": "saving work"})

    monkeypatch.setattr(m, "_check_lease", saving)
    monkeypatch.setattr("dot_bridge.compute_machine.observe", lambda *a, **kw: None)
    timer.Visits(lambda: m).visit(HANDLE, row, None)
    mark = m.record(HANDLE)["compute"]["timer"]
    assert mark.get("noted_at", 0) >= row["compute"]["timer"]["last_tick"]
    assert mark["skipped"]["reason"] == "lease_busy"


def test_active_operation_is_not_incomplete(live):  # noqa: F811
    from dot_bridge import compute_health

    m = live.m
    row = facts(m)
    for state, code in (("starting", "start_incomplete"), ("cleanup_pending", "down_incomplete")):
        row["state"] = state

        def codes():
            return {f["code"] for f in compute_health.lease_faults(m.home, "work", HANDLE, row, time.time(), True, [])}

        with m._operation(HANDLE):
            assert code not in codes()
        assert code in codes()


def test_foreign_build_renewal_is_not_our_expiry_fault(live):  # noqa: F811
    from dot_bridge import compute_health

    row = facts(live.m)
    now = time.time()
    row["compute"].update(schema="other", grant=now + 300, keep={"until": now + 7200})
    faults = compute_health.lease_faults(live.m.home, "p", HANDLE, row, now, False, [])
    assert "ends_soon" not in {f["code"] for f in faults}


def test_failed_renewals_do_not_postpone_a_missed_visit(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_health

    m = live.m
    row = facts(m)
    clock = [time.time()]
    mark = clock[0] - 3600
    row["compute"]["timer"] = {"last_tick": mark}
    row["create_at"] = row["compute"]["checks_completed_at"] = mark
    problem = ({"pid": 100, "since": mark}, [HANDLE])
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    assert not compute_health.confirmed_silence(m.home, problem, {HANDLE: row})
    clock[0] += 240
    row["compute"]["timer"].update(noted_at=clock[0], failed={"step": "renewal", "at": clock[0]})
    assert compute_health.confirmed_silence(m.home, problem, {HANDLE: row}) == {HANDLE}


def test_unreadable_notification_journal_does_not_hide_lease_faults(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_health

    m = live.m
    row = facts(m)
    row["compute"]["stopped_since"] = time.time() - 60
    m._store(HANDLE, row)
    (m.path.parent / "fault-transitions.json").write_text("{")
    write_auth_json(m.home)
    report = compute_health.look(m.home, places={m.home: "work"}, local=False)
    assert any(f["code"] == "lost" for f in report["faults"])
    assert report["counts"]["machines"] == 1 and report["unread"][0]["name"] == "timer observations"


def test_guide_explains_notification_claims_and_timing():
    from dot_bridge import reference

    guide = reference.COMPUTE.split("To receive changes,", 1)[1].split("### Compute history", 1)[0]
    assert "once a minute" in guide
    assert "claimed before" in guide and "can lose" in guide


def test_a_change_of_the_service_and_readable_traffic_are_told_once(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_disturbance, compute_health

    m = live.m
    write_auth_json(m.home)
    row = facts(m)
    row["compute"]["tls"] = {"state": "readable", "at": time.time()}
    m._store(HANDLE, row)
    second = "env-" + "2" * 32
    other = json.loads(json.dumps(row))
    other["compute"].update(alias="second", generation=second)
    m._store(second, other)
    finding = dict(kind="field", old="spec.lease_expires_at", seen="spec.ends")
    found = {row["account"]: dict(finding, detail=compute_disturbance.contract_detail(finding))}
    monkeypatch.setattr(compute_disturbance, "contract_findings", lambda rows: found)
    report = compute_health.look(m.home, places={m.home: "work"}, local=False)
    (fault,) = [f for f in report["faults"] if f["code"] == "contract_changed"]
    assert fault["lease"] is None and "spec.ends" in fault["text"]
    (remark,) = [r for r in report["remarks"] if r["code"] == "traffic_readable"]
    assert "dev, second" in remark["text"] and "--via warp" in remark["text"]
    assert not [f for f in report["faults"] if f["code"] == "traffic_readable"]
