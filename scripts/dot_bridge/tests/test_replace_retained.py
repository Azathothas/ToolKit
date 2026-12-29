# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace

import pytest

from dot_bridge import compute_replace_end as end, runtime_env
from dot_bridge.errors import BridgeError
from test_replace_handover import records, receipt


@pytest.mark.parametrize("sample", [None, "stale", "token", "fresh"])
def test_pair_cannot_expire_by_local_clock_alone(monkeypatch, sample):
    rows, item = records(), receipt()
    item["group"] = dict(name="team")
    rows["old"]["compute"]["group"] = dict(name="team", revision=1, others=["away"], expires=500)
    monkeypatch.setattr(runtime_env, "_SKEW", {})
    monkeypatch.setattr(runtime_env, "_sample_clock", lambda: 0)
    monkeypatch.setattr(end.time, "time", lambda: 100)
    if sample:
        runtime_env.note_clock_offset(0, "token_iat" if sample == "token" else "date_header")
    end.transfer(rows, item)
    rows["new"]["compute"]["group"].update(told="ready", host="fresh", client="own")
    m = SimpleNamespace(home="profile", record=rows.get)
    crew = {"dev": dict(place="profile", worker="new", host="fresh", client="own")}
    monkeypatch.setattr(end.compute_group, "members", lambda *a: (crew, True))
    monkeypatch.setattr(end.compute_group, "leases", lambda *a: ([("profile", "new", rows["new"])], True))
    monkeypatch.setattr(end.compute_group, "digest", lambda *a: "ready")
    with pytest.raises(BridgeError):
        end.confirm_group(m, item)
    monkeypatch.setattr(end.time, "time", lambda: 600)
    monkeypatch.setattr(runtime_env, "_sample_clock", lambda: 25000 if sample == "stale" else 0)
    with pytest.raises(BridgeError):
        end.confirm_group(m, item)


@pytest.mark.parametrize("failure", ["collision", "refusal", "lost_restore"])
def test_claim_recovers_without_moving_ssh_back(tmp_path, monkeypatch, failure):
    from dot_bridge import compute_replace_tailnet as tail
    from replace_access_rig import Rig

    old, new = ["env-" + c * 32 for c in "ab"]
    rig = Rig(tmp_path, old, lambda at: None)
    rows = {
        h: dict(
            state="running",
            compute=dict(
                generation=h,
                alias="work" if h == new else "work-old",
                replacement_retire="op",
                replacement_receipt="op",
                **rig.enroll(h),
            ),
        )
        for h in (old, new)
    }
    m = SimpleNamespace(record=rows.get)
    monkeypatch.setattr(tail.guest, "workers", rig.service)
    monkeypatch.setattr(tail.compute_guest, "direct", rig.rename)
    monkeypatch.setattr(tail, "change", lambda m, h, edit: edit(rows[h]["compute"]))
    old_node = tail.preflight(m, rows[old]["compute"], "a" * 24)
    item = dict(
        handle=old,
        id="op",
        disk=old[4:],
        tailnet=old_node,
        winner="slot",
        candidates={"slot": {"handle": new, "disk": new[4:]}},
    )
    tail.prepare(m, item)
    tail.move(m, item, park=True)
    public = tail.public_name(old_node)
    if failure == "collision":
        rig.store_device("third", public)
        with pytest.raises(BridgeError, match="third"):
            tail.move(m, item, park=False)
        assert rig.inventory()["third"]["hostname"] == public
        rig.service().require_api().delete_device("third")
    else:

        def refuse(m, row, argv):
            if row["compute"]["generation"] == new:
                return {"exit_code": 1}
            result = rig.rename(m, row, argv)
            if failure == "lost_restore":
                raise KeyboardInterrupt
            return result

        monkeypatch.setattr(tail.compute_guest, "direct", refuse)
        with pytest.raises(KeyboardInterrupt if failure == "lost_restore" else BridgeError):
            tail.move(m, item, park=False)
        assert rig.inventory()[old_node["device"]]["hostname"] == public
        monkeypatch.setattr(tail.compute_guest, "direct", rig.rename)
    assert rows[new]["compute"]["alias"] == "work"
    tail.move(m, item, park=False)
    tail.verify(m, item)
    assert rig.inventory()[old_node["device"]]["hostname"] == old_node["parked"]


