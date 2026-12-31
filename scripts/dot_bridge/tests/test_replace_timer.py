# SPDX-License-Identifier: 0BSD
import time
from types import SimpleNamespace

import pytest
from guest_files import guest_files  # noqa: F401
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import spec
from test_replace_handover import records, receipt
from dot_bridge import compute_lifecycle as life, compute_replace_end as end, compute_replace_left, runtime_env

OUTSIDE = dict(paths=[], more=0, complete=True, home="/home/user")


@pytest.fixture
def previous(lease, monkeypatch):  # noqa: F811
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(runtime_env, "_SKEW", {})

    def start(left=10000, *, renew_until_verified=False):
        rows, item = records(), receipt()
        item.update(handle=HANDLE, files={"work": "a" * 64}, renew_until_verified=renew_until_verified)
        rows[HANDLE] = row = lease.row
        row["create_at"] = now - 5000
        row["compute"].update(
            grant=now + left, alias="dev", workspace_id="disk1", admission="admitted", ttl_seconds=30000
        )
        rows["new"]["compute"]["service_allocated_at"] = now
        end.transfer(rows, item)
        lease.m._store(HANDLE, row)
        service = SimpleNamespace(now=now, grant=now + left, resumes=0, fail=False, manager=lease.m)

        def unary(method, data, **kw):
            if method.endswith("ResumeManagedEnvironment"):
                service.resumes += 1
                service.grant += 18000
                if service.fail:
                    raise KeyboardInterrupt
                return {}
            assert method.endswith("ReadEnvironmentSpec")
            return spec(row, service.grant)

        lease.m.asb.unary.side_effect = unary
        return service

    return start


@pytest.mark.parametrize("left", [5399, 5400, 5401])
def test_timer_can_finish_short_grant_after_handover_exit(previous, left):
    s = previous(left)
    assert life.renew(s.manager, HANDLE, s.now) == (left < 5400)
    assert not life.renew(s.manager, HANDLE, s.now + 1)
    assert s.resumes == int(left < 5400)
    assert s.manager.record(HANDLE)["compute"]["grant"] == s.grant


def test_lost_grace_reply_is_confirmed_by_read(previous):
    s = previous(2000)
    s.fail = True
    with pytest.raises(KeyboardInterrupt):
        life.renew(s.manager, HANDLE, s.now)
    assert s.resumes == 1
    life.renew(s.manager, HANDLE, s.now + 1)
    assert s.resumes == 1 and s.manager.record(HANDLE)["compute"]["grant"] == s.grant


def test_publish_grants_time_before_waiting_for_external_names(previous, tmp_path, monkeypatch):
    from dot_bridge import compute_replace as swap

    s = previous(1200)
    plan = swap.Plan(tmp_path)
    data = plan.open("work", lambda: [dict(handle=HANDLE, alias="dev")])
    item = data["sources"][0]
    item.update(stage="publish")

    def pause(*args, **kwargs):
        assert s.resumes == 1
        raise KeyboardInterrupt

    monkeypatch.setattr(swap.tailnet, "move", pause)
    with pytest.raises(KeyboardInterrupt):
        swap.proceed(s.manager, plan, data, item)
    assert item["stage"] == "park"


def quiet_checks(monkeypatch):
    from dot_bridge import compute_unsaved

    monkeypatch.setattr(end.work, "workspace_idle", lambda *a, **k: None)
    monkeypatch.setattr(end.work, "inventory", lambda m, i, w: dict(i["files"]))
    monkeypatch.setattr(end, "holdings", lambda *a, **k: None)
    monkeypatch.setattr(compute_unsaved, "look", lambda *a: dict(complete=True, data=[], repositories=[]))
    monkeypatch.setattr(compute_replace_left, "look", lambda *a, **kw: OUTSIDE)
    monkeypatch.setattr(compute_replace_left, "has_copy", lambda *a, **kw: True)


