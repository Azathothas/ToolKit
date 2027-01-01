# SPDX-License-Identifier: 0BSD
"""Kill a replacement with an on-disk service double. A second interpreter recovers through the same entry point."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from guest_files import linux_files

from dot_bridge import compute_replace as replace
from dot_bridge import compute_replace_left, compute_save, compute_unsaved, replace_files
from dot_bridge.compute_replace_plan import Plan, STAGES
from dot_bridge.env_access import Environments


def emulate(folder, stop):
    with linux_files():
        return _emulate(folder, stop)


def _emulate(folder, stop):
    manager = Environments(folder, None, None)
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    old = "env-" + "a" * 32

    def disk(worker):
        return folder / worker / "workspace"

    def die(at):
        if stop == at:
            if sys.platform.startswith("linux"):
                os.kill(os.getpid(), signal.SIGKILL)
            os._exit(73)

    if stop.startswith("retain-timer-"):
        (folder / "timer-test").touch()
    timer = (folder / "timer-test").exists()
    if stop.startswith("retain-"):
        (folder / "retain-test").touch()
        stop = stop.removeprefix("retain-")
    retained = (folder / "retain-test").exists()
    if stop.startswith("access-"):
        (folder / "access-test").touch()
        stop = stop.removeprefix("access-")
    access = (folder / "access-test").exists()
    if access:
        from replace_access_rig import Rig, LOCAL, FOREIGN

        rig = Rig(folder, old, die)

    def record(worker, alias, **extra):
        disk(worker).mkdir(parents=True)
        member = dict(
            schema=2,
            alias=alias,
            generation=worker,
            workspace_id=worker[4:],
            admission="admitted",
            service_allocated_at=time.time(),
            ttl_seconds=86400,
            grant=time.time() + 18000,
            class_name="dot_draft",
            **(rig.enroll(worker) if access else {}),
            **extra,
        )
        manager._store(worker, dict(mode="draft", state="running", created=time.time(), compute=member))

    if not manager.path.exists():
        script = b"echo prepared\n"
        (folder / "init.sh").write_bytes(script)
        digest = hashlib.sha256(script).hexdigest()
        record(old, "work", setup_requests={digest: {"result": {"state": "ended", "exit_code": 0}}})
        script_dir = disk(old) / ".dot-bridge-setup" / digest
        script_dir.mkdir(parents=True)
        (script_dir / "init.sh").write_bytes(script)
        if (folder / "seed").is_dir():
            shutil.copytree(folder / "seed", disk(old) / "project")
        for name in ("first", "second"):
            tree = disk(old) / name
            tree.mkdir()
            (tree / "untracked").write_text(name)

    starts = threading.Lock()

    def launch(m, args):
        with starts:  # The double writes files of its own. The service takes four starts at once.
            return started(args)

    def started(args):
        if args.resume:
            return {"handle": args.resume}, 0
        worker = "env-" + ("%032x" % int(args.name.rsplit("-", 1)[1]))
        if stop == "no-capacity" and args.name.endswith("-3"):
            return {"reason": "cloud_env_busy"}, 1
        record(worker, args.name, replacement_id=args.replacement_id, fleet=args.fleet)
        args.on_compute_claim(worker)
        die("claim")
        return {"handle": worker}, 0

    def probe(m, worker, urls, download):
        return worker, dict(
            seconds=4 if worker == old and stop != "no-better" else 1,
            boot="b",
            download=dict(state="complete", target="t", mb_s=10),
            network=dict(asked=216, failed=0, slow=0),
        )

    def remote(m, row, argv, timeout):
        worker = row["compute"]["generation"]
        if argv[-1] == "stopped":
            return {"exit_code": 0, "stdout": json.dumps([[], True])}
        if argv[0] == "sh" and argv[1] == "-c" and argv[2].startswith("if sudo -n"):
            argv = argv[4:]
        if argv[0] == "cat":  # The mark of the disk.
            assert argv[1] == ("/etc/machine-id" if access else "/workspace/.dot-bridge-lease")
            return {"exit_code": 0, "stdout": worker[4:] + "\n"}
        from dot_bridge.compute_exchange import probe_argv

        if argv == probe_argv():
            return {"exit_code": 0, "stdout": "ready"}
        if argv == ["true"]:
            return {"exit_code": 0, "stdout": ""}
        if len(argv) == 4 or argv[4:] == ["sessions"]:
            return {"exit_code": 0, "stdout": json.dumps({"pids": [], "complete": True, "sessions": False})}
        verb, ident, kind, mark, *args = argv[4:]
        assert mark == worker[4:] and kind == ("machine_id" if access else "workspace")
        root = disk(worker)
        if verb == "setup":
            result = "/workspace/.dot-bridge-setup/" + args[0] + "/init.sh"
        elif verb == "baseline":
            result = replace_files.save_baseline(root, root.parent / "baseline.json", *args)
        elif verb == "retirement":
            result = replace_files.retirement_changes(root, root.parent / "baseline.json", *args)
            die("timer-scan")
        elif verb == "changes":
            paths = replace_files.changed_paths(root, root.parent / "baseline.json", notice=args[0])
            result = dict(paths=paths[:5], total=len(paths))
        elif verb == "notice":
            result = replace_files.move_notice(root, args[0])
            die("notice-before-ack")
        elif verb == "missing":
            result = replace_files.first_missing(root, args[0])
        elif verb == "recovered":
            result = replace_files.inventory(root, exclude=replace_files.OWN, additions=args)
        elif verb == "expect":
            result = replace_files.digest(root / args[0])
        elif verb == "repos":
            result = replace_files.git_receipt(root)
        elif verb == "inventory":
            result = replace_files.inventory(root, exclude=replace_files.OWN, selected=args)
        elif verb == "survey":
            result = replace_files.survey(root, replace_files.OWN)
        else:
            name, digest, *previous = args
            stage = root.parent / ".cache" / "dot-bridge" / ("replace-" + ident) / (digest + ".tar")
            stage.parent.mkdir(parents=True, exist_ok=True)
            if verb == "pack":
                replace_files.pack(root / name, stage, digest)
                replace_files.remember_archive(stage)
            elif verb == "release":
                replace_files.release_archive(stage, root / name)
            elif verb == "install":
                replace_files.remember_archive(stage)
                replace_files.install(root / name, stage, digest, *previous)
                if name == "second" and stop.startswith("exchange-") and not previous:
                    (disk(old) / name / "untracked").write_text("second version")
                die("installed-" + name)
            result = "/" + stage.as_posix().lstrip("/")  # A lease answers with a Linux path, also to a PC with Windows.
        return dict(exit_code=0, stdout=json.dumps(result))

    def copy(m, args):
        left, right = (v.split(":", 1)[1] for v in (args.source, args.destination))
        if os.name == "nt":
            left, right = left[1:], right[1:]
        if stop == "interrupt-copy":
            return None, 130
        shutil.copyfile(left, right)
        die("copy-ack")
        return {"published": True}, 0

    def down(m, handle, say, **options):
        row = m.record(handle)
        if receipt := options.get("saved_source"):
            assert handle == old
            if receipt["replacement"].get("retained"):
                assert row["compute"]["replacement_old"]["id"] == receipt["replacement"]["id"]
                if stop == "delayed-loss":
                    (disk(old) / "first" / "untracked").write_text("late work")
                elif stop == "delayed-delete":
                    (disk(receipt["replacement"]["winner"]) / "first" / "untracked").unlink()
            else:
                assert row["compute"]["replacement_retire"]
            row["state"] = "cleanup_pending"
            row["compute"].update(saved_source=receipt, schema=replace.end.compute_draft.REPLACEMENT_RETIREMENT)
            m._store(handle, row)
            assert not replace.end.compute_draft.other_build(m.record(handle)), (
                "A later timer must recognize this retirement"
            )
        if row["compute"].get("saved_source"):
            from dot_bridge.errors import BridgeError

            try:
                compute_save.check_before_discard(m, handle, row)
                die("delayed-kill")  # Both checks passed; the discard has not been sent.
            except BridgeError as exc:
                if stop not in ("delayed-loss", "resume-end"):
                    raise
                return {"reason": exc.code, "detail": str(exc), "changed_paths": exc.details["changed_paths"]}, 1
        else:
            assert row["compute"].get("fleet")
        if access:
            api = rig.service().require_api()
            assert api.delete_device(row["compute"]["guest_node"]["device_ref"]) == 200
        m._remove_released(Mock(), handle)
        die("discard" if handle == old else "spare-release")
        return {}, 0

    def jobs(m, handle, action, **options):
        receipts = disk(handle).parent / "jobs"
        receipts.mkdir(exist_ok=True)
        if action == "list":
            return {"jobs": [json.loads(p.read_bytes()) for p in receipts.iterdir()]}, 0
        if action == "setup_history":
            return {"history": hashlib.sha256(handle.encode()).hexdigest()[:32]}, 0
        path = receipts / options["request_id"]
        if action == "setup_request":
            return json.loads(path.read_bytes()), 0
        assert (
            action == "start"
            and options["expected_disk"] == {("machine_id" if access else "workspace"): handle[4:]}
            and options["require_disk"]
        )
        assert not path.exists(), "a job was submitted twice"
        job = dict(name=options["name"], request_id=path.name, id=path.name[:8], started=1, state="ended", exit_code=0)
        if job["name"] != "setup":
            (disk(handle) / "first" / "trial-result").write_text("pass")
        path.write_text(json.dumps(job))
        die("setup-ack" if job["name"] == "setup" else "trial-ack")
        return job, 0

    def follow(m, handle, name, *args, **opts):
        path = next(p for p in (disk(handle).parent / "jobs").iterdir() if p.name[:8] == opts["job_id"])
        return json.loads(path.read_bytes()), 0

    def upload(m, handle, name, data, digest):
        where = disk(handle) / ".dot-bridge-setup" / digest / name
        where.parent.mkdir(parents=True, exist_ok=True)
        where.write_bytes(data)
        return ["sh", str(where)]

    def pull(m, handle, source, target):
        shutil.copyfile(disk(handle) / source.removeprefix("/workspace/"), target)
        return {}, 0

    publish_tree = replace_files.publish

    def publish(tree, target, exchange=False):
        if exchange:
            die("exchange-before")
            publish_tree(tree, target, True)
            die("exchange-after")
        else:
            publish_tree(tree, target)

    def advance(p, data, item):
        if retained and item["stage"] == "handover":
            marker = disk(old) / replace_files.MOVE_NOTICE
            assert replace.work.candidate(item) in marker.read_text()
        if timer and item["stage"] == "handover":
            # Both registry aliases and the manifest have committed. No open
            # descriptor survives this late save before the journal advances.
            (disk(old) / "first" / "untracked").write_text("late write")
            die("timer-alias")
        die("before-" + item["stage"])
        advance_original(p, data, item)
        die("after-" + item["stage"])

    advance_original = Plan.advance

    def save(p, data):
        save_original(p, data)
        if data.get("finished"):
            die("final-reply")

    save_original = Plan.save
    empty = dict(containers=[], volumes=[], jobs=[], files=[], large_files=0, missed=[])
    if stop == "job-runs":
        empty["jobs"] = [("training", True)]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(replace_files, "publish", publish)
        mp.setattr(Plan, "advance", advance)
        mp.setattr(Plan, "save", save)
        mp.setattr(replace, "local", lambda *a: None)
        mp.setattr(replace.end.compute_draft, "local", lambda m, h, r, **kw: r["compute"])
        deadline = (
            time.time() + 600
            if stop == "short"
            else manager.record(old)["compute"]["grant"]
            if manager.record(old)
            else None
        )
        extensions = []

        def extend(m, h, r, grant, now):
            assert h == old and grant == deadline
            extensions.append(h)
            return deadline + 18000

        mp.setattr(replace.end.compute_lifecycle, "grant_deadline", lambda m, r: deadline)
        mp.setattr(replace.end.compute_lifecycle, "resume_grant", extend)
        mp.setattr(replace.candidates.compute_admission, "local", lambda m, h, r: r["compute"])
        mp.setattr(replace.candidates.compute_admission, "launch", launch)
        mp.setattr(replace.compute_configurations, "places", lambda m: {"free": 4})
        mp.setattr(replace.candidates.look, "measure", probe)
        mp.setattr(replace.compute_fitness, "assess", lambda m, rows, measured: {})
        mp.setattr(replace.candidates.look, "check", lambda *a: {"ok": True})
        mp.setattr(replace.candidates.look, "on_machine", remote)
        mp.setattr(replace.work.compute_copy, "command", copy)
        mp.setattr(replace.compute_job, "ask", jobs)
        mp.setattr(replace.compute_job, "follow", follow)
        mp.setattr(replace.compute_job, "upload_setup", upload)
        mp.setattr(replace.work.compute_calls, "pull", pull)
        mp.setattr(replace.end.compute_lifecycle, "down", down)
        mp.setattr(replace.end.compute_fleet_end, "holdings", lambda *a: (empty, None))
        mp.setattr(replace.end.compute_fleet_end, "remains", lambda *a, **kw: {"state": "empty", "holdings": empty})
        outside = dict(paths=[], fingerprints=[], more=0, complete=True, home="/home/user")
        mp.setattr(compute_replace_left, "look", lambda *a, **kw: outside)
        mp.setattr(compute_unsaved, "local", lambda *a: None)
        mp.setattr(compute_unsaved, "gone", lambda *a: False)
        mp.setattr(compute_unsaved, "look", lambda *a: dict(complete=True, data=[], repositories=[], looked_in=[]))
        if access:
            mp.setattr(replace.end, "GROUP_WAIT_S", 0)
            rig.configure(mp, manager)
            if stop in ("missing-credential", "lost-credential"):
                from dot_bridge import compute_guest_tailnet
                from dot_bridge.errors import BridgeError

                def credentials(m, member):
                    if stop == "missing-credential" or manager.record(old)["compute"].get("replacement_retire"):
                        raise BridgeError("The enrollment credential is unavailable.", code="tailnet_unavailable")
                    return rig.service()

                mp.setattr(compute_guest_tailnet, "workers", credentials)
        if stop == "try-unfinished":
            from dot_bridge.errors import ValidationError

            before = manager.records()
            with pytest.raises(ValidationError, match="original options"):
                replace.command(manager, "work", yes=True, end_old=True)
            assert manager.records() == before
            return
        if stop == "resume-end":
            return replace.command(manager, "work", yes=True, end_old=True)
        report, code = replace.command(
            manager,
            "work",
            setup_file=folder / "init.sh",
            yes=True,
            end_old=not retained,
            trial="first/untracked",
            expect=["first/trial-result"],
            inputs=["first"],
        )
        if stop in ("delayed-loss", "delayed-clean", "delayed-delete", "delayed-kill"):
            assert not code, report
            new = report["machines"][0]["replacement"]
            # The winner actually contains a nested trial addition absent from the source.
            assert (disk(new) / "first/trial-result").is_file()
            report, code = replace.command(manager, "work", yes=True, end_old=True)
            result = report["machines"][0]
            assert code == int(stop == "delayed-loss"), result
            assert result["state"] == ("kept" if code else "replaced")
            assert (manager.record(old) is not None) == bool(code)
            assert manager.record(new)["compute"]["alias"] == "work"
            return
        if stop == "short":
            assert extensions == [old]
            assert manager.record(old)["compute"]["grant"] == deadline + 18000
        if timer:
            assert code == 0, report
            check_timer(manager, old, disk, mp, die, report["machines"][0])
            return
        if access and stop == "missing-credential":
            found = report["machines"][0]
            assert code == 1 and found["reason"] == "replacement_access_in_use" and "credential" in found["detail"]
            assert set(manager.records()) == {old, LOCAL}
            assert not any(c.get("handle") for c in found["candidates"])
            assert manager.record(old)["compute"]["alias"] == "work"
            return
        if access and stop == "lost-credential":
            found = report["machines"][0]
            assert code == 1 and found["stage"] == "park" and found["state"] == "pending"
            assert "work.dbr" in found["detail"] and "credential" in found["detail"]
            assert manager.record(found["replacement"])["compute"]["alias"] == "work" and manager.record(old)
            mp.setattr(compute_guest_tailnet, "workers", rig.service)
            report, code = replace.command(
                manager, "work", yes=True, end_old=not retained, setup_file=folder / "init.sh"
            )
        if access and code and report["machines"][0]["stage"] == "doors":
            machine = report["machines"][0]
            assert machine["reason"] == "replacement_group_pending" and manager.record(old)
            assert (
                rig.machine(old).list is not None
                and rig.machine(FOREIGN).list["known_hosts"].find(rig.machine(old).says["host"]) >= 0
            )
            replace.end.compute_group.tend(rig.remote, FOREIGN, rig.remote.record(FOREIGN))
            report, code = replace.command(
                manager, "work", yes=True, end_old=not retained, setup_file=folder / "init.sh"
            )
    if stop in ("no-capacity", "no-better", "job-runs", "interrupt-copy"):
        found = report["machines"][0]
        assert manager.record(old)["compute"]["alias"] == "work"
        if stop == "interrupt-copy":
            assert code == 130 and found["reason"] == "interrupted" and found["replacement"]
            return
        assert code == 1 and set(manager.records()) == {old}
        if stop == "job-runs":
            assert found["next_argv"][-4:] == ["job", "wait", old, "training"] and "training" in found["detail"]
            assert not any(c.get("handle") for c in found["candidates"])
        else:
            assert found["reason"] == {"no-capacity": "no_capacity", "no-better": "no_better_machine"}[stop]
            assert len([c for c in found["candidates"] if c.get("ended")]) == (3 if stop == "no-capacity" else 4)
        return
    assert code == 0, report
    machine = report["machines"][0]
    assert machine["source"] == old
    if retained:
        assert manager.record(old)["state"] == "running"
        assert manager.record(old)["compute"]["alias"] == "work-old"
        assert machine["source_name"] == "work-old" and machine["source_retained"]
        assert manager.record(machine["replacement"])["compute"]["schema"] == 2
        assert "saved_source" not in manager.record(old)["compute"]
        assert len(manager.records()) == (3 if access else 2)
        if access:
            assert rig.machine(old).list is None
    elif access:
        assert set(manager.records()) == {LOCAL, machine["replacement"]}
        rig.after(machine["replacement"])
    else:
        assert len(manager.records()) == 1 and machine["replacement"] in manager.records()
    dest = disk(machine["replacement"])

    # Each disk installs its own setup script. Check its contents and mode independently of installation time.
    def setup_files(root):
        return {
            path.relative_to(root): (path.read_bytes(), path.stat().st_mode)
            for path in (root / ".dot-bridge-setup").rglob("*")
            if path.is_file()
        }

    assert setup_files(disk(old)) == setup_files(dest)
    source_files = replace_files.inventory(disk(old), exclude=replace_files.OWN)
    if retained:
        assert machine["replacement"] in (disk(old) / replace_files.MOVE_NOTICE).read_text()
        assert (
            source_files.pop(replace_files.MOVE_NOTICE)
            == manager.record(old)["compute"]["replacement_old"]["notice_digest"]
        )
    assert source_files == replace_files.inventory(dest, exclude=replace_files.OWN, additions=["first/trial-result"])
    assert (dest / "first" / "trial-result").read_text() == "pass"
    assert len(list((dest.parent / "jobs").iterdir())) == 2


def check_timer(manager, old, disk, mp, die, machine):
    from dot_bridge import compute_lifecycle as life, events
    from dot_bridge.compute_session import resolve_handle

    assert resolve_handle(manager, "work-old") == old
    member = manager.record(old)["compute"]
    note = member["replacement_old"]
    assert not life.renewal_due(manager.record(old), member["grant"], member["grant"] - 60)
    assert note["files"] == replace_files.inventory(
        disk(machine["replacement"]), exclude=replace_files.OWN, additions=["first/trial-result"]
    )
    assert (disk(old) / "first" / "untracked").read_text() == "late write"
    initial = note["grant"]
    ledger = manager.home / "extended"

    def resume(m, w, row, grant, now):
        assert w == old and grant == initial
        ledger.touch(exist_ok=False)
        die("timer-reply")
        return initial + 18000

    mp.setattr(life, "resume_grant", resume)

    def grant_deadline(m, row):
        if row["compute"]["generation"] == note["new"]:
            return initial + 36000
        return initial + 18000 if ledger.exists() else initial

    mp.setattr(life, "grant_deadline", grant_deadline)
    append = events._append

    def notice(*args, **kwargs):
        result = append(*args, **kwargs)
        if args[1] == "machine.replaced_has_changes":
            die("timer-notice")
        return result

    mp.setattr(events, "_append", notice)
    store = manager._store

    def persist(worker, row, **kw):
        store(worker, row, **kw)
        saved = row["compute"]["replacement_old"]
        if (saved.get("finding") or "").startswith("workspace changed: /workspace/first"):
            die("timer-confirmed" if saved.get("guard") else "timer-decision")

    mp.setattr(manager, "_store", persist)
    life.renew(manager, old, initial - 1800)
    life.renew(manager, old, initial - 1700)
    assert ledger.exists() and manager.record(old)["compute"]["grant"] == initial + 18000
    assert (
        len([e for e in events.read(manager.home, None, fitness=True) if e["kind"] == "machine.replaced_has_changes"])
        == 1
    )


@pytest.mark.parametrize(
    "border",
    [
        *(("retain-" if s == "retain" else "") + "before-" + s for s in STAGES[:-1]),
        *(("retain-" if s == "retain" else "") + "after-" + s for s in STAGES[1:]),
        "claim",
        *("retain-timer-" + step for step in ("alias", "scan", "decision", "reply", "confirmed", "notice")),
        "retain-before-handover",
        "retain-after-publish",
        "retain-final-reply",
        "retain-notice-before-ack",
        "retain-access-door-withdrawn",
        *("access-before-" + s for s in ("park", "claim", "doors", "withdraw")),
        *("access-after-" + s for s in ("park", "claim", "doors", "withdraw")),
        *("access-" + s for s in ("rename-source", "rename-candidate", "door-published", "door-withdrawn")),
        "copy-ack",
        "installed-second",
        *(["exchange-before", "exchange-after"] if sys.platform.startswith("linux") else []),
        "setup-ack",
        "trial-ack",
        "spare-release",
        "discard",
        "final-reply",
    ],
)
def test_resume_after_process_exit(tmp_path, border):
    args = [sys.executable, str(Path(__file__).resolve()), str(tmp_path)]
    assert subprocess.run([*args, border], timeout=25).returncode == (
        -signal.SIGKILL if sys.platform.startswith("linux") else 73
    )
    # Check the public trees while the first process is dead, before any recovery can repair them.
    manager = Environments(tmp_path, None, None)
    for entry in ("first", "second"):
        content = "second version" if border.startswith("exchange-") and entry == "second" else entry
        paths = [tmp_path / h / "workspace" / entry / "untracked" for h in manager.records()]
        if border == "retain-timer-alias" and entry == "first":
            content = "late write"
        assert any(p.is_file() and p.read_text() == content for p in paths)
    subprocess.run([*args, "resume"], check=True, timeout=25)


@pytest.mark.parametrize("outcome", ["no-capacity", "no-better", "job-runs", "interrupt-copy"])
def test_refused_replacement_keeps_original_name(tmp_path, outcome):
    emulate(tmp_path, outcome)


@pytest.mark.parametrize("failure", ["missing-credential", "lost-credential"])
def test_access_failure_preserves_the_current_alias_and_disks(tmp_path, failure):
    emulate(tmp_path, "access-" + failure)


def test_handover_rechecks_shortened_service_grant(tmp_path):
    emulate(tmp_path, "retain-short")


def test_replacement_keeps_both_leases(tmp_path):
    emulate(tmp_path, "retain-normal")


if __name__ == "__main__":
    emulate(Path(sys.argv[1]), sys.argv[2])


@pytest.mark.parametrize("case", ["delayed-clean", "delayed-loss", "delayed-delete"])
def test_deferred_end_checks_the_two_workspaces_after_the_trial(tmp_path, case):
    emulate(tmp_path, "retain-" + case)


def local_git(path, *args):
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=fixture",
            *args,
        ],
        env=dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull),
    )


@pytest.mark.parametrize("case", ["unfinished", "new-commit", "old-edit"])
def test_retained_git_disks_survive_process_death(tmp_path, case):
    seed = tmp_path / "seed"
    seed.mkdir()
    local_git(seed, "init", "-q")
    (seed / "tracked").write_bytes(b"first")
    local_git(seed, "add", "tracked")
    local_git(seed, "commit", "-qm", "base")
    head = local_git(seed, "rev-parse", "HEAD")

    stop = "before-handover" if case == "unfinished" else "delayed-kill"
    args = [sys.executable, str(Path(__file__).resolve()), str(tmp_path), "retain-" + stop]
    assert subprocess.run(args, timeout=25).returncode == (-signal.SIGKILL if sys.platform.startswith("linux") else 73)
    manager = Environments(tmp_path, None, None)
    old, new = sorted(manager.records(), key=lambda h: "replacement_old" not in manager.record(h)["compute"])
    projects = {h: tmp_path / h / "workspace/project" for h in (old, new)}
    assert all(local_git(path, "rev-parse", "HEAD") == head for path in projects.values())
    if case == "unfinished":
        emulate(tmp_path, "try-unfinished")
        emulate(tmp_path, "resume")
        assert set(manager.records()) == {old, new}
        return
    row = manager.record(old)
    assert row["state"] == "cleanup_pending" and row["compute"]["saved_source"]["replacement"]["retained"]
    (projects[new] / "tracked").write_bytes(b"new version")
    local_git(projects[new], "commit", "-qam", "after the check")
    if case == "old-edit":
        (projects[old] / "tracked").write_bytes(b"late save")
    report, code = emulate(tmp_path, "resume-end")
    machine = report["machines"][0]
    if case == "old-edit":
        assert code and machine["state"] == "kept" and machine["reason"] == "saved_source_changed"
        assert manager.record(old)["state"] == "running" and "saved_source" not in manager.record(old)["compute"]
        assert (projects[old] / "tracked").read_bytes() == b"late save"
        assert machine["changed_paths"] == ["/workspace/project/tracked"]
        assert "/workspace/project/tracked" in machine["detail"]
        assert machine["next_argv"][-3:] == ["replace", "work", "--end-old"]
    else:
        assert not code and machine["state"] == "replaced" and set(manager.records()) == {new}
    assert local_git(projects[new], "rev-parse", "HEAD") != head
