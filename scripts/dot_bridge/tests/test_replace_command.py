from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("words", [["dev"], ["--unfit"]])
def test_cli_replace_requires_explicit_target(words):
    from dot_bridge.cli import _build_parser

    parser = _build_parser()
    args = parser.parse_args(["compute", "replace", *words, "--json"])
    assert args.compute_action == "replace" and args.as_json
    for invalid in ([], ["dev", "--unfit"]):
        with pytest.raises(SystemExit):
            parser.parse_args(["compute", "replace", *invalid])


def test_unfit_with_healthy_leases_changes_and_leases_nothing(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as replace
    from dot_bridge.env_access import Environments

    manager = Environments(tmp_path, None, None)
    worker = "env-" + "1" * 32
    member = dict(schema=2, generation=worker, workspace_id="d", admission="admitted", alias="dev")
    manager._store(worker, dict(mode="draft", state="running", compute=member))
    monkeypatch.setattr(replace.candidates, "admit", lambda *a: pytest.fail("allocated"))
    before = manager.path.read_bytes()
    report, code = replace.command(manager, "--unfit", yes=True)
    assert code == 0 and report["machines"] == []
    assert manager.path.read_bytes() == before


def test_no_capacity_calls_no_admission(monkeypatch, tmp_path):
    from dot_bridge import compute_replace as replace

    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "leases.json", records=lambda: {})
    monkeypatch.setattr(replace, "snapshot", lambda *a, **kw: [dict(handle="old", alias="dev", generation="old")])
    monkeypatch.setattr(replace, "reserve", lambda m, item: item.update(outcome="no_free_configuration"))
    monkeypatch.setattr(replace.candidates, "admit", lambda *a: pytest.fail("allocated"))
    report, code = replace.command(manager, "dev", yes=True)
    assert code == 1
    assert report["machines"][0]["reason"] == "no_free_configuration"
    assert not report["machines"][0]["candidates"][0].get("handle")


@pytest.mark.parametrize("action,reason", [("copy", "lease_writer_active"), ("inspection", "lease_inspection_active")])
def test_an_active_source_is_kept_before_any_purchase(tmp_path, monkeypatch, action, reason):
    from dot_bridge import compute_replace as r, compute_writers
    from dot_bridge.env_access import Environments
    from dot_bridge.errors import BridgeError

    manager = Environments(tmp_path, None, None)
    worker = "env-" + "1" * 32
    member = dict(schema=2, generation=worker, workspace_id="d", admission="admitted", quiet_until=10**10)
    manager._store(worker, dict(mode="draft", state="running", compute=member))
    monkeypatch.setattr(r, "local", lambda *a: None)
    monkeypatch.setattr(r.compute_job, "ask", lambda *a: pytest.fail("probed during active source operation"))
    with compute_writers.activity(manager, worker, action):
        with pytest.raises(BridgeError) as exc:
            r.reserve(manager, dict(handle=worker, generation=worker, disk="d"))
        assert exc.value.code == reason


def test_unsupported_bindings_leave_other_replacements_available(monkeypatch, tmp_path):
    from dot_bridge import compute_replace as r
    from dot_bridge.errors import BridgeError

    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "leases.json", records=lambda: {})
    monkeypatch.setattr(r, "snapshot", lambda m, target, v: [dict(handle="old", alias=target, generation="old")])

    def unsupported(m, item):
        raise BridgeError("The lease has an enrolled tailnet name.", code="replacement_access_in_use")

    monkeypatch.setattr(r, "reserve", unsupported)
    report, code = r.command(manager, "first", yes=True)
    assert code == 1 and report["machines"][0]["state"] == "kept"
    report, code = r.command(manager, "second", yes=True)
    assert report["machines"][0]["name"] == "second"


def test_report_names_both_disks_after_the_name_moves():
    from dot_bridge import compute_replace as r

    item = dict(
        id="op",
        alias="work",
        handle="old",
        names=["spare"],
        candidates={"spare": {"handle": "new"}},
        stage="retire",
        winner="spare",
    )
    rows = {
        "old": {"compute": {"alias": "spare", "replacement_retire": "op"}},
        "new": {"compute": {"alias": "work", "replacement_receipt": "op"}},
    }
    found = r.machine(item, rows)
    assert found["source_name"] == "spare"
    assert found["candidates"] == [{"name": "work", "reserved_name": "spare", "handle": "new"}]


