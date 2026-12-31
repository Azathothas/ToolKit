# SPDX-License-Identifier: 0BSD
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from dot_bridge import compute_replace as swap, compute_unsaved


def test_unscanned_settings_require_consent_before_reservation(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "settings").write_text("only copy")
    work = tmp_path / "work"
    work.mkdir()
    if sys.platform.startswith("linux"):  # The look itself runs on the guest. The question is asked on each PC.
        scan = json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "-IB",
                    "-c",
                    compute_unsaved.LOOK,
                    "[]",
                    "10",
                    "old",
                    str(work),
                    str(tmp_path / "shm"),
                ],
                env=dict(os.environ, HOME=str(home), USERPROFILE=str(home)),
            )
        )
        # Nothing dates the files of this home, so the look says that it does not know them.
        assert not scan["complete"] and not scan["data"] and ".config" in str(scan["unfinished"])
    manager = SimpleNamespace(path=tmp_path / "leases.json", record=lambda _: {"compute": {}}, records=lambda: {})
    monkeypatch.setattr(swap, "snapshot", lambda *a: [dict(handle="old", alias="work")])
    monkeypatch.setattr(swap, "reserve", lambda *a: pytest.fail("began replacement without consent"))
    report, code = swap.command(manager, "work")
    assert code and not swap.Plan(tmp_path).path.exists()
    for word in (
        "--yes",
        "paid",
        "/workspace",
        ".config",
        ".ssh",
        "/etc",
        "/opt",
        "/var/lib",
        "cron",
        "systemd",
        "packages",
        "Docker",
        "tmux",
        "editor",
        "logins",
        "rollback",
    ):
        assert word in swap.display(report)


def test_confirmation_in_both_interfaces(tmp_path, monkeypatch):
    from dot_bridge.cli import _build_parser
    from test_mcp_compute import call, server

    seen = []
    monkeypatch.setattr(swap, "command", lambda *a, **kw: (seen.append(kw["yes"]) or {"machines": []}, 0))
    d = server(tmp_path)
    try:
        for options in ({}, {"yes": True}):
            _, failed = call(d, "compute_replace", lease="work", **options)
            assert not failed
        assert seen == [False, True]
    finally:
        d.close()
    parser = _build_parser()
    assert parser.parse_args(["compute", "replace", "work", "--yes"]).yes
    assert not parser.parse_args(["compute", "replace", "--unfit"]).yes


@pytest.mark.parametrize(
    "receipt", [None, {"replacement_id": "other", "status": "released"}, {"replacement_id": "op", "status": "released"}]
)
def test_spare_release_needs_matching_receipt(receipt):
    """Seen live: the timer of an older version ended the spares and left no receipt. The command then waited for one
    for ever, and no other lease of the profile could be replaced. The person is told instead."""
    manager = SimpleNamespace(record=lambda _: None, released_status=lambda _: receipt)
    item = dict(id="op", candidates={"unused": {"handle": "missing"}})
    swap.candidates.spares(manager, item, lambda: None)
    confirmed = bool(receipt and receipt["replacement_id"] == "op")
    assert bool(item["candidates"]["unused"].get("ended")) == confirmed
    assert bool(item["candidates"]["unused"].get("unconfirmed")) != confirmed


def test_a_spare_still_on_record_is_never_given_up(monkeypatch):
    from dot_bridge.errors import BridgeError

    row = dict(state="cleanup_pending", compute=dict(fleet="op", replacement_id="op"))
    manager = SimpleNamespace(record=lambda _: row, released_status=lambda _: None)
    monkeypatch.setattr(swap.candidates.compute_fleet, "end_one", lambda *a: None)
    with pytest.raises(BridgeError, match="release"):
        swap.candidates.spares(manager, dict(id="op", candidates={"unused": {"handle": "there"}}), lambda: None)


def test_one_unsettled_spare_does_not_strand_the_rest(monkeypatch):
    from dot_bridge.errors import BridgeError

    item = dict(id="op", candidates={s: dict(handle=s) for s in ("busy", "second", "third", "fourth")})
    manager = SimpleNamespace(
        record=lambda _: None, released_status=lambda _: dict(replacement_id="op", status="released")
    )
    ended = []

    def end(m, fleet, handle):
        if handle == "busy":
            raise BridgeError("busy", code="cleanup_pending")
        ended.append(handle)

    monkeypatch.setattr(swap.candidates.compute_fleet, "end_one", end)
    with pytest.raises(BridgeError, match="busy"):
        swap.candidates.spares(manager, item, lambda: None)
    assert ended == ["second", "third", "fourth"]
    assert all(item["candidates"][s]["ended"] for s in ended)