@pytest.mark.parametrize(
    "problem",
    ["clean", "new", "missing", "edited", "writer", "session", "job", "container", "timeout", "unknown", "no copy"],
)
def test_last_opportunity(previous, monkeypatch, problem):
    from dot_bridge import events
    from dot_bridge.errors import BridgeError

    s = previous()
    m = s.manager
    quiet_checks(monkeypatch)

    def inventory(m, i, w):
        if problem == "timeout":
            raise TimeoutError
        found = dict(i["files"])
        if problem == "new":
            found["new"] = "b" * 64
        if problem == "missing":
            found.clear()
        if problem == "edited":
            found["work"] = "b" * 64
        return found

    def busy(*a, **kw):
        if problem == "writer" or problem == "session" and kw.get("sessions"):
            raise BridgeError("busy", code="lease_writer_active")

    def holdings(*a, **k):
        if problem in ("job", "container"):
            raise BridgeError("busy", code="job_runs" if problem == "job" else "unsaved_work")

    monkeypatch.setattr(end.work, "workspace_idle", busy)
    monkeypatch.setattr(end.work, "inventory", inventory)
    monkeypatch.setattr(end, "holdings", holdings)
    monkeypatch.setattr(compute_replace_left, "has_copy", lambda *a, **kw: problem != "no copy")
    if problem == "unknown":
        monkeypatch.setattr(end.compute_unsaved, "look", lambda *a: dict(complete=False))
    assert not life.timer_renewal_due(m.record(HANDLE), s.grant - 1801, 5400)
    assert life.timer_renewal_due(m.record(HANDLE), s.grant - 1800, 5400)
    assert life.renew(m, HANDLE, s.grant - 1800, 5400) == (problem != "clean")
    for _ in range(2):
        assert not life.renew(m, HANDLE, s.grant - 100, 5400)
    assert s.resumes == int(problem != "clean")
    assert m.record(HANDLE)["state"] == "running"
    notices = [e for e in events.read(m.home, None, fitness=True) if e["kind"] == "machine.replaced_has_changes"]
    assert len(notices) == s.resumes
    if notices:
        assert notices[0]["subject"] == "dev-old"


def test_late_closed_write_on_previous_disk_survives_and_is_found(previous, monkeypatch, tmp_path):
    from dot_bridge import replace_files

    s = previous()
    m = s.manager
    root = tmp_path / "old"
    root.mkdir()
    path = root / "work"
    path.write_text("before")
    row = m.record(HANDLE)
    row["compute"]["replacement_old"]["files"] = replace_files.inventory(root)
    m._store(HANDLE, row)
    path.write_text("late commit")
    quiet_checks(monkeypatch)
    monkeypatch.setattr(end.work, "inventory", lambda *a: replace_files.inventory(root))
    life.renew(m, HANDLE, s.grant - 1800)
    assert s.resumes == 1
    assert m.record(HANDLE)["compute"]["alias"] == "dev-old" and path.read_text() == "late commit"


def test_guard_intent_survives_interrupted_inspection(previous, monkeypatch):
    s = previous()
    quiet_checks(monkeypatch)

    def interrupted(*a):
        raise KeyboardInterrupt

    monkeypatch.setattr(end.work, "inventory", interrupted)
    with pytest.raises(KeyboardInterrupt):
        life.renew(s.manager, HANDLE, s.grant - 1800)
    quiet_checks(monkeypatch)
    life.renew(s.manager, HANDLE, s.grant - 1790)
    assert s.resumes == 1


@pytest.mark.parametrize(
    "processes,expected",
    [
        ("pts/1 Ss+ -bash", False),
        ("pts/1 Ss+ /bin/bash -l\npts/2 Ss+ tmux attach -t main\n? Ss sshd: agent@pts/1", False),
        ("pts/1 Ss -bash\npts/1 S+ vim notes.txt", True),
        ("pts/1 Rs+ bash", True),
        ("pts/1 S+ bash ./run.sh", True),
        ("pts/1 Ss -bash\npts/1 S python3 server.py", True),
        ("? Ss python3 server.py", False),
        ("", False),
    ],
)
def test_an_idle_login_is_no_work_on_the_previous_machine(monkeypatch, processes, expected):
    from dot_bridge import replace_writers

    monkeypatch.setattr(replace_writers.subprocess, "check_output", lambda *a, **kw: processes)
    assert replace_writers.session_work() is expected


