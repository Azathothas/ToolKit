import pytest

from dot_bridge.errors import BridgeError


def sample(cpu, rate=10, *, failed=0, asked=8):
    return dict(
        seconds=cpu,
        network=dict(asked=asked, failed=failed, slow=0),
        download=dict(mb_s=rate, state="complete", target="a"),
        boot="boot",
    )


def test_select_uses_clear_improvement_and_clean_results():
    from dot_bridge.compute_replace_candidates import select

    source = sample(4)
    candidates = {"a": sample(3.8), "b": sample(1, failed=1), "c": sample(2, asked=0)}
    assert select(source, candidates, {}) is None
    candidates.update(d=sample(2), e=sample(1))
    assert select(source, candidates, {}) == "e"
    candidates.update(f=sample(3, 30), g=sample(2, 30))
    assert select(source, candidates, {"download": {}}) == "g"


def test_candidate_recovery_does_not_adopt_by_alias():
    from dot_bridge.compute_replace_candidates import owned

    row = dict(compute=dict(alias="spare", fleet="someone"))
    with pytest.raises(BridgeError, match="Another"):
        owned({"handle": row}, "spare", "ours")
    row["compute"].update(fleet="ours", replacement_id="ours")
    assert owned({"handle": row}, "spare", "ours") == "handle"


def test_partial_https_evidence_cannot_win():
    from dot_bridge.compute_replace_candidates import select

    assert select(sample(4, asked=6), {"short": sample(1, asked=1)}, {}) is None