def test_unfit_retry_after_a_lost_no_better_receipt_never_buys_again(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as r

    old = {"compute": {"alias": "work", "speed": {"at": 42}}}
    manager = SimpleNamespace(
        path=tmp_path / "leases.json", home=tmp_path, records=lambda: {"old": old}, record=lambda h: old
    )
    snapshot = dict(handle="old", alias="work", generation="old", disk="disk", since=11)
    plan = r.Plan(tmp_path)
    data = plan.open("--unfit", lambda: [snapshot])
    item = data["sources"][0]
    item.update(outcome="no_better_machine", stage="complete", source_probe_at=42)
    data["finished"] = True
    plan.save(data)
    monkeypatch.setattr(r, "snapshot", lambda *a: [snapshot])
    monkeypatch.setattr(r, "reserve", lambda *a: pytest.fail("authorized the same batch a second time"))
    report, code = r.command(manager, "--unfit", yes=True)
    assert code == 1 and report["machines"][0]["reason"] == "no_better_machine"


def test_source_gone_while_waiting_does_not_block_other_swaps(tmp_path):
    from dot_bridge import compute_replace as r

    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "leases.json", record=lambda w: None, records=lambda: {})
    plan = r.Plan(tmp_path)
    plan.open("old", lambda: [dict(alias="old", handle="first", generation="first", disk="disk")])
    report, code = r.command(manager, "old", yes=True)
    assert code == 1 and report["machines"][0]["reason"] == "source_gone"
    assert plan.open("--unfit", lambda: [])["sources"] == []


def test_named_snapshot_uses_one_registry_generation():
    from dot_bridge import compute_replace as r

    first, second = ("env-" + c * 32 for c in "ab")

    def rows(a, b):
        return {
            handle: {"state": "running", "compute": dict(schema=2, alias=name, generation=handle, ttl_seconds=30)}
            for handle, name in [(first, a), (second, b)]
        }

    versions = iter([rows("work", "next"), rows("next", "work")])
    found = r.snapshot(SimpleNamespace(records=lambda: next(versions)), "work")
    assert [s["handle"] for s in found] == [first]


def test_alias_moved_before_reserve_cannot_spend_slots(monkeypatch):
    from dot_bridge import compute_replace as r
    from dot_bridge.errors import BridgeError

    old = "env-" + "a" * 32
    manager = SimpleNamespace(
        record=lambda w: {
            "state": "running",
            "compute": dict(generation=old, workspace_id="disk", admitted_at=1, alias="another"),
        }
    )
    monkeypatch.setattr(r, "local", lambda *a: None)
    monkeypatch.setattr(r.end.compute_writers, "activity", lambda *a: pytest.fail("started the old operation"))
    with pytest.raises(BridgeError, match="name"):
        r.reserve(manager, dict(handle=old, generation=old, disk="disk", alias="work"))