def test_guard_survives_lost_reply_and_event_ack(previous, monkeypatch):
    from dot_bridge import events

    quiet_checks(monkeypatch)
    monkeypatch.setattr(end.work, "inventory", lambda *a: {})
    s = previous()
    s.fail = True
    with pytest.raises(KeyboardInterrupt):
        life.renew(s.manager, HANDLE, s.grant - 1800)
    original = events._append

    def lost(*a, **kw):
        original(*a, **kw)
        if a[1] != "machine.replaced_has_changes":
            return
        raise KeyboardInterrupt

    with monkeypatch.context() as mp:
        mp.setattr(events, "_append", lost)
        with pytest.raises(KeyboardInterrupt):
            life.renew(s.manager, HANDLE, s.grant - 19000)
    life.renew(s.manager, HANDLE, s.grant - 1800)
    assert s.resumes == 1
    assert (
        len([e for e in events.read(s.manager.home, None, fitness=True) if e["kind"] == "machine.replaced_has_changes"])
        == 1
    )
    assert not life.timer_renewal_due(s.manager.record(HANDLE), s.grant - 100, 0)


def test_grace_and_changed_workspace_each_get_one_extension(previous, monkeypatch):
    quiet_checks(monkeypatch)
    s = previous(600)
    life.renew(s.manager, HANDLE, s.now)
    assert s.resumes == 1
    monkeypatch.setattr(end.work, "inventory", lambda *a: {})
    life.renew(s.manager, HANDLE, s.grant - 1800)
    life.renew(s.manager, HANDLE, s.grant - 1800)
    assert s.resumes == 2


def test_new_retention_has_no_indefinite_keep_for_older_timers(previous):
    s = previous(renew_until_verified=True)
    row = s.manager.record(HANDLE)
    assert "keep" not in row["compute"]
    assert not life.is_kept(row, s.now)
    assert life.timer_renewal_due(row, s.grant - 300, 0)


@pytest.mark.parametrize("prefix", ["", "v2-"])
def test_existing_retention_guard_survives_upgrade_without_becoming_a_keep(previous, prefix):
    s = previous(renew_until_verified=True)
    row = s.manager.record(HANDLE)
    note = row["compute"]["replacement_old"]
    row["compute"]["keep"] = {"until": None, "replacement_guard": prefix + note["id"]}
    s.manager._store(HANDLE, row)
    restored = s.manager.record(HANDLE)
    assert restored["compute"]["replacement_old"] == note
    assert not life.is_kept(restored, s.now)
    assert life.timer_renewal_due(restored, s.grant - 300, 0)


def test_explicit_keep_overrides_retention_without_changing_other_lease(previous, monkeypatch):
    from dot_bridge import compute_maintenance

    s = previous()
    monkeypatch.setattr(compute_maintenance, "ensure", lambda *a: None)
    assert not life.is_kept(s.manager.record(HANDLE), s.now)
    _, code = life.keep(s.manager, "dev-old")
    assert not code
    current = s.manager.record(HANDLE)
    assert life.is_kept(current, s.now) and life.renewal_due(current, s.grant, s.grant - 300)
    assert not life.keep(s.manager, "dev-old", off=True)[1]
    assert not life.is_kept(s.manager.record(HANDLE), s.now)


def test_list_top_and_report_show_deadline_and_commands(previous, monkeypatch):
    from dot_bridge import compute_machine, compute_replace as swap, compute_top

    s = previous()
    quiet_checks(monkeypatch)
    monkeypatch.setattr(end.work, "inventory", lambda *a: {})
    for changed in (False, True):
        if changed:
            life.renew(s.manager, HANDLE, s.grant - 1800)
        row = s.manager.record(HANDLE)
        view = life.projection(s.manager.home, HANDLE, row)
        listed = compute_machine.table(dict(resources=[dict(kind="lease", compute=view)], errors={}))
        top = compute_top.table(
            dict(machines=[compute_top.machine(s.manager.home, "current", HANDLE, row, s.now)], errors={})
        )
        item = dict(receipt(), handle=HANDLE, stage="complete", names=["spare"])
        machine = swap.machine(item, s.manager.records())
        text = swap.display(dict(machines=[dict(machine, detail="complete")]))
        for report in (text, listed, top):
            for phrase in (
                "machine before the replacement",
                life.utc(s.grant),
                "compute keep dev-old",
                "compute down dev-old",
                "renewed once" if changed else "not renewed",
            ):
                assert phrase in report
        assert machine["old_expires_at"] == life.utc(s.grant)