@pytest.mark.parametrize("occupied", [0, 1, 2])
def test_old_alias_and_policy_commit_together(occupied):
    from dot_bridge import compute_lifecycle as life, compute_replace as swap

    rows, item = records(), receipt()
    item.update(files={"work": "a" * 64}, end_old=False)
    rows["old"]["compute"].update(grant=8000, quiet_until=50000, keep={"until": None}, ttl_seconds=30000)
    for n in range(occupied):
        rows[str(n)] = dict(compute=dict(alias="dev-old" if n == 0 else "dev-old-2"))
    assert end.transfer(rows, item)
    old = rows["old"]["compute"]
    assert old["alias"] == ("dev-old" if not occupied else f"dev-old-{occupied + 1}")
    assert old["replacement_old"]["files"] == item["files"]
    assert not life.renewal_due(rows["old"], 8000, 7400)
    assert life.kept_until(rows["old"]) is None and not old.get("quiet_until")
    assert life.is_kept(rows["new"], 7400) and rows["new"]["compute"]["quiet_until"] == 50000
    assert not end.transfer(rows, item)
    assert swap.snapshot(SimpleNamespace(records=lambda: {"old": rows["old"]}), "--unfit") == []


def test_end_old_is_explicit_and_pinned(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as swap
    from dot_bridge.cli import _build_parser

    parser = _build_parser()
    assert parser.parse_args(["compute", "replace", "dev", "--end-old"]).end_old
    assert not parser.parse_args(["compute", "replace", "dev", "--yes"]).end_old
    m = SimpleNamespace(path=tmp_path / "leases", records=lambda: {}, record=lambda h: {})
    data = swap.Plan(tmp_path).open("dev", lambda: [dict(handle="old", alias="dev", end_old=False)])
    monkeypatch.setattr(swap, "proceed", lambda *a: pytest.fail("changed the decision"))
    with pytest.raises(BridgeError, match="end-old"):
        swap.command(m, "dev", yes=True, end_old=True)
    assert swap.Plan(tmp_path).open("dev", lambda: []) == data


def test_retained_lease_stays_in_tool_scope(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as swap, mcp_compute
    from test_mcp_compute import call, scope, server

    d = server(tmp_path)
    me = scope("one")
    owners = mcp_compute._owners(d, tmp_path)
    owners["old"] = me

    def command(m, target, **opts):
        return {
            "machines": [
                dict(
                    state="replaced", source="old", source_retained=not opts["end_old"], candidates=[dict(handle="new")]
                )
            ]
        }, 0

    monkeypatch.setattr(swap, "command", command)
    try:
        for immediate in (False, True):
            _, failed = call(d, "compute_replace", http=True, scope=me, lease="dev", yes=True, end_old=immediate)
            assert not failed and owners["new"] == me and ("old" in owners) == (not immediate)
    finally:
        d.close()


@pytest.mark.parametrize("mode", [1, "false", None])
def test_malformed_end_decision_is_never_consent(tmp_path, mode):
    from dot_bridge.compute_replace_plan import Plan

    plan = Plan(tmp_path)
    data = plan.open("dev", lambda: [dict(handle="old", alias="dev", end_old=mode)])
    with pytest.raises(BridgeError) as caught:
        plan.open("dev", lambda: [])
    assert caught.value.code == "invalid_registry"
    assert data["sources"][0]["stage"] == "reserve"


@pytest.mark.parametrize("target", ["dev", "--unfit"])
def test_interrupted_end_preserves_choice_without_automatic_consent(tmp_path, monkeypatch, target):
    from dot_bridge import compute_replace as swap, mcp_compute

    m = SimpleNamespace(path=tmp_path / "leases", home=tmp_path, records=lambda: {})
    swap.Plan(tmp_path).open(target, lambda: [dict(handle="old", alias="dev", end_old=True)])

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(swap, "proceed", interrupt)
    report, code = swap.command(m, target, yes=True, end_old=True)
    assert code == 130
    argv = report["machines"][0]["next_argv"]
    assert argv[-3:] == ["replace", target, "--end-old"]
    assert mcp_compute.next_call(argv)["arguments"] == dict(
        {"unfit": True} if target == "--unfit" else {"lease": "dev"}, end_old=True
    )


def test_unfit_counts_retained_places_between_sources(tmp_path, monkeypatch):
    from dot_bridge import compute_replace as swap
    from dot_bridge.env_access import Environments
    import time

    manager = Environments(tmp_path, None, None)
    now = time.time()
    handles = [f"env-{i:032x}" for i in range(10)]
    for i, h in enumerate(handles):
        member = dict(
            schema=2,
            generation=h,
            alias=f"work{i}",
            workspace_id=h,
            ttl_seconds=86400,
            service_allocated_at=now,
            grant=now + 18000,
            admission="admitted",
            speed=dict(boot="b", at=now, ratio=99, seconds=10),
        )
        manager._store(h, dict(mode="draft", state="running", compute=member))
    left = []

    def places(m):
        left.append(15 - len(m.records()))
        return {"free": left[-1]}

    monkeypatch.setattr(swap.compute_configurations, "places", places)
    monkeypatch.setattr(swap, "local", lambda *a: None)
    monkeypatch.setattr(end.compute_draft, "local", lambda m, h, r: r["compute"])
    monkeypatch.setattr(end, "holdings", lambda *a: None)
    for step in ("workspace_idle", "inventory"):
        monkeypatch.setattr(swap.work, step, lambda *a: None)
    monkeypatch.setattr(end, "inspect", lambda *a: None)
    monkeypatch.setattr(swap.compute_replace_old, "refresh_grant", lambda *a: None)

    def select(m, item):
        target = f"env-{100 + len(left):032x}"
        name = item["names"][0]
        member = dict(
            schema=2,
            generation=target,
            alias=name,
            workspace_id=target,
            ttl_seconds=3600,
            service_allocated_at=now,
            grant=now + 18000,
            admission="admitted",
            replacement_id=item["id"],
            fleet=item["id"],
        )
        m._store(target, dict(mode="draft", state="running", compute=member))
        item.update(
            winner=name, measured_causes=["slow"], files={}, candidates={name: dict(handle=target, disk=target)}
        )

    monkeypatch.setattr(swap.candidates, "admit", lambda *a: None)
    monkeypatch.setattr(swap.candidates, "measure", select)
    for step in ("setup", "trial", "copy"):
        monkeypatch.setattr(swap.work, step, lambda *a: None)
    report, code = swap.command(manager, "--unfit", yes=True)
    assert code == 1 and left == [5, 4] + [3] * 8
    assert [r["state"] for r in report["machines"]] == ["replaced"] * 2 + ["kept"] * 8
    assert len(manager.records()) == 12
    assert all(manager.record(h)["state"] == "running" for h in handles)
    assert len(swap.snapshot(manager, "--unfit")) == 8
    assert swap.display(report).count("compute keep work") == 2


@pytest.mark.parametrize("matching", [True, False])
def test_expiry_between_alias_commit_and_journal_ack(tmp_path, monkeypatch, matching):
    from dot_bridge import compute_replace as swap

    plan = swap.Plan(tmp_path)
    data = plan.open("work", lambda: [dict(handle="old", alias="work", end_old=False)])
    item = data["sources"][0]
    item.update(stage="handover", winner=item["names"][0])
    item["candidates"][item["winner"]] = {"handle": "new"}
    plan.save(data)
    rows = {
        "new": {
            "compute": {
                "alias": "work",
                "replacement_receipt": item["id"],
                "schema": end.compute_draft.REPLACEMENT_DESTINATION,
            }
        }
    }
    m = SimpleNamespace(
        home=tmp_path,
        path=tmp_path / "leases",
        records=lambda: rows,
        record=rows.get,
        released_status=lambda h: dict(status="released", replacement_retire=item["id"] if matching else "different"),
    )
    monkeypatch.setattr(swap.compute_session, "write_ssh_names", lambda *args: None)
    monkeypatch.setattr(swap.work.compute_fleet_look, "change", lambda m, h, edit: edit(rows[h]["compute"]))
    report, code = swap.command(m, "work", yes=True)
    assert code == int(not matching)
    assert (report["machines"][0]["state"] == "replaced") == matching
    assert (rows["new"]["compute"]["schema"] == end.compute_draft.SCHEMA) == matching


@pytest.mark.parametrize("end_old", [False, True])
def test_the_result_names_what_only_the_previous_machine_has(monkeypatch, tmp_path, end_old):
    from dot_bridge import compute_replace as swap, compute_replace_left as left

    rows, item = records(), receipt()
    item.update(files={"work": "a" * 64}, end_old=end_old, alias="dev", names=[])
    new = end.work.candidate(item)
    podnet = "/home/user/.local/state/dot-bridge-group/podnet"
    seen = dict(jobs=[], containers=[], volumes=[], files=[[podnet, 55]], large_files=1, missed=[])
    monkeypatch.setattr(
        end.compute_fleet_end, "holdings", lambda *a: (dict(seen, files=[], large_files=0) if end_old else seen, None)
    )
    monkeypatch.setattr(end.compute_unsaved, "guard", lambda *a, **kw: None)
    monkeypatch.setattr(end, "setup_digest", lambda member: None)
    monkeypatch.setattr(end, "identity", lambda *a, **kw: {})
    for step in ("workspace_idle", "verify"):
        monkeypatch.setattr(end.work, step, lambda *a: None)
    mine = [f"/home/user/notes{n}/a.txt" for n in range(20)]

    def ask(manager, handle, verb, *args):
        if verb == "list":
            files = {name: "1" for name in [*mine, "/etc/from-setup.conf"]}
            return dict(files=files, more=3, complete=True, home="/home/user")
        if verb == "digests":
            assert handle == new
            return {"/etc/from-setup.conf": "1", mine[0]: "2"}
        assert verb == "archive" and handle == item["handle"] and not end_old
        return "/home/user/.cache/left.tar"

    monkeypatch.setattr(left, "ask", ask)
    manager = SimpleNamespace(home=tmp_path, record=rows.get)
    end.inspect(manager, item)
    found = item["left_behind"]
    assert found["count"] == 23 and found["paths"][-1] == "and 11 more" and "from-setup" not in str(found)
    source = dict(alias="dev-old", replacement_old={"handle": "old"}, grant=2_000_000_000)
    report = swap.machine(dict(item, stage="complete"), {item["handle"]: {"compute": source}}, manager)
    text = swap.left_text(report)
    if end_old:
        assert "ends now" in text[0] and "copy_left" not in report
        return
    assert "all but the last 3 of them" in text[-2]
    assert "dev-old" in text[0] and "2033-05-18" in text[0] and "~/notes0/a.txt" in text[1]
    assert report["copy_left"].endswith("dev.dbr:/home/user/left-on-dev-old.tar") and report["copy_left"] in text[-1]


def test_an_immediate_end_says_first_what_is_lost(monkeypatch, tmp_path):
    from dot_bridge import compute_replace as swap

    said = []
    monkeypatch.setattr(swap.end, "retire", lambda *a: said.append("ended"))
    found = dict(paths=["~/notes.txt"], count=1, complete=True, home="/home/user")
    item = dict(handle="old", alias="dev", stage="retire", end_old=True, left_behind=found)
    swap.proceed(None, SimpleNamespace(advance=lambda d, i: i.update(stage="complete")), {}, item, said.append)
    assert said.index("  ~/notes.txt") < said.index("ended") and any("ends now" in text for text in said)


@pytest.mark.parametrize("answers", [True, False])
def test_the_preview_names_the_files_or_says_that_nobody_knows(monkeypatch, tmp_path, answers):
    from dot_bridge import compute_replace as swap, compute_replace_left as left

    def look(*a):
        if not answers:
            raise TimeoutError
        return dict(paths=["/home/user/notes.txt"], more=0, complete=True, home="/home/user")

    monkeypatch.setattr(left, "look", look)
    row = dict(state="running", compute=dict(alias="dev", grant=2_000_000_000))
    manager = SimpleNamespace(home=tmp_path, record=lambda h: row, records=lambda: {"old": row})
    for end_old in (False, True):
        report, _ = swap.preview(manager, [dict(handle="old", alias="dev", end_old=end_old)])
        text = swap.display(report)
        if answers:
            assert "~/notes.txt" in text and ("ends now" if end_old else "Only on dev-old, that ends at 2033") in text
        else:
            assert "could not be read now" in text


def test_the_programs_of_the_group_do_not_stop_an_immediate_end(monkeypatch):
    """Seen live: each grouped lease has 55 MB of the bridge's own there, so --end-old refused every one."""
    row = {"compute": {"generation": "old"}}
    seen = dict(jobs=[], containers=[], volumes=[], large_files=2, missed=[])
    own = "/home/user/.local/state/dot-bridge-group/podnet"
    monkeypatch.setattr(
        end.compute_fleet_end, "holdings", lambda *a: (dict(seen, files=[[own, 55], ["/workspace/work", 9]]), None)
    )
    end.holdings(None, row, {"work": "a"})
    monkeypatch.setattr(
        end.compute_fleet_end,
        "holdings",
        lambda *a: (dict(seen, files=[[own, 55], ["/home/user/model.bin", 9]]), None),
    )
    with pytest.raises(BridgeError):
        end.holdings(None, row, {"work": "a"})


@pytest.mark.parametrize("end_old", [False, True])
def test_a_stopped_container_is_named_before_and_after(monkeypatch, tmp_path, end_old):
    """docker ps shows only what runs. The layer of a stopped container stays on the previous disk and ends with it."""
    from dot_bridge import compute_replace as swap, compute_replace_left as left

    rows, item = records(), receipt()
    seen = dict(files={}, more=0, complete=True, home="/home/user", stopped=["box (alpine:3)"])
    monkeypatch.setattr(left, "ask", lambda *a: seen)
    row = dict(state="running", compute=dict(alias="dev", grant=2_000_000_000))
    manager = SimpleNamespace(home=tmp_path, record=lambda h: row, records=lambda: {"old": row})
    text = swap.display(swap.preview(manager, [dict(handle="old", alias="dev", end_old=end_old)])[0])
    assert "stopped container box (alpine:3)" in text and "docker commit" in text
    item.update(files={}, end_old=end_old)
    found = end.left_behind(SimpleNamespace(record=rows.get), rows["old"], item)
    said = swap.left_text(dict(left_behind=found, source_name="dev-old", end_old=end_old))
    assert any("stopped container box" in line for line in said) and ("ends now" in said[0]) == end_old


def test_final_findings_survive_lost_handover_ack(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from dot_bridge import compute_replace as swap

    rows, item = records(), receipt()
    plan = swap.Plan(tmp_path)
    item.update(stage="handover", names=["spare", "b", "c", "d"])
    data = dict(schema="compute-replace/1", target="dev", sources=[item])
    plan.save(data)
    manager = SimpleNamespace(record=rows.get)
    found = dict(count=1, paths=["~/late"], complete=True, home="/home/user", archive=None)
    monkeypatch.setattr(end, "exclusion", lambda *a: nullcontext())
    monkeypatch.setattr(end, "inspect", lambda m, i: i.update(left_behind=found))
    monkeypatch.setattr(swap.compute_replace_old, "refresh_grant", lambda *a: None)
    said = []

    def commit(m, i):
        end.transfer(rows, i)
        raise KeyboardInterrupt

    monkeypatch.setattr(end, "handover", commit)
    with pytest.raises(KeyboardInterrupt):
        swap.proceed(manager, plan, data, item, said.append)
    saved = plan.open("dev", lambda: [])["sources"][0]
    assert saved.get("left_behind") == found and "  ~/late" in said


def test_no_archive_never_promises_a_complete_copy(tmp_path):
    from dot_bridge import compute_replace as swap

    manager = SimpleNamespace(home=tmp_path)
    found = dict(count=1, paths=["~/large"], more=0, complete=True, home="/home/user", archive=None)
    item = dict(left_behind=found, alias="work")
    source = dict(alias="work-old", replacement_old={"id": "op"})
    fields = swap.copy_left(manager, item, source, [])
    lines = swap.left_text(dict(item, source_name="work-old", **fields))
    assert "copy_left" not in fields
    assert "no archive" in " ".join(lines).lower() and "compute ssh work-old" in " ".join(lines)


def test_archive_command_warns_before_replacing_a_destination():
    from dot_bridge import compute_replace as swap

    found = dict(count=1, paths=["~/file"], more=0, complete=True)
    lines = swap.left_text(dict(left_behind=found, source_name="old", copy_left="copy"))
    assert "existing destination" in lines[-2] and "overwrites nothing" not in lines[-2]


def test_empty_sample_does_not_claim_the_whole_disk_was_compared():
    from dot_bridge import compute_replace as swap

    found = dict(count=0, paths=[], complete=True)
    lines = swap.left_text(dict(left_behind=found, source_name="old"))
    assert "Nothing outside" not in lines[0] and "/tmp" in lines[0] and "cache" in lines[0]