def test_binding_survives_lost_create_and_missing_local_row(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as candidates

    source = dict(compute={"ttl_seconds": 3600})
    m = SimpleNamespace(record=lambda w: source, records=lambda: {})
    item = dict(handle="old", id="op", names=["spare"], candidates={}, deadline=10**10)
    writes = []

    def launch(m, args):
        assert callable(args.on_compute_claim)
        args.on_compute_claim("first")
        assert writes[-1] == "first"
        raise KeyboardInterrupt

    monkeypatch.setattr(candidates.compute_admission, "launch", launch)
    persist = lambda: writes.append(item["candidates"]["spare"]["handle"])
    with pytest.raises(KeyboardInterrupt):
        candidates.admit(m, item, persist)
    monkeypatch.setattr(candidates.compute_admission, "launch", lambda *a: pytest.fail("dispatched twice"))
    with pytest.raises(BridgeError, match="changed"):
        candidates.admit(m, item, persist)


def test_confirmed_start_resumes_same_handle_before_admission(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from contextlib import nullcontext
    from dot_bridge import compute_replace_candidates as candidates, compute_draft

    worker = "env-" + "b" * 32
    row = {
        "state": "starting",
        "compute": {
            "generation": worker,
            "replacement_id": "op",
            "fleet": "op",
            "alias": "spare",
            "response": {"draft_id": "asdraft_ok", "environment_id": "env_ok"},
        },
    }
    finished = []
    manager = SimpleNamespace(
        record=lambda w: row,
        _operation=lambda w: nullcontext(),
        _reservation=lambda r: None,
        _stop_request=lambda w: tmp_path / "stop",
        _store=lambda w, r: None,
        _ready_container=lambda *a, **kw: finished.append(a),
    )
    monkeypatch.setattr(compute_draft, "local", lambda *a: None)
    monkeypatch.setattr(compute_draft, "identities", lambda r: ("asdraft_ok", "env_ok"))
    candidates.resume_start(manager, worker, "spare", "op")
    assert row["state"] == "running" and row["environment_id"] == "env_ok" and len(finished) == 1


def test_a_second_confirmed_fault_cannot_be_ignored():
    from dot_bridge.compute_replace_candidates import select

    causes = {"network": {}, "download": {}, "slow": {}}
    candidates = {"still_slow": sample(5, 30), "still_bad_download": sample(1, 5)}
    assert select(sample(4, 10), candidates, causes) is None
    candidates["recovered"] = sample(2, 20)
    assert select(sample(4, 10), candidates, causes) == "recovered"


def test_a_spare_taken_by_name_is_reported_and_kept(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as c

    item = dict(id="op", winner="selected", candidates={"unused": {"handle": "spare"}})
    row = dict(compute={"replacement_id": "op", "fleet_was": {"list": "op"}})
    m = SimpleNamespace(record=lambda h: row)
    monkeypatch.setattr(c.compute_fleet, "end_one", lambda *a: pytest.fail("attempted retirement"))
    c.spares(m, item, lambda: None)
    assert item["candidates"]["unused"].get("kept") and not item["candidates"]["unused"].get("ended")


def test_unconfirmed_create_enters_guarded_cleanup_without_another_start(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as c

    row = dict(
        state="starting",
        create_intent=True,
        compute={"request": {"start_thread": False}, "alias": "spare", "replacement_id": "op", "fleet": "op"},
    )
    item = dict(handle="old", id="op", candidates={"spare": {"handle": "candidate"}}, names=["spare"], deadline=10**10)
    m = SimpleNamespace(
        records=lambda: {"candidate": row}, record=lambda h: row if h == "candidate" else dict(compute={})
    )
    monkeypatch.setattr(c.compute_admission, "launch", lambda *a: pytest.fail("another create"))
    c.admit(m, item, lambda: None)
    assert item["outcome"] == "candidate_unconfirmed"


def test_a_smaller_guest_is_not_a_same_kind_replacement():
    from dot_bridge.compute_replace_candidates import same_kind

    src = dict(
        guest_options={"net": "podnet", "persistent": False},
        guest_allocation={"cpus": 4, "mem_mib": 20480, "disk_bytes": 30000000000},
        machine={"image_bytes": 40000000000},
    )
    new = dict(src, machine={}, guest_allocation=dict(src["guest_allocation"]))
    assert not same_kind(src, new)
    new["guest_allocation"]["disk_bytes"] = 40000000000
    assert same_kind(src, new)
    new["guest_allocation"]["cpus"] = 2
    assert not same_kind(src, new)
    assert not same_kind(src, {})


def test_guest_without_recorded_enrollment_keeps_optional_admission(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as candidates

    source = dict(
        guest_options=dict(net="podnet", ram_percent=80), guest_allocation=dict(cpus=1, mem_mib=100, disk_bytes=1)
    )
    dest = dict(source, guest_options=dict(source["guest_options"], persistent=False, enrollment_optional=True))
    monkeypatch.setattr(candidates.look, "on_machine", lambda *args: {"exit_code": 0, "stdout": "ready"})
    assert candidates.same_kind(source, dest)
    manager = SimpleNamespace(records=lambda: {}, record=lambda h: {"compute": source})
    item = dict(handle="old", names=["candidate"], candidates={}, id="op", deadline=1000)

    class Checked(Exception):
        pass

    def launch(manager, args):
        assert args.persistent_tailnet is False
        raise Checked()

    monkeypatch.setattr(candidates.compute_admission, "launch", launch)
    with pytest.raises(Checked):
        candidates.admit(manager, item, lambda: None)


def test_the_four_candidates_start_side_by_side(monkeypatch):
    """Seen live: ten minutes for one guest, so four in turn made the source wait for forty."""
    import threading
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as candidates
    from dot_bridge.errors import BridgeError

    names = ["a", "b", "c", "d"]
    together = threading.Barrier(4, timeout=5)
    receipts = []

    def launch(manager, args):
        args.on_compute_claim("env-" + args.name)
        together.wait()  # Breaks unless all four are here at the same time.
        raise BridgeError("refused " + args.name, code="allocation_refused")

    monkeypatch.setattr(candidates.compute_admission, "launch", launch)
    m = SimpleNamespace(records=lambda: {}, record=lambda h: dict(compute={"ttl_seconds": 3600}))
    item = dict(handle="old", id="op", names=names, candidates={}, deadline=10**10)
    with pytest.raises(BridgeError, match="refused a"):
        candidates.admit(m, item, lambda: receipts.append({n: s.get("handle") for n, s in item["candidates"].items()}))
    assert receipts[-1] == {n: "env-" + n for n in names}


def test_a_refused_start_of_a_candidate_says_why(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as candidates
    from dot_bridge.errors import BridgeError

    refusal = dict(reason="environment_unverified", detail="Stale or foreign compute publication: make it again.")
    monkeypatch.setattr(candidates.compute_admission, "launch", lambda manager, args: (refusal, 1))
    m = SimpleNamespace(records=lambda: {}, record=lambda h: dict(compute={"ttl_seconds": 3600}))
    item = dict(handle="old", id="op", names=["a"], candidates={}, deadline=10**10)
    with pytest.raises(BridgeError, match="Stale or foreign compute publication: make it again. Resume") as refused:
        candidates.admit(m, item, lambda: None)
    assert refused.value.code == "environment_unverified"


def test_a_lost_candidate_stops_the_batch_before_the_other_starts(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as candidates

    monkeypatch.setattr(candidates.compute_admission, "launch", lambda *a: pytest.fail("paid for one more"))
    m = SimpleNamespace(
        released_status=lambda h: None, records=lambda: {}, record=lambda h: dict(compute={}) if h == "old" else None
    )
    item = dict(handle="old", id="op", names=["a", "b"], candidates={"b": {"handle": "ended"}}, deadline=10**10)
    candidates.admit(m, item, lambda: None)
    assert item["outcome"] == "candidate_unconfirmed" and item["candidates"]["b"]["unconfirmed"]


def test_an_address_that_refuses_everybody_rules_out_no_candidate():
    """Seen live: the standard address answered each machine with 403, so no candidate was ever clean and every
    replacement ended with "no better machine"."""
    from dot_bridge.compute_replace_candidates import select

    def refused(cpu, code="403"):
        found = sample(cpu, 1)
        found["download"].update(state="unavailable", code=code, mb_s=None)
        return found

    assert select(refused(4), {"good": refused(1)}, {"slow": {}}) == "good"
    assert select(refused(4), {"good": refused(1)}, {}) == "good"
    assert select(refused(4), {"good": refused(1)}, {"download": {}}) is None
    assert select(sample(4, 10), {"bad": refused(1)}, {"slow": {}}) is None
    assert select(refused(4, "transport"), {"bad": refused(1, "transport")}, {"slow": {}}) is None


def test_the_comparison_expects_what_the_measurement_asks(monkeypatch):
    """Seen live on the joined branch: a measurement asks 216 times, the comparison wanted exactly 6 answers. So no
    candidate was ever clean, and each replacement ended with no better machine."""
    from types import SimpleNamespace
    from dot_bridge import compute_network, compute_replace_candidates as candidates

    asked = compute_network.MEASURE_REQUESTS
    member = dict(alias="dev")
    manager = SimpleNamespace(record=lambda h: {"compute": member}, records=lambda: {})

    def measure(manager, handle, *a):
        speed = sample(4 if handle == "old" else 1, 10)
        speed["network"] = dict(asked=asked, failed=int(handle == "new"), slow=0)
        return handle, speed

    monkeypatch.setattr(candidates.look, "measure", measure)
    monkeypatch.setattr(candidates.compute_fitness, "assess", lambda *a, **k: {})
    monkeypatch.setattr(candidates, "same_kind", lambda *a: True)
    item = dict(handle="old", candidates={"slot": {"handle": "new"}})
    candidates.measure(manager, item)
    assert item["winner"] == "slot"
    assert not candidates.clean(dict(sample(1, 10), network=dict(asked=asked, failed=9, slow=0)), asked)
    assert not candidates.clean(dict(sample(1, 10), network=dict(asked=6, failed=0, slow=0)), asked)


def test_interrupted_start_cannot_rewrite_a_later_receipt(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as c

    late, writes = [], []

    def interrupt(call, names, *args, **kwargs):
        late.append(lambda: call(names[0]))
        raise KeyboardInterrupt

    def launch(manager, args):
        args.on_compute_claim("late")
        writes.append("dispatch")

    monkeypatch.setattr(c.look, "side_by_side", interrupt)
    monkeypatch.setattr(c.compute_admission, "launch", launch)
    manager = SimpleNamespace(record=lambda h: dict(compute={}), records=lambda: {})
    item = dict(handle="old", id="op", names=["slot"], candidates={}, deadline=10**10)
    with pytest.raises(KeyboardInterrupt):
        c.admit(manager, item, lambda: writes.append("save"))
    late[0]()
    assert writes == []


@pytest.mark.parametrize("stage", ["admit", "measure"])
@pytest.mark.parametrize("taken", [True, False])
def test_unavailable_candidate_still_settles_the_paid_batch(monkeypatch, stage, taken):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as c

    rows = {
        "old": dict(compute={}),
        "other": dict(state="running", compute=dict(alias="b", replacement_id="op", fleet="op")),
    }
    if taken:
        rows["used"] = dict(state="running", compute=dict(alias="a", replacement_id="op", fleet_was={"list": "op"}))
    manager = SimpleNamespace(
        record=rows.get, records=lambda: rows, released_status=lambda h: dict(status="released", replacement_id="op")
    )
    item = dict(
        handle="old",
        id="op",
        names=["a", "b"],
        candidates={"a": dict(handle="used", ready=True), "b": dict(handle="other", ready=True)},
    )
    ended = []
    monkeypatch.setattr(c.compute_fleet, "end_one", lambda m, f, h: ended.append(h) if h in rows else None)
    monkeypatch.setattr(c.look, "measure", lambda *a: pytest.fail("measured an unavailable candidate"))
    if stage == "admit":
        c.admit(manager, item, lambda: None)
    c.measure(manager, item)
    c.spares(manager, item, lambda: None)
    assert item.get("outcome") and ended == ["other"]
    if taken:
        assert item["candidates"]["a"]["kept"]


def test_saved_refusal_never_pays_for_missing_slots(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as c

    item = dict(handle="old", id="op", names=["a"], candidates={"a": {}}, deadline=10**10, outcome="no_capacity")
    m = SimpleNamespace(record=lambda h: dict(compute={}), records=lambda: {})
    monkeypatch.setattr(c.compute_admission, "launch", lambda *a: pytest.fail("restarted a refused batch"))
    c.admit(m, item, lambda: None)
    assert item["outcome"] == "no_capacity"


def test_unbound_release_receipt_cannot_confirm_end_of_paid_candidate():
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as candidates

    manager = SimpleNamespace(released_status=lambda _: {"status": "released"})
    slot = {"handle": "paid"}
    candidates.mark_gone(manager, {"id": "active"}, slot)
    assert slot == {"handle": "paid", "unconfirmed": True}


def test_missing_login_recovery_stops_before_a_candidate_purchase(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_fleet_look, compute_replace_candidates as candidates
    from dot_bridge.errors import BridgeError

    row = {"compute": {"guest_options": {}, "guest_allocation": {}}}
    manager = SimpleNamespace(record=lambda _: row, records=lambda: {})
    item = dict(handle="old", names=["candidate"], candidates={}, id="op", deadline=1000)
    monkeypatch.setattr(compute_fleet_look, "on_machine", lambda *args: {"exit_code": 0, "stdout": "missing"})
    monkeypatch.setattr(candidates.compute_admission, "launch", lambda *args: pytest.fail("purchased a candidate"))
    with pytest.raises(BridgeError, match="exchange recovery") as caught:
        candidates.admit(manager, item, lambda: None)
    assert caught.value.code == "exchange_recovery_unverified"
    assert item["candidates"] == {}


def test_missing_recovery_releases_an_unspent_source_claim(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace as swap

    item = dict(handle="old", alias="work", disk="disk", generation="old")
    row = dict(state="running", compute=dict(guest_options={}, alias="work", generation="old"))
    manager = SimpleNamespace(
        home=tmp_path, path=tmp_path / "leases.json", records=lambda: {"old": row}, record=lambda _: row
    )
    monkeypatch.setattr(swap, "snapshot", lambda *args: [item])
    monkeypatch.setattr(swap, "reserve", lambda m, i: row["compute"].update(replacement_source_claim=i["id"]))
    monkeypatch.setattr(swap.work.compute_fleet_look, "on_machine", lambda *args: {"exit_code": 0, "stdout": "missing"})
    monkeypatch.setattr(swap.work.compute_fleet_look, "change", lambda m, h, edit: edit(row["compute"]))
    report, code = swap.command(manager, "work", yes=True)
    assert code == 1 and report["machines"][0]["reason"] == "exchange_recovery_unverified"
    assert "replacement_source_claim" not in row["compute"]
    assert swap.Plan.for_target(tmp_path, "work").read()["finished"]


@pytest.mark.parametrize("ready", [True, False])
def test_resumed_batch_checks_reserved_guest_before_another_purchase(monkeypatch, ready):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as candidates
    from dot_bridge.errors import BridgeError

    source = {"compute": {"guest_options": {}}}
    reserved = {
        "state": "running",
        "compute": {"alias": "first", "guest_options": {}, "replacement_id": "op", "fleet": "op", "admitted_at": 1},
    }
    rows = {"old": source, "paid": reserved}
    manager = SimpleNamespace(record=rows.get, records=lambda: rows)
    item = dict(
        handle="old",
        id="op",
        names=["first", "second"],
        candidates={"first": {"handle": "paid", "ready": ready}},
        deadline=10**10,
    )
    monkeypatch.setattr(
        candidates.look,
        "on_machine",
        lambda m, row, *a: {"exit_code": 0, "stdout": "ready" if row is source else "missing"},
    )
    monkeypatch.setattr(candidates.compute_admission, "launch", lambda *a: pytest.fail("bought another candidate"))
    with pytest.raises(BridgeError) as stopped:
        candidates.admit(manager, item, lambda: None)
    assert stopped.value.code == "exchange_recovery_unverified"


def test_interrupted_guest_start_resumes_before_its_recovery_is_checked(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace as swap, compute_replace_candidates as candidates

    source = {"state": "running", "compute": {"guest_options": {}}}
    # Killed while its guest was starting: the machine runs, and no guest has shown a host key.
    started = {
        "state": "running",
        "compute": {"alias": "first", "guest_options": {}, "replacement_id": "op", "fleet": "op"},
    }
    rows = {"old": source, "other": {"state": "running", "compute": {"guest_options": {}}}, "paid": started}
    manager = SimpleNamespace(record=rows.get, records=lambda: rows)
    item = dict(handle="old", id="op", names=["first"], candidates={"first": {"handle": "paid"}}, deadline=10**10)
    asked, resumed = [], []

    def on_machine(m, row, *args):
        assert row is not started, "asked a guest that has not started"
        asked.append(row)
        return {"exit_code": 0, "stdout": "ready"}

    def launch(m, args):
        resumed.append(args.resume)
        return {}, 0

    monkeypatch.setattr(candidates.look, "on_machine", on_machine)
    monkeypatch.setattr(candidates.compute_admission, "launch", launch)
    monkeypatch.setattr(candidates, "disk_mark", lambda member: ("machine_id", "disk"))
    sources = [dict(item, stage="admit"), dict(handle="other", id="next", stage="reserve")]
    assert swap.batch_recovery_error(manager, sources) is None
    candidates.admit(manager, item, lambda: None)
    assert resumed == ["paid"] and item["candidates"]["first"] == dict(handle="paid", ready=True, disk="disk")


def test_unfit_checks_later_guest_recovery_before_buying_for_first_source(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace as swap

    rows = {
        name: dict(state="running", compute=dict(alias=name, guest_options={}, generation=name))
        for name in ("first", "second")
    }
    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "leases.json", records=lambda: rows, record=rows.get)
    sources = [dict(handle=name, generation=name, alias=name, disk=name, deadline=10**10) for name in rows]
    monkeypatch.setattr(swap, "snapshot", lambda *args: sources)
    monkeypatch.setattr(swap.compute_fitness, "verdict", lambda *args: {"causes": {"cpu": {}}})
    monkeypatch.setattr(swap, "reserve", lambda *args: None)
    monkeypatch.setattr(
        swap.candidates.look,
        "on_machine",
        lambda m, row, *args: dict(exit_code=0, stdout="ready" if row is rows["first"] else "missing"),
    )
    monkeypatch.setattr(
        swap.candidates.compute_admission,
        "launch",
        lambda *args: pytest.fail("bought before checking the later source"),
    )
    report, code = swap.command(manager, "--unfit", yes=True)
    assert code == 1
    assert all(m["reason"] == "exchange_recovery_unverified" for m in report["machines"])
    assert swap.Plan.for_target(tmp_path, "--unfit").read()["finished"]


def test_clone_admission_keeps_refusal_reason(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_replace_candidates as c
    from dot_bridge.errors import BridgeError

    manager = SimpleNamespace(records=lambda: {}, record=lambda h: dict(compute={"ttl_seconds": 3600}))
    item = dict(operation="clone", handle="old", id="op", names=["spare"], candidates={}, deadline=10**10)
    monkeypatch.setattr(
        c.compute_admission,
        "launch",
        lambda *a: (dict(reason="allocation_refused", detail="Older configuration rejected."), 1),
    )
    with pytest.raises(BridgeError, match="Older configuration rejected") as caught:
        c.admit(manager, item, lambda: None)
    assert caught.value.code == "allocation_refused"