def test_shared_outage_overrules_stale_fault_even_if_a_candidate_is_fast(monkeypatch, tmp_path):
    fitness = swap.compute_fitness
    now = 10000
    monkeypatch.setattr(fitness.time, "time", lambda: now)
    history = [
        dict(boot="b", at=t, targets={"one": ["503", 1], "two": ["503", 1], "three": ["200", 1]}) for t in (9900, 9910)
    ]
    good = [dict(row, targets=dict.fromkeys(row["targets"], ["200", 1])) for row in history]
    fault, _ = fitness.compare_history({"speed": {"boot": "b"}}, history, [good, good], now)
    assert fault
    rows = {
        str(i): dict(
            state="running", compute=dict(schema=2, network_fault=fault, network_history=history, speed=dict(boot="b"))
        )
        for i in range(10)
    }
    candidates = {f"slot{i}": {"handle": f"new{i}"} for i in range(4)}
    for slot in candidates.values():
        rows[slot["handle"]] = dict(state="running", compute=dict(schema=2, speed=dict(boot="new")))
    manager = SimpleNamespace(home=tmp_path, records=lambda: rows, record=rows.get)

    def change(m, k, edit, **opts):
        edit(rows[k]["compute"])
        return rows[k]

    monkeypatch.setattr(fitness, "change", change)

    def measure(m, k, *args):
        return k, dict(
            boot="b",
            seconds=2 if k.isnumeric() else 1,
            network=dict(asked=6, failed=0, slow=0),
            download=dict(target="a", mb_s=10, state="complete"),
        )

    monkeypatch.setattr(swap.candidates.look, "measure", measure)
    for i in range(10):
        item = dict(handle=str(i), target="--unfit", causes=["network"], candidates=candidates)
        swap.candidates.measure(manager, item)
        assert fitness.verdict(rows[str(i)]["compute"], now) is None
        assert not item.get("winner")


def test_unfit_expired_while_waiting_for_admission(monkeypatch):
    m = SimpleNamespace(record=lambda _: dict(state="running", compute={}), records=lambda: {})
    item = dict(target="--unfit", handle="old", id="op", names=["first"], candidates={}, deadline=100)
    monkeypatch.setattr(swap.candidates.compute_admission, "launch", lambda *a: pytest.fail("spent after recovery"))
    swap.candidates.admit(m, item, lambda: None)
    assert item.get("outcome")


def test_unfit_cleared_during_copy_cannot_move_alias():
    from test_replace_handover import records, receipt
    from dot_bridge.errors import BridgeError

    rows = records()
    with pytest.raises(BridgeError, match="unfit"):
        swap.end.transfer(rows, dict(receipt(), target="--unfit", causes=["network"]))
    assert rows == records()


@pytest.mark.parametrize("stage", ["handover", "discard"])
def test_new_fault_on_winner_keeps_source(stage, monkeypatch):
    from test_replace_handover import records, receipt
    from dot_bridge.errors import BridgeError

    rows, item = records(), receipt()
    item.update(files={})
    if stage == "discard":
        swap.end.transfer(rows, item)
    rows["new"]["compute"].update(speed=dict(boot="b", seconds=10, at=1, ratio=99))
    manager = SimpleNamespace(record=rows.get)
    monkeypatch.setattr(compute_unsaved, "look", lambda *a: dict(complete=True, repositories=[], data=[]))
    monkeypatch.setattr(swap.end, "holdings", lambda *a: None)
    monkeypatch.setattr(swap.work, "workspace_idle", lambda *a: None)
    monkeypatch.setattr(swap.work, "verify", lambda *a: None)
    with pytest.raises(BridgeError, match="unfit"):
        if stage == "handover":
            swap.end.transfer(rows, item)
        else:
            swap.end.before_discard(manager, "old", rows["old"], item)