def test_preview_neither_opens_a_journal_nor_orders_an_enrollment(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as replace
    from dot_bridge.cli import _build_parser

    args = _build_parser().parse_args(["compute", "replace", "dev", "--dry-run"])
    assert args.dry_run
    item = dict(handle="old", alias="dev")
    monkeypatch.setattr(replace, "snapshot", lambda *a: [item])
    member = dict(group={"name": "team"}, guest_node={"hostname": "public"}, shares={"receiver": {"until": 10**12}})
    monkeypatch.setattr(replace.tailnet.guest, "workers", lambda *a: SimpleNamespace(require_api=lambda: None))
    monkeypatch.setattr(replace.tailnet, "describe", lambda *a: dict(name="guest", dns_label="public"))
    manager = SimpleNamespace(path=tmp_path / "leases.json", record=lambda h: {"compute": member})
    report, code = replace.command(manager, "dev", dry_run=True)
    shown = replace.display(report)
    assert code == 1 and all(word in shown for word in ("dev.dbr", "public", "team", "--off", "seconds"))
    assert not list(tmp_path.iterdir())


def test_preview_after_alias_move_reads_the_saved_step_without_reselecting(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as replace

    plan = replace.Plan(tmp_path)
    data = plan.open("dev", lambda: [dict(handle="old", alias="dev")])
    item = data["sources"][0]
    item.update(
        stage="claim", winner=item["names"][0], tailnet=dict(name="guest", dns_label="public"), group=dict(name="team")
    )
    item["candidates"][item["winner"]] = {"handle": "new"}
    plan.save(data)
    before = plan.path.read_bytes()
    manager = SimpleNamespace(
        path=tmp_path / "leases.json", record=lambda h: {"compute": {"alias": "spare" if h == "old" else "dev"}}
    )
    monkeypatch.setattr(replace, "snapshot", lambda *a: pytest.fail("selected a fresh source"))
    report, code = replace.command(manager, "dev", dry_run=True)
    machine = report["machines"][0]
    assert (
        code == 0
        and machine["resume_stage"] == "claim"
        and machine["source"] == "old"
        and machine["replacement"] == "new"
    )
    assert all(word in machine["detail"] for word in ("already", "public", "team"))
    assert plan.path.read_bytes() == before


def test_a_refusal_before_any_purchase_frees_the_journal(monkeypatch, tmp_path):
    from dot_bridge import compute_replace as r
    from dot_bridge.errors import BridgeError

    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "leases.json", records=lambda: {}, record=lambda h: None)
    monkeypatch.setattr(r, "snapshot", lambda m, target, v: [dict(handle="old", alias=target, generation="old")])
    wait = ["job", "wait", "old", "build"]

    def busy(m, item):
        raise BridgeError("These jobs still run: build.", code="job_runs", details={"wait": wait})

    monkeypatch.setattr(r, "reserve", busy)
    report, code = r.command(manager, "first", yes=True)
    machine = report["machines"][0]
    assert code == 1 and machine["state"] == "kept" and machine["reason"] == "job_runs"
    assert machine["next_argv"][-4:] == wait
    report, code = r.command(manager, "second", yes=True)
    assert report["machines"][0]["name"] == "second"


@pytest.mark.parametrize("step", ["workspace_idle", "inventory"])
def test_an_editor_or_a_special_file_is_found_before_any_purchase(monkeypatch, step):
    """Seen live: an open editor was found only after four candidates had been leased, measured and set up."""
    from contextlib import nullcontext
    from dot_bridge import compute_replace as r
    from dot_bridge.errors import BridgeError

    row = {"state": "running", "compute": dict(alias="work", admission="admitted")}
    monkeypatch.setattr(r, "local", lambda *a: None)
    monkeypatch.setattr(r, "was_admitted", lambda row: True)
    monkeypatch.setattr(r.end, "identity", lambda *a: row["compute"])
    monkeypatch.setattr(r.end, "holdings", lambda *a: None)
    monkeypatch.setattr(r.end.compute_writers, "activity", lambda *a, **k: nullcontext())
    monkeypatch.setattr(r.compute_configurations, "places", lambda m: pytest.fail("went on to the purchase"))
    monkeypatch.setattr(r, "answers", lambda *a: True)
    for name in ("workspace_idle", "require_movable", "inventory"):
        monkeypatch.setattr(r.work, name, lambda *a: None)

    def refuse(manager, item, *rest):
        raise BridgeError("process 7", code="lease_writer_active")

    monkeypatch.setattr(r.work, step, refuse)
    with pytest.raises(BridgeError, match="process 7"):
        r.reserve(SimpleNamespace(record=lambda h: row), dict(handle="old", generation="old", disk="d", alias="work"))


def test_the_long_steps_are_told_while_they_run(tmp_path, monkeypatch):
    """Seen live: ten minutes and more without one word, with four paid machines behind it."""
    from dot_bridge import compute_replace as r

    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "leases.json", records=lambda: {}, record=lambda h: None)
    monkeypatch.setattr(r, "snapshot", lambda *a: [dict(handle="old", alias="dev", generation="old")])
    monkeypatch.setattr(r, "reserve", lambda *a: None)

    def admit(m, item, save, say):
        item["outcome"] = "no_capacity"

    monkeypatch.setattr(r.candidates, "admit", admit)
    said = []
    r.command(manager, "dev", yes=True, say=said.append)
    assert said[0].startswith("dev: looking") and "paid from now on" in said[1]
    assert not any("setup" in text for text in said)