def test_preview_prices_sequential_batches_and_warns_about_end_old(monkeypatch):
    from dot_bridge import compute_replace as swap

    rows = {str(n): dict(compute={"grant": 2000000000 + n}) for n in range(10)}
    manager = SimpleNamespace(record=rows.get, records=lambda: rows)
    sources = [dict(handle=h, alias="work" + h, target="--unfit") for h in rows]
    monkeypatch.setattr(swap.compute_configurations, "places", lambda m: {"free": 5})
    report, code = swap.preview(manager, sources)
    assert not code
    text = swap.display(report)
    for phrase in (
        "5 free",
        "one at a time",
        "four paid",
        "work0-old",
        "hold",
        "30 minutes",
        "90 minutes",
        life.utc(2000000009),
    ):
        assert phrase in text
    report, _ = swap.preview(manager, [dict(sources[0], end_old=True)])
    assert "a file that is saved in the last seconds can be lost" in swap.display(report).lower()


def test_confirmed_natural_end_does_not_wait_for_an_absent_peer(previous, monkeypatch):
    from dot_bridge import compute_draft

    s = previous()
    m = s.manager
    row = m.record(HANDLE)
    row["compute"].update(replacement_access="dev", replacement_door=dict(others=["away"], expires=s.grant + 600))
    m._store(HANDLE, row)
    with pytest.raises(life.BridgeError, match="handover"):
        compute_draft.stop(m, HANDLE, m.record(HANDLE))
    compute_draft.retire_ended(m, HANDLE, m.record(HANDLE))
    ended = m.record(HANDLE)
    assert ended["compute"]["replacement_door"]["withdrawn"]
    assert "replacement_access" not in ended["compute"]
    reached = []
    monkeypatch.setattr(compute_draft, "_stop", lambda *args: reached.append(True))
    compute_draft.stop(m, HANDLE, ended)
    assert reached == [True]


def test_withdraw_after_expiry_requires_matching_receipt(monkeypatch):
    manager = SimpleNamespace(
        record=lambda h: None, released_status=lambda h: dict(status="released", replacement_retire="other")
    )
    item = receipt()
    with pytest.raises(life.BridgeError):
        end.withdraw(manager, item)
    manager.released_status = lambda h: dict(status="released", replacement_retire=item["id"])
    end.withdraw(manager, item)


def test_wall_clock_jump_cannot_retire_previous_disk(previous, monkeypatch):
    s = previous()
    m = s.manager
    row = m.record(HANDLE)
    row["compute"]["checkpoint_required"] = True
    m._store(HANDLE, row)
    monkeypatch.setattr(time, "time", lambda: s.grant + 5)
    # Only the clock of the PC jumped. The Date of every answer still names the time of the service.
    m.service.status.service_offset = m.asb.unary.service_offset = lambda: s.now - time.time()
    assert not life.reap_running(m, HANDLE, dry_run=False)
    assert m.record(HANDLE)["state"] == "running"
    m.service.status.service_offset = m.asb.unary.service_offset = lambda: 0  # The grant really passed.
    assert life.reap_running(m, HANDLE, dry_run=False)
    assert m.record(HANDLE)["state"] == "cleanup_pending"


def test_timer_thread_handles_unreachable_guest_while_work_lock_is_busy(previous, monkeypatch):
    from dot_bridge import compute_maintenance as timer, events

    s = previous()
    m = s.manager

    def no_answer(*a, **k):
        raise TimeoutError

    monkeypatch.setattr(end, "holdings", no_answer)
    monkeypatch.setattr(timer, "_in_timer", True)
    now = s.grant - 1800
    monkeypatch.setattr(time, "time", lambda: now)
    visits = timer.Visits(lambda: m)
    with m._operation(HANDLE):
        visits.begin_renewals(visits.leases(), now)
        thread = visits.renewals[HANDLE]
        thread.join(10)
        assert not thread.is_alive() and not thread.failed
    assert s.resumes == 1 and m.record(HANDLE)["state"] == "running"
    assert [
        e["subject"] for e in events.read(m.home, None, fitness=True) if e["kind"] == "machine.replaced_has_changes"
    ] == ["dev-old"]
    assert not visits.renewal_wanted(HANDLE, m.record(HANDLE), s.grant - 1800)