@pytest.mark.skipif(os.name != "posix", reason="Parse the Unix SSH command")
def test_internal_copy_proxy_preserves_candidate_and_a_login_waits_for_its_end(tmp_path, monkeypatch):
    import shlex
    from dot_bridge.errors import BridgeError
    from pathlib import Path
    from contextlib import nullcontext
    from dot_bridge import compute_admission, compute_fleet_look, compute_session, compute_switch, compute_writers
    from dot_bridge.cli import _build_parser

    old, new = ("env-" + c * 32 for c in "ab")
    ident = "1" * 24
    member = dict(generation=new, fleet=ident, replacement_id=ident)
    row = dict(state="running", compute=member)
    manager = SimpleNamespace(
        home=tmp_path, path=tmp_path / "leases.json", records=lambda: {new: row}, record=lambda _: row
    )
    item = dict(id=ident, handle=old, winner="spare", candidates={"spare": dict(handle=new)})
    monkeypatch.setattr(compute_admission, "authorize", lambda *a, **k: (new, row))
    monkeypatch.setattr(compute_session, "installed_argv", lambda _: ["bridge"])
    monkeypatch.setattr(compute_session, "_authorized_proxy", lambda *a: 0)
    monkeypatch.setattr(compute_switch, "refuse", lambda *a: None)
    monkeypatch.setattr(compute_writers, "activity", lambda *a: nullcontext())
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(member))

    def remote(m, i, h, verb, *args):
        if verb == "inventory":
            return {"only": "a" * 64} if h == old else {}
        return f"/stage/.cache/dot-bridge/replace-{ident}/{args[1]}.tar"

    def connect(ends, argv, forward, *a, **kw):
        config = Path(forward[2]).read_text()
        command = next(line for line in config.splitlines() if line.strip().startswith("ProxyCommand "))
        args = _build_parser().parse_args(shlex.split(command.replace("%n", ends[1].host))[2:])
        opts = {k: v for k, v in vars(args).items() if k == "replacement_copy" and v}
        assert compute_session.proxy(manager, args.handle, **opts) == 0
        return {}, 0

    monkeypatch.setattr(swap.work, "require_movable", lambda *a: None)
    monkeypatch.setattr(swap.work, "remote", remote)
    monkeypatch.setattr(swap.work.compute_copy, "one", connect)
    swap.work.copy(manager, item, lambda: None)
    assert member.get("fleet") == ident
    journal = dict(target="dev", sources=[dict(item, alias="dev", stage="copy")])
    (tmp_path / "compute-replace.json").write_text(json.dumps(journal))
    with pytest.raises(BridgeError, match="open replacement of dev"):
        compute_session.proxy(manager, new + ".dbr")
    assert member.get("fleet") == ident  # What is paid stays in the replacement.
    for source in journal["sources"]:
        source["stage"] = "complete"
    (tmp_path / "compute-replace.json").write_text(json.dumps(dict(journal, finished=True)))
    compute_session.proxy(manager, new + ".dbr")
    assert "fleet" not in member


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux lease archive")
@pytest.mark.parametrize("compete", [False, True])
def test_admission_creates_empty_outputs_before_copy(tmp_path, monkeypatch, compete):
    from dot_bridge import replace_files as files
    from pathlib import Path
    import shutil

    src, dst = tmp_path / "old", tmp_path / "new"
    for root in (src, dst):
        (root / "outputs").mkdir(parents=True)
    (src / "outputs" / "result").write_text("source")
    ident = "1" * 24
    item = dict(id=ident, handle="old", winner="spare", candidates={"spare": dict(handle="new")})

    def remote(m, i, h, verb, *args):
        root = tmp_path / h
        monkeypatch.setattr(files, "Path", lambda p: root if p == "/workspace" else Path(p))
        monkeypatch.setattr(files, "batch_folder", lambda op, *, create=True: stage(h, create=create))
        (root / ".dot-bridge-lease").write_text(h)
        if verb == "install" and compete:
            (root / "outputs" / "late").write_text("other")
        return files.main(verb, ident, "workspace", h, *args)

    def stage(h, *, create=True):
        p = tmp_path / h / "stage" / ".cache" / "dot-bridge" / ("replace-" + ident)
        if create:
            p.mkdir(parents=True, exist_ok=True)
        return p

    def transfer(m, a):
        shutil.copyfile(a.source.split(":", 1)[1], a.destination.split(":", 1)[1])
        return {}, 0

    monkeypatch.setattr(swap.work, "remote", remote)
    monkeypatch.setattr(swap.work.compute_copy, "command", transfer)
    if compete:
        with pytest.raises((ValueError, OSError)):
            swap.work.copy(None, item, lambda: None)
        assert (dst / "outputs" / "late").read_text() == "other"
    else:
        swap.work.copy(None, item, lambda: None)
        assert (dst / "outputs" / "result").read_text() == "source"


@pytest.mark.parametrize("word", ["", "--unfit"])
def test_positional_name_never_authorizes_a_batch(word):
    from dot_bridge.cli import _build_parser

    with pytest.raises(SystemExit):
        _build_parser().parse_args(["compute", "replace", "--yes", "--", word])