def test_a_login_to_the_candidate_ends_the_attempt_and_frees_the_journal(tmp_path, monkeypatch):
    """Seen live: the conflict message asked to inspect the files, and the login took the candidate for good."""
    from contextlib import nullcontext
    from dot_bridge import compute_replace as r

    member = dict(alias="slot", generation="new", workspace_id="d", replacement_id="x", fleet_was={"list": "x"})
    rows = {"new": dict(state="running", compute=member), "old": dict(state="running", compute=dict(workspace_id="o"))}
    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "l.json", records=lambda: rows, record=rows.get)
    monkeypatch.setattr(r, "snapshot", lambda m, target, v: [dict(handle="old", alias=target, generation="old")])
    plan = r.Plan(tmp_path)
    data = plan.open("dev", lambda: [dict(handle="old", alias="dev", generation="old", disk="o", target="dev")])
    slot = {"slot": {"handle": "new", "disk": "d"}}
    data["sources"][0].update(stage="copy", winner="slot", names=["slot", "b", "c", "e"], candidates=slot)
    plan.save(data)
    monkeypatch.setattr(r.work, "copy", lambda m, item, save, **k: r.work.recorded_disk(m, item, "new"))
    monkeypatch.setattr(r.end, "exclusion", lambda *a: nullcontext())
    monkeypatch.setattr(r.end, "holdings", lambda *a: None)
    monkeypatch.setattr(r.work, "workspace_idle", lambda *a: None)
    report, code = r.command(manager, "dev", yes=True)
    found = report["machines"][0]
    assert code == 1 and found["state"] == "kept" and "compute down slot" in found["detail"]
    monkeypatch.setattr(r, "reserve", lambda m, item: item.update(outcome="no_free_configuration"))
    assert r.command(manager, "another", yes=True)[0]["machines"][0]["name"] == "another"


@pytest.mark.parametrize("change", [None, "measured", "unfit"])
def test_a_name_can_be_replaced_a_second_time(tmp_path, monkeypatch, change):
    """Seen live: the receipt of the first replacement answered "done" for ever, and nothing was replaced."""
    from dot_bridge import compute_replace as r

    member = dict(alias="dev", generation="new", replacement_receipt="x", speed={"at": 5})
    rows = {"new": dict(state="running", compute=member)}
    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "l.json", records=lambda: rows, record=rows.get)
    monkeypatch.setattr(r, "snapshot", lambda m, target, v: [dict(handle="new", alias=target, generation="new")])
    monkeypatch.setattr(r.compute_session, "resolve_handle", lambda *a: "new")
    monkeypatch.setattr(r.compute_fitness, "verdict", lambda m, now: {"causes": {}} if change == "unfit" else None)
    monkeypatch.setattr(r.end, "retire", lambda *a: None)
    plan = r.Plan(tmp_path)
    data = plan.open("dev", lambda: [dict(handle="old", alias="dev", target="dev", end_old=True)])
    item = data["sources"][0]
    item.update(id="x", stage="retire", winner="slot", candidates={"slot": {"handle": "new"}})
    r.proceed(manager, plan, data, item)
    data["finished"] = True
    plan.save(data)
    if change == "measured":
        member["speed"] = {"at": 9}
    started = []
    monkeypatch.setattr(r, "reserve", lambda m, i: started.append(1) or i.update(outcome="no_free_configuration"))
    r.command(manager, "dev", yes=True)
    assert bool(started) == bool(change)


