# SPDX-License-Identifier: 0BSD
"""Kill a replacement with an on-disk service double. A second interpreter recovers through the same entry point."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dot_bridge import compute_replace as replace
from dot_bridge import compute_save, compute_unsaved, replace_files
from dot_bridge.compute_replace_plan import Plan, STAGES
from dot_bridge.env_access import Environments


def emulate(folder, stop):
    manager = Environments(folder, None, None)
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    old = "env-" + "a" * 32

    def disk(worker):
        return folder / worker / "workspace"

    def die(at):
        if stop == at:
            os._exit(73)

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
            class_name="dot_draft",
            **extra,
        )
        manager._store(worker, dict(mode="draft", state="running", compute=member))

    if not manager.path.exists():
        record(old, "work")
        for name in ("first", "second"):
            tree = disk(old) / name
            tree.mkdir()
            (tree / "untracked").write_text(name)

    def launch(m, args):
        if args.resume:
            return {"handle": args.resume}, 0
        worker = "env-" + ("%032x" % int(args.name.rsplit("-", 1)[1]))
        record(worker, args.name, replacement_id=args.replacement_id, fleet=args.fleet)
        die("claim")
        return {"handle": worker}, 0

    def probe(m, worker, urls, download):
        return worker, dict(
            seconds=4 if worker == old else 1,
            boot="b",
            download=dict(state="complete", target="t", mb_s=10),
            network=dict(asked=6, failed=0, slow=0),
        )

    def remote(m, row, argv, timeout):
        worker = row["compute"]["generation"]
        verb, ident, kind, mark, *args = argv[4:]
        assert mark == worker[4:] and kind == "workspace"
        root = disk(worker)
        if verb == "repos":
            result = replace_files.git_receipt(root)
        elif verb == "inventory":
            result = replace_files.inventory(root)
        else:
            name, digest = args
            stage = root.parent / ".cache" / "dot-bridge" / ("replace-" + ident) / (digest + ".tar")
            stage.parent.mkdir(parents=True, exist_ok=True)
            if verb == "pack":
                replace_files.pack(root / name, stage, digest)
            elif verb == "install":
                replace_files.install(root / name, stage, digest)
                die("installed-" + name)
            result = str(stage)
        return dict(exit_code=0, stdout=json.dumps(result))

    def copy(m, args):
        left, right = (v.split(":", 1)[1] for v in (args.source, args.destination))
        shutil.copyfile(left, right)
        die("copy-ack")
        return {"published": True}, 0

    def down(m, handle, say, **options):
        row = m.record(handle)
        if receipt := options.get("saved_source"):
            assert handle == old and row["compute"]["replacement_retire"]
            row["compute"]["saved_source"] = receipt
            compute_save.check_before_discard(m, handle, row)
        else:
            assert row["compute"].get("fleet")
        m._store(handle, None)
        die("discard" if handle == old else "spare-release")
        return {}, 0

    def jobs(m, handle, action, **options):
        return {"jobs": []}, 0

    def advance(p, data, item):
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
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Plan, "advance", advance)
        mp.setattr(Plan, "save", save)
        mp.setattr(replace, "local", lambda *a: None)
        mp.setattr(replace.end.compute_draft, "local", lambda *a: None)
        mp.setattr(replace.candidates.compute_admission, "launch", launch)
        mp.setattr(replace.compute_configurations, "places", lambda m: {"free": 4})
        mp.setattr(replace.candidates.look, "measure", probe)
        mp.setattr(replace.candidates.look, "check", lambda *a: {"ok": True})
        mp.setattr(replace.candidates.look, "on_machine", remote)
        mp.setattr(replace.work.compute_copy, "command", copy)
        mp.setattr(replace.compute_job, "ask", jobs)
        mp.setattr(replace.end.compute_lifecycle, "down", down)
        mp.setattr(replace.end.compute_fleet_end, "holdings", lambda *a: (empty, None))
        mp.setattr(replace.end.compute_fleet_end, "remains", lambda *a, **kw: {"state": "empty", "holdings": empty})
        mp.setattr(compute_unsaved, "local", lambda *a: None)
        mp.setattr(compute_unsaved, "gone", lambda *a: False)
        mp.setattr(compute_unsaved, "look", lambda *a: dict(complete=True, data=[], repositories=[], looked_in=[]))
        report, code = replace.command(manager, "work")
    assert code == 0, report
    machine = report["machines"][0]
    assert machine["source"] == old
    assert len(manager.records()) == 1 and machine["replacement"] in manager.records()
    assert replace_files.inventory(disk(old)) == replace_files.inventory(disk(machine["replacement"]))


@pytest.mark.parametrize(
    "border",
    [
        *("before-" + s for s in STAGES[:-1]),
        *("after-" + s for s in STAGES[1:]),
        "claim",
        "copy-ack",
        "installed-second",
        "spare-release",
        "discard",
        "final-reply",
    ],
)
def test_resume_after_process_exit(tmp_path, border):
    args = [sys.executable, str(Path(__file__).resolve()), str(tmp_path)]
    assert subprocess.run([*args, border], timeout=25).returncode == 73
    subprocess.run([*args, "resume"], check=True, timeout=25)


if __name__ == "__main__":
    emulate(Path(sys.argv[1]), sys.argv[2])