def test_dns_ownership_includes_mixed_case_competitors():
    from dot_bridge.errors import BridgeError

    cut = swap.tailnet
    rows = [
        dict(nodeId="one", hostname="work", name="work.test", tags=["tag:x"]),
        dict(nodeId="two", hostname="other", name="WORK.TEST.", tags=[]),
    ]
    pc = SimpleNamespace(status=lambda: {"Self": dict(ID="one", DNSName="work.test.", Tags=["tag:x"], Online=True)})
    service = SimpleNamespace(pc=pc, require_api=lambda: SimpleNamespace(list_devices=lambda: rows))
    with pytest.raises(BridgeError):
        cut.confirm(service, dict(device="one", suffix="test", tag="tag:x"), "work")


def test_non_utf8_top_level_name_stops_before_journal_encoding(tmp_path, monkeypatch):
    from dot_bridge.errors import BridgeError

    raw = json.loads(r'"bad\udcff"')
    plan = swap.Plan(tmp_path)
    data = plan.open("work", lambda: [dict(handle="old", alias="work")])
    item = data["sources"][0]
    item.update(winner="spare", candidates={"spare": dict(handle="new")})
    monkeypatch.setattr(swap.work, "require_movable", lambda *a: None)
    monkeypatch.setattr(swap.work, "remote", lambda m, i, h, *a: {raw: "a" * 64} if h == "old" else {})
    with pytest.raises(BridgeError, match="UTF-8"):
        swap.work.copy(None, item, lambda: plan.save(data))
    assert "files" not in item


def test_malformed_ordinary_save_still_cancels_retirement(tmp_path):
    from dot_bridge import compute_save
    from dot_bridge.env_access import Environments
    from dot_bridge.errors import BridgeError

    manager = Environments(tmp_path, None, None)
    worker = "env-" + "a" * 32
    row = dict(mode="draft", state="cleanup_pending", compute=dict(saved_source=7, schema=2, generation=worker))
    manager._save({worker: row})
    with pytest.raises(BridgeError) as caught:
        compute_save.check_before_discard(manager, worker, manager.record(worker))
    assert caught.value.code == "saved_source_unverified"
    assert manager.record(worker)["state"] == "running"


def test_a_late_change_of_many_files_keeps_the_way_to_go_on(tmp_path, monkeypatch):
    from dot_bridge import compute_replace_end, compute_save
    from dot_bridge.env_access import Environments
    from dot_bridge.errors import BridgeError

    manager = Environments(tmp_path, None, None)
    worker = "env-" + "a" * 32
    source = dict(replacement=dict(id="b" * 24, handle=worker, target="work", retained=True))
    row = dict(mode="draft", state="cleanup_pending", compute=dict(saved_source=source, schema=2, generation=worker))
    manager._save({worker: row})
    paths = [f"/workspace/project/late-{number:02}" for number in range(10)]

    def changed(*args):
        details = dict(changed_paths=paths, changed_more=0)
        raise BridgeError("Unverified work.", code="saved_source_changed", details=details)

    monkeypatch.setattr(compute_replace_end, "before_discard", changed)
    with pytest.raises(BridgeError) as caught:
        compute_save.check_before_discard(manager, worker, manager.record(worker))
    shown = str(caught.value)[:400]  # What compute_lifecycle keeps.
    assert "late-02 and 7 more. Retirement was cancelled." in shown and "late-03" not in shown
    assert "Repeat dot_bridge compute replace work --end-old --yes." in shown
    assert caught.value.details["changed_paths"] == paths


@pytest.mark.parametrize("offered", [False, True])
def test_copy_proxy_option_has_an_internal_description(offered):
    # Recipes capture the gate when imported. Build the parser with the same setting.
    check = f"""
from dot_bridge import compute_replace_gate
compute_replace_gate.OFFERED = {offered}
from dot_bridge.doc_spec import commands
assert "--replacement-copy" in {{row[0] for row in commands()["compute proxy"].options}}
"""
    subprocess.run([sys.executable, "-c", check], check=True, timeout=60)


def test_candidate_vanishing_before_setup_returns_disk_refusal():
    from dot_bridge.errors import BridgeError

    item = dict(
        id="op", handle="old", winner="spare", setup="a" * 64, candidates={"spare": dict(handle="new", disk="d")}
    )
    with pytest.raises(BridgeError) as exc:
        swap.work.setup(SimpleNamespace(record=lambda _: None), item)
    assert exc.value.code == "replacement_disk_changed"


def test_candidate_vanishing_before_enrollment_returns_refusal():
    from dot_bridge.errors import BridgeError
    from test_replace_tailnet import enrolled

    member = enrolled("work", "source")
    item = dict(
        id="op", handle="old", winner="spare", tailnet={"device": "source"}, candidates={"spare": dict(handle="new")}
    )
    with pytest.raises(BridgeError, match="candidate"):
        swap.tailnet.prepare(SimpleNamespace(record=lambda h: {"compute": member} if h == "old" else None), item)