@pytest.mark.parametrize("phase", ["offline", "refused port", "went wrong"])
def test_a_machine_that_does_not_answer_is_kept_and_the_person_told(tmp_path, monkeypatch, phase):
    """A real case: 503 and environment_offline, then no SSH server, then "Something went wrong" to each command."""
    from contextlib import nullcontext
    from dot_bridge import compute_fitness, compute_lifecycle as life, compute_replace as r
    from dot_bridge.errors import AsbRpcError, CloudEnvOfflineError

    failure = {
        "offline": CloudEnvOfflineError("environment_offline: Environment is not connected", status_code=409),
        "refused port": CloudEnvOfflineError("its SSH server is not running", status_code=409),
        "went wrong": AsbRpcError("Something went wrong. Request ID: x", status_code=500),
    }[phase]
    member = dict(schema=2, alias="dev", generation="old", workspace_id="d", admission="admitted", admitted_at=1)
    member.update(grant=2_000_000_000, checkpoint={"verified_at": 1_900_000_000})
    row = dict(state="running", mode="draft", environment_id="e", compute=member)
    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "l", record=lambda h: row, records=lambda: {"old": row})

    def no_answer(*a, **k):
        raise failure

    monkeypatch.setattr(r.work.compute_fleet_look, "on_machine", no_answer)
    monkeypatch.setattr(r, "local", lambda *a: None)
    monkeypatch.setattr(r.end.compute_writers, "activity", lambda *a, **k: nullcontext())
    monkeypatch.setattr(r.candidates, "admit", lambda *a: pytest.fail("leased a candidate for nothing"))
    source = dict(handle="old", alias="dev", generation="old", disk="d")
    monkeypatch.setattr(r, "snapshot", lambda *a: [dict(source)])
    assert life.out_of_reach(failure) and compute_fitness.verdict(member, 1_900_000_100) is None
    for yes in (False, True):
        report, code = r.command(manager, "dev", yes=yes)
        found = report["machines"][0]
        assert code == 1 and found["reason"] == "replacement_unverified"
        for part in (
            "dev does not answer",
            "nothing was ended",
            "2033-05-18",
            "2030-03-17",
            "neither pushed nor saved",
        ):
            assert part in found["detail"]
        assert "repeat with --yes" not in found["detail"]
    assert member["alias"] == "dev" and row["state"] == "running"


@pytest.mark.parametrize("end_old", [True, False])
def test_the_previous_machine_can_end_when_the_new_one_is_gone(tmp_path, monkeypatch, end_old):
    """Seen live: down sent the person to replace, and replace missed the new machine. Nobody could end the old one."""
    from dot_bridge import compute_draft, compute_fleet_look, compute_replace as r

    member = dict(alias="slot" if end_old else "dev-old", generation="old", replacement_retire="op")
    member.update(schema=compute_draft.REPLACEMENT_SOURCE, replacement_access="dev", replacement_door={"pair": 1})
    if not end_old:
        member["replacement_old"] = {"id": "op", "handle": "old"}
    rows = {"old": dict(state="running", compute=member)}
    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "l.json", records=lambda: rows, record=rows.get)
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(member) or rows[h])
    monkeypatch.setattr(r.compute_session, "write_ssh_names", lambda *a: None)
    monkeypatch.setattr(r, "snapshot", lambda m, target, v: [dict(handle="old", alias=target, generation="old")])
    plan = r.Plan(tmp_path)
    data = plan.open("dev", lambda: [dict(handle="old", alias="dev", target="dev", end_old=end_old)])
    data["sources"][0].update(id="op", stage="retire" if end_old else "doors", winner="slot")
    data["sources"][0]["candidates"] = {"slot": {"handle": "new", "disk": "d"}}
    plan.save(data)
    report, code = r.command(manager, "dev", yes=True, end_old=end_old)
    name = "dev" if end_old else "dev-old"
    assert code == 1 and f"compute down {name} ends it" in report["machines"][0]["detail"]
    assert member["alias"] == name and member["schema"] == compute_draft.SCHEMA
    assert not {"replacement_access", "replacement_retire", "replacement_door"} & member.keys()
    assert r.Plan(tmp_path).open("another", lambda: [])["sources"] == []