def test_previous_machine_does_not_suggest_another_batch(previous, monkeypatch):
    from dot_bridge import event_sources

    s = previous()
    member = s.manager.record(HANDLE)["compute"]
    member["speed"] = dict(at=s.now, boot="b", ratio=99, seconds=8)
    changes = event_sources.lease_changes(HANDLE, {}, member, s.now)
    assert not any(e[0] == "machine.unfit" for e in changes)
    from dot_bridge import compute_autostart

    monkeypatch.setattr(compute_autostart, "leases", lambda home: {HANDLE: {"compute": member, "state": "running"}})
    health = compute_autostart.timer_health(s.manager.home)
    assert health["leases"] == 1 and "unfit" not in health


@pytest.mark.parametrize(
    "outside,said",
    [
        (dict(paths=["/home/user/notes.txt", "/etc/app.conf"]), "~/notes.txt, /etc/app.conf"),
        (dict(stopped=["box (alpine:3)"]), "stopped container box (alpine:3)"),
        (dict(complete=False), "incomplete inspection"),
        ({}, None),
    ],
)
def test_the_last_look_compares_the_home_folder_and_etc(previous, monkeypatch, outside, said):
    """A file that only the previous machine has earns the one extension, and the text names it."""
    from dot_bridge import compute_replace_old as old

    s = previous()
    quiet_checks(monkeypatch)
    asked = []

    def look(manager, before, after, **kw):
        asked.append((before, after))
        return {**OUTSIDE, **outside}

    monkeypatch.setattr(compute_replace_left, "look", look)
    assert life.renew(s.manager, HANDLE, s.grant - 1800, 5400) == bool(said)
    assert asked == [(HANDLE, "new")] and s.resumes == int(bool(said))
    member = s.manager.record(HANDLE)["compute"]
    if said:
        assert said in old.status(member)["old_notice"]
        assert not life.renew(s.manager, HANDLE, s.grant - 100, 5400) and s.resumes == 1


def test_home_repository_with_unsaved_work_gets_a_guard(previous, monkeypatch):
    # A deleted tracked file leaves no file to compare against the new home.
    s = previous()
    quiet_checks(monkeypatch)
    monkeypatch.setattr(
        end.compute_unsaved,
        "look",
        lambda *a: dict(complete=True, data=[], repositories=[{"path": OUTSIDE["home"] + "/project", "dirty": True}]),
    )
    assert life.renew(s.manager, HANDLE, s.grant - 1800, 5400)
    assert s.resumes == 1


@pytest.mark.parametrize("winner", [{}, {"work": "b" * 64}])
def test_winner_deletions_and_edits_do_not_renew_the_source(previous, monkeypatch, winner):
    s = previous(renew_until_verified=True)
    quiet_checks(monkeypatch)
    monkeypatch.setattr(end.work, "inventory", lambda m, note, handle: note["files"] if handle == HANDLE else winner)
    assert not life.renew(s.manager, HANDLE, s.grant - 900)
    assert s.resumes == 0


def test_winner_home_edit_does_not_renew_the_source(previous, monkeypatch):
    s = previous(renew_until_verified=True)
    look = compute_replace_left.look
    quiet_checks(monkeypatch)
    name = OUTSIDE["home"] + "/notes"

    def ask(manager, handle, verb, *args, **kwargs):
        if handle == HANDLE:
            return dict(OUTSIDE, files={name: "first"})
        return {name: "edited"}

    monkeypatch.setattr(compute_replace_left, "ask", ask)
    monkeypatch.setattr(compute_replace_left, "look", look)
    row = s.manager.record(HANDLE)
    import hashlib, json

    row["compute"]["replacement_old"]["received_outside"] = [
        hashlib.sha256(json.dumps([name, "first"]).encode()).hexdigest()
    ]
    s.manager._store(HANDLE, row)
    assert not life.renew(s.manager, HANDLE, s.grant - 900)
    assert s.resumes == 0