def test_nested_mount_cannot_hide_local_workspace_files(tmp_path, monkeypatch):
    from pathlib import Path
    from dot_bridge import replace_files as files

    root = tmp_path / "work"
    (root / "mounted path").mkdir(parents=True)
    (root / ".dot-bridge-lease").write_text("disk")
    table = tmp_path / "mountinfo"
    table.write_text(r"1 2 0:1 / /workspace/mounted\040path rw - tmpfs tmpfs rw" + "\n")
    paths = {"/workspace": root, "/proc/self/mountinfo": table}
    monkeypatch.setattr(files, "Path", lambda p: paths.get(p, Path(p)))
    with pytest.raises(ValueError, match="mount"):
        files.main("inventory", "a" * 24, "workspace", "disk")


def test_failed_probe_does_not_stack_paid_batches(tmp_path, monkeypatch):
    from dot_bridge.errors import BridgeError

    manager = SimpleNamespace(home=tmp_path, path=tmp_path / "leases", records=lambda: {})
    sources = [dict(handle=str(i), alias="dev" + str(i)) for i in range(10)]
    monkeypatch.setattr(swap, "snapshot", lambda *a: sources)
    monkeypatch.setattr(swap, "reserve", lambda *a: None)
    made = []

    def admit(m, item, save, say):
        for name in item["names"]:
            made.append(name)
            item["candidates"][name] = {"handle": name}
            save()

    def fail(*args):
        raise BridgeError("No measurement.", code="env_bad_response")

    monkeypatch.setattr(swap.candidates, "admit", admit)
    monkeypatch.setattr(swap.candidates, "measure", fail)
    report, code = swap.command(manager, "--unfit", yes=True)
    assert code and len(made) == 4
    assert [row["state"] for row in report["machines"]] == ["pending"] + ["waiting"] * 9
    monkeypatch.setattr(swap.candidates, "measure", lambda m, i: i.update(outcome="no_better_machine"))
    monkeypatch.setattr(swap.candidates, "spares", lambda *a: None)
    report, code = swap.command(manager, "--unfit", yes=True)
    assert len(made) == len(set(made)) == 40
    assert all(row["stage"] == "complete" for row in report["machines"])


def test_unfit_retry_skips_unchanged_sibling_of_capacity_refusal(tmp_path, monkeypatch):
    sources = [dict(handle=h, alias=h, disk=h, since=11) for h in ("slow", "busy")]
    manager = SimpleNamespace(
        path=tmp_path / "leases", records=lambda: {}, record=lambda _: {"compute": {"speed": {"at": 42}}}
    )
    plan = swap.Plan(tmp_path)
    data = plan.open("--unfit", lambda: sources)
    first, second = data["sources"]
    first.update(stage="complete", outcome="no_better_machine", source_probe_at=42)
    second.update(stage="complete", outcome="no_capacity")
    data["finished"] = True
    plan.save(data)
    monkeypatch.setattr(swap, "snapshot", lambda *a: sources)
    spent = []

    def reserve(m, i):
        spent.append(i["handle"])
        i.update(outcome="no_capacity")

    monkeypatch.setattr(swap, "reserve", reserve)
    report, code = swap.command(manager, "--unfit", yes=True)
    assert spent == ["busy"]
    assert [m["reason"] for m in report["machines"]] == ["no_better_machine", "no_capacity"]


def test_preview_warns_of_name_gap_and_saved_host_keys():
    member = dict(guest_node={"hostname": "work"})
    manager = SimpleNamespace(record=lambda _: {"compute": member})
    report, _ = swap.preview(manager, [dict(handle="old", alias="work", tailnet={"name": "work"})])
    warning = swap.display(report)
    assert "another device" in warning and "known_hosts" in warning and "host key" in warning


def test_pair_expiry_uses_observed_service_clock(monkeypatch):
    end = swap.end
    from test_replace_handover import records, receipt
    from dot_bridge.errors import BridgeError

    rows, item = records(), receipt()
    item["group"] = dict(name="team")
    rows["old"]["compute"]["group"] = dict(name="team", revision=1, others=["away"], expires=500)
    # The clock steps ahead on this client during the same propagation poll.
    monkeypatch.setattr(end.time, "time", lambda: 100)
    monkeypatch.setattr(end.compute_draft, "server_clock_offset", lambda: 100 - end.time.time())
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
    with pytest.raises(BridgeError):
        end.confirm_group(m, item)