@pytest.mark.parametrize(
    "stage,committed",
    [
        *((stage, False) for stage in ("setup", "copy", "trial", "inspect", "handover")),
        *((stage, True) for stage in ("handover", "publish", "park", "claim", "doors", "withdraw", "retire")),
    ],
)
def test_winner_gone_before_journal_ack(tmp_path, monkeypatch, stage, committed):
    from dot_bridge import compute_replace as swap, compute_fleet_look
    from dot_bridge.errors import BridgeError

    plan = swap.Plan(tmp_path)
    data = plan.open("work", lambda: [dict(handle="old", alias="work", end_old=True)])
    item = data["sources"][0]
    slot = item["names"][0]
    item.update(stage=stage, winner=slot, candidates={slot: dict(handle="new")})
    plan.save(data)
    member = dict(alias="work", generation="old")
    if committed:
        member.update(alias=slot, replacement_retire=item["id"], replacement_access="work")
    rows = {"old": dict(state="running", compute=member)}
    manager = SimpleNamespace(
        released_status=lambda h: None, home=tmp_path, path=tmp_path / "leases", records=lambda: rows, record=rows.get
    )
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(member) or rows[h])
    monkeypatch.setattr(swap.compute_session, "write_ssh_names", lambda *a: None)

    def missing(*a):
        raise BridgeError("Disk missing", code="replacement_disk_changed")

    monkeypatch.setattr(swap.work, "copy", missing)
    monkeypatch.setattr(swap.end, "exclusion", missing)
    report, code = swap.command(manager, "work", yes=True, end_old=True)
    assert code and report["machines"][0]["stage"] == "complete"
    assert member["alias"] == "work" and "replacement_retire" not in member
    assert plan.open("other", lambda: [])["sources"] == []


def test_silent_preview_after_interruption_shows_paid_handles(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as swap, compute_replace_left as left

    plan = swap.Plan(tmp_path)
    data = plan.open("work", lambda: [dict(handle="old", alias="work")])
    item = data["sources"][0]
    item.update(stage="measure", candidates={item["names"][0]: {"handle": "paid"}})
    plan.save(data)
    rows = {"old": dict(state="running", compute=dict(alias="work"))}
    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "leases", record=rows.get, records=lambda: rows)

    def silent(*a):
        raise TimeoutError

    monkeypatch.setattr(left, "look", silent)
    monkeypatch.setattr(swap, "answers", lambda *a: False)
    report, code = swap.command(manager, "work", dry_run=True)
    text = swap.display(report)
    assert code and "paid" in text and "Nothing was leased" not in text and "billing" in text


def test_repeating_completed_alias_on_second_pc_does_not_buy_again(tmp_path):
    from dot_bridge import compute_replace as swap
    from dot_bridge.errors import BridgeError
    from dot_bridge.env_access import Environments

    m = Environments(tmp_path, None, None)
    handle = "env-" + "1" * 32
    member = dict(
        schema=2,
        generation=handle,
        workspace_id="d",
        alias="work",
        admission="admitted",
        grant=2_000_000_000,
        service_allocated_at=1,
        ttl_seconds=86400,
        replacement_receipt="a" * 24,
    )
    m._store(handle, dict(mode="draft", state="running", compute=member))
    with pytest.raises(BridgeError, match=handle) as error:
        swap.snapshot(m, "work")
    assert error.value.code == "replacement_pending"
    assert swap.snapshot(m, handle)[0]["handle"] == handle