@pytest.mark.parametrize("extra_seconds", [-1, 0, 3600])
def test_previous_disk_is_kept_if_the_winner_grant_ends_first(previous, monkeypatch, extra_seconds):
    real_copy = compute_replace_left.has_copy
    s = previous()
    m = s.manager
    quiet_checks(monkeypatch)
    note = m.record(HANDLE)["compute"]["replacement_old"]
    winner = dict(
        state="running",
        compute=dict(generation=note["new"], workspace_id=note["new_disk"], replacement_receipt=note["id"]),
    )
    record = m.record
    monkeypatch.setattr(m, "record", lambda h, **kw: winner if h == note["new"] else record(h, **kw))
    monkeypatch.setattr(compute_replace_left, "has_copy", real_copy)
    monkeypatch.setattr(
        compute_replace_left.compute_fleet_look, "on_machine", lambda *args: dict(exit_code=0, stdout=note["new_disk"])
    )
    deadline = life.grant_deadline
    monkeypatch.setattr(
        life, "grant_deadline", lambda m, row: s.grant + extra_seconds if row is winner else deadline(m, row)
    )
    assert life.renew(m, HANDLE, s.grant - 1800, 5400) == (extra_seconds <= 0)
    assert s.resumes == int(extra_seconds <= 0)


def test_retained_source_gets_another_grant_only_while_its_copy_is_unverified(previous, monkeypatch):
    from dot_bridge import compute_replace_old as old

    s = previous(renew_until_verified=True)
    quiet_checks(monkeypatch)
    readable = False
    monkeypatch.setattr(compute_replace_left, "has_copy", lambda *a, **kw: readable)
    for expected in (1, 2):
        deadline = s.grant
        assert life.renew(s.manager, HANDLE, deadline - 1800)
        assert s.resumes == expected
        assert not life.renew(s.manager, HANDLE, deadline - 1800)
    assert "still costs" in old.status(s.manager.record(HANDLE)["compute"])["old_notice"]
    readable = True
    assert not life.renew(s.manager, HANDLE, s.grant - 1800)
    assert s.resumes == 2
    assert s.manager.record(HANDLE)["compute"]["replacement_old"]["clean"] == s.grant


def test_timer_checks_the_winner_before_discounting_home_files(previous, monkeypatch):
    s = previous(renew_until_verified=True)
    row = s.manager.record(HANDLE)
    row["compute"]["replacement_old"]["files"] = {}
    s.manager._store(HANDLE, row)
    quiet_checks(monkeypatch)
    monkeypatch.setattr(compute_replace_left, "has_copy", lambda *a, **kw: False)
    monkeypatch.setattr(
        compute_replace_left,
        "look",
        lambda m, old, new, **kw: OUTSIDE if new else dict(OUTSIDE, paths=["/home/user/note"]),
    )
    assert life.renew(s.manager, HANDLE, s.grant - 1800)
    assert s.resumes == 1


def test_clean_early_scan_rechecks_each_grant_and_reports_late_path(previous, monkeypatch):
    from dot_bridge import compute_replace_old as old

    s = previous(renew_until_verified=True)
    quiet_checks(monkeypatch)
    assert not life.renew(s.manager, HANDLE, s.grant - 1800)
    assert not life.timer_renewal_due(s.manager.record(HANDLE), s.grant - 901, 0)
    monkeypatch.setattr(end.work, "inventory", lambda *args: {"late note": "c" * 64})
    for count in (1, 2):
        deadline = s.grant
        assert life.renew(s.manager, HANDLE, deadline - 900)
        view = old.status(s.manager.record(HANDLE)["compute"])
        assert "/workspace/late note" in view["old_notice"]
        assert view["old_renewals"] == count
        assert view["old_paid_seconds"] == count * 18000
    quiet_checks(monkeypatch)
    assert not life.renew(s.manager, HANDLE, s.grant - 900)
    assert not life.timer_renewal_due(s.manager.record(HANDLE), s.grant - 60, 0)