def test_confirmed_deleted_disk_can_be_replaced_once_without_contacting_it(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as swap
    from dot_bridge.env_access import Environments

    old, new = ("env-" + digit * 32 for digit in "ab")
    manager = Environments(tmp_path, None, None)
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    receipt = dict(worker=old, status="released", phase="deleted", replacement_template={"alias": "work"})
    monkeypatch.setattr(manager, "released_status", lambda worker: receipt if worker == old else None)
    monkeypatch.setattr(swap, "answers", lambda *a: pytest.fail("contacted the deleted disk"))
    calls = []

    def launch(m, args):
        assert args.ttl == "2h" and args.plain
        calls.append(args.name)
        args.on_compute_claim(new)
        m._store(
            new,
            dict(
                mode="draft",
                state="running",
                compute=dict(
                    generation=new,
                    workspace_id="new-disk",
                    schema=2,
                    alias=args.name,
                    fleet=args.fleet,
                    replacement_id=args.replacement_id,
                    admission="admitted",
                ),
            ),
        )
        return {}, 0

    def change(m, handle, edit):
        row = m.record(handle)
        edit(row["compute"])
        m._store(handle, row)
        return row

    monkeypatch.setattr(swap.candidates.compute_admission, "launch", launch)
    monkeypatch.setattr(swap.work.compute_fleet_look, "change", change)
    report, code = swap.command(manager, old, dry_run=True)
    assert not code and "1 machine" in swap.display(report) and not calls
    scoped, code = swap.command(manager, old, dry_run=True, visible={old})
    assert not code and scoped == report
    for _ in range(2):
        report, code = swap.command(manager, old, yes=True)
        machine = report["machines"][0]
        assert not code and machine["replacement"] == new and "saved" in machine["detail"]
    assert calls == ["work"] and "fleet" not in manager.record(new)["compute"]


def test_unfit_resume_corrects_setup_only_on_failed_member(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as swap

    manager = SimpleNamespace(
        home=tmp_path, path=tmp_path / "leases.json", records=lambda: {}, record=lambda h: {"compute": {}}
    )
    plan = swap.Plan.for_target(tmp_path, "--unfit")
    previous = dict(name="setup.sh", digest="a" * 64, timeout=None)
    data = plan.open(
        "--unfit", lambda: [dict(handle=h, alias=h, requested_setup=previous) for h in ("first", "second")]
    )
    finished, failed = data["sources"]
    finished.update(stage="complete", outcome="no_better_machine")
    failed.update(stage="copy", setup_failed=True, winner="slot", candidates={"slot": {"handle": "new"}})
    plan.save(data)
    script = tmp_path / "setup.sh"
    script.write_bytes(b"exit 0")
    monkeypatch.setattr(swap.work, "source_lost", lambda *a: False)
    seen = []

    def proceed(manager, plan, data, item, say):
        if item["stage"] != "complete":
            seen.append((item["handle"], plan.setup_script))
            item.update(stage="complete", outcome="no_better_machine")

    monkeypatch.setattr(swap, "proceed", proceed)
    swap.command(manager, "--unfit", yes=True, setup_file=script)
    assert seen == [("second", b"exit 0")]
    done, retried = plan.read()["sources"]
    assert done["requested_setup"] == previous != retried["requested_setup"]


@pytest.mark.parametrize("requested", [False, True])
def test_setup_progress_matches_actual_dispatch(monkeypatch, requested):
    from contextlib import nullcontext
    from dot_bridge import compute_replace as swap

    item = dict(
        stage="setup", handle="source", setup="original", requested_setup={"timeout": None} if requested else None
    )
    manager = SimpleNamespace(record=lambda h: {})
    messages = []
    plan = SimpleNamespace(
        setup_script=b"exit 0",
        save=lambda data: None,
        advance=lambda data, item: item.update(stage="copy" if item["stage"] == "setup" else "complete"),
    )
    monkeypatch.setattr(swap.end, "exclusion", lambda *a: nullcontext())
    monkeypatch.setattr(swap.end, "holdings", lambda *a: None)
    monkeypatch.setattr(swap.work, "workspace_idle", lambda *a: None)
    monkeypatch.setattr(swap.work, "copy", lambda *a: messages.append("copied"))
    monkeypatch.setattr(swap.work, "requested_setup", lambda *a: messages.append("started"))
    swap.advance(manager, plan, {}, item, messages.append)
    progress = "source: " + swap.STEPS["setup"]
    assert messages.count(progress) == int(requested)
    if requested:
        assert messages[-3:] == ["copied", progress, "started"]


def test_clone_reservation_allows_work(monkeypatch):
    from contextlib import nullcontext
    from dot_bridge import compute_replace as r

    row = {"state": "running", "compute": dict(alias="work")}
    for mod, name, value in [
        (r, "local", None),
        (r, "was_admitted", True),
        (r.end, "identity", row["compute"]),
        (r.end, "holdings", None),
        (r, "answers", True),
        (r.compute_configurations, "places", dict(free=0)),
    ]:
        monkeypatch.setattr(mod, name, lambda *a, result=value: result)
    monkeypatch.setattr(r.work, "workspace_idle", lambda *a: pytest.fail("workspace veto"))

    def active(manager, worker, action, **kw):
        assert action != "inspection"
        return nullcontext()

    monkeypatch.setattr(r.end.compute_writers, "activity", active)
    r.reserve(
        SimpleNamespace(record=lambda h: row),
        dict(operation="clone", handle="old", generation="old", disk="d", alias="work"),
    )