def test_login_by_source_handle_reports_move_and_late_file(previous):
    s = previous(renew_until_verified=True)
    row = s.manager.record(HANDLE)
    row["compute"]["replacement_old"].update(guard=s.grant, finding="workspace changed: /workspace/late")
    s.manager._store(HANDLE, row)
    said = []
    with life.warn_during_command(s.manager, HANDLE, said.append):
        pass
    assert len(said) == 1 and "compute ssh new" in said[0] and "/workspace/late" in said[0]


def test_old_client_extension_is_visible_without_inventing_a_count(previous):
    from dot_bridge import compute_replace_old as old

    s = previous(renew_until_verified=True)
    member = s.manager.record(HANDLE)["compute"]
    member["grant"] += 36 * 3600
    view = old.status(member)
    assert view["old_renewals"] is None
    assert view["old_paid_seconds"] == 36 * 3600
    assert "36 paid lease hours" in view["old_notice"] and "unknown" in view["old_notice"]


def test_final_source_hash_observes_a_save_during_winner_check(previous, monkeypatch):
    s = previous(renew_until_verified=True)
    quiet_checks(monkeypatch)
    files = {"work": "a" * 64}

    def winner(*args, **kwargs):
        files["late"] = "b" * 64
        return OUTSIDE

    monkeypatch.setattr(compute_replace_left, "look", winner)
    monkeypatch.setattr(end.work, "inventory", lambda *args: dict(files))
    assert life.renew(s.manager, HANDLE, s.grant - 900)
    assert "/workspace/late" in s.manager.record(HANDLE)["compute"]["replacement_old"]["finding"]


def test_missing_path_baseline_keeps_the_verified_change_name(previous, monkeypatch):
    from dot_bridge.errors import BridgeError

    s = previous(renew_until_verified=True)
    quiet_checks(monkeypatch)
    row = s.manager.record(HANDLE)
    row["compute"]["replacement_old"]["path_baseline"] = True
    s.manager._store(HANDLE, row)
    monkeypatch.setattr(
        end.work, "inventory", lambda m, i, h: dict(i["files"], late="b" * 64) if h == HANDLE else i["files"]
    )

    def absent(*args):
        raise BridgeError("Manifest unavailable", code="replacement_unverified")

    monkeypatch.setattr(end.work, "remote", absent)
    assert life.renew(s.manager, HANDLE, s.grant - 900)
    assert "/workspace/late" in s.manager.record(HANDLE)["compute"]["replacement_old"]["finding"]


@pytest.mark.parametrize("winner_verified", [False, True])
def test_list_names_newer_workspace_file_alongside_other_findings(previous, monkeypatch, winner_verified):
    from dot_bridge import compute_replace_old as old

    s = previous(renew_until_verified=True)
    quiet_checks(monkeypatch)
    monkeypatch.setattr(compute_replace_left, "has_copy", lambda *a, **kw: winner_verified)
    monkeypatch.setattr(compute_replace_left, "look", lambda *a, **kw: dict(OUTSIDE, paths=["/home/user/notes"]))
    monkeypatch.setattr(
        end.work, "inventory", lambda m, i, h: dict(i["files"], newer="f" * 64) if h == HANDLE else i["files"]
    )
    assert life.renew(s.manager, HANDLE, s.grant - 900)
    notice = old.status(s.manager.record(HANDLE)["compute"])["old_notice"]
    assert "/workspace/newer" in notice
    assert ("~/notes" if winner_verified else "no verified replacement disk") in notice


def test_timer_names_a_late_non_utf8_workspace_entry(previous, monkeypatch):
    from dot_bridge import compute_replace_old as old

    s = previous(renew_until_verified=True)
    inventory = end.work.inventory
    quiet_checks(monkeypatch)
    monkeypatch.setattr(end.work, "inventory", inventory)
    raw = "late-" + chr(0xDCFF)
    monkeypatch.setattr(
        end.work, "remote", lambda m, note, h, *args: {**note["files"], raw: "b" * 64} if h == HANDLE else note["files"]
    )
    assert life.renew(s.manager, HANDLE, s.grant - 900)
    notice = old.status(s.manager.record(HANDLE)["compute"])["old_notice"]
    assert r"late-\udcff" in notice and raw not in notice
