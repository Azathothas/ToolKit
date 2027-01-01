# SPDX-License-Identifier: 0BSD
from dot_bridge import compute_clone_proof as proof


def inventory(files, **extra):
    return dict(
        files=files,
        unknown=[],
        packages={},
        users=[],
        groups=[],
        units=[],
        crontabs=[],
        containers={},
        processes=[],
        **extra,
    )


def test_proof_lists_intentional_differences_and_blocks_stale_source():
    rows = [
        dict(path="/workspace/work", bytes=3, reason="present on source"),
        dict(path="/workspace/.env", bytes=7, reason="secret excluded"),
        dict(path="/etc/machine-id", bytes=32, reason="machine identity excluded"),
    ]
    report = proof.compare(
        inventory(rows),
        {"/workspace/work": "before"},
        {"/workspace/work": "after"},
        {"/workspace/work": "before"},
        inventory([]),
    )
    assert report["state"] == "unverified" and report["differ"] == [
        {"path": "/workspace/work", "reason": "source changed after copy"}
    ]
    assert {row["path"] for row in report["intentional"]} == {"/workspace/.env", "/etc/machine-id"}
    assert "after" not in str(report["intentional"])
    assert "next" not in report


def test_matching_bytes_do_not_hide_unreadable_areas_or_packaging_misses():
    source = inventory([dict(path="/workspace/file", bytes=4, reason="present on source")])
    source["packages"] = {"pip": [dict(name="pkg", version="1")]}
    source["unknown"] = ["/home/user/unreadable"]
    receipt = {"/workspace/file": "match"}
    report = proof.compare(source, receipt, receipt, receipt, inventory([]))
    assert report["equal"] == ["/workspace/file"]
    assert report["missing_packages"] == [{"manager": "pip", "name": "pkg", "version": "1"}]
    assert report["unknown"] == source["unknown"] and report["state"] == "unverified"


def test_verified_copy_stops_before_name_handover():
    source = inventory([dict(path="/workspace/file", bytes=4, reason="present on source")])
    receipt = {"/workspace/file": "match"}
    report = proof.compare(source, receipt, receipt, receipt, inventory([]))
    assert report["state"] == "verified" and report["name_moved"] is False


def test_copy_a_prepared_pair_refreshes_source_and_checks_both_disks(tmp_path):
    import os
    import shutil
    import subprocess
    import sys
    import pytest
    from dot_bridge import compute_clone_guest as guest, compute_clone_routes as routes
    from dot_bridge import compute_clone_prepared as prepared

    if os.name != "posix" or not shutil.which("tar") or b"GNU tar" not in subprocess.check_output(["tar", "--version"]):
        pytest.skip("requires GNU tar on the lease")
    source = tmp_path / "source"
    work = source / "workspace"
    work.mkdir(parents=True)
    data = work / "data"
    data.write_text("before")
    (work / ".env").write_text("private fixture")
    sink = tmp_path / "receiver"
    sink.mkdir(mode=0o700)
    stage = tmp_path / "stage"
    scans = 0

    def scan():
        nonlocal scans
        scans += 1
        if scans == 2:
            data.write_text("after")
        return guest.inventory(source, run=lambda *args: None, privileged=True)

    def send(path):
        return routes.transfer(
            path,
            {"direct": [sys.executable, "-IB", routes.__file__, "receive", str(sink)]},
            sample_seconds=0.01,
            streams=(1,),
        )

    def destination(verb, body):
        return prepared.destination(verb, body, stage, sink, lambda: guest.inventory(stage, run=lambda *args: None))

    result = prepared.stage(source, tmp_path, scan, send, destination)
    assert scans >= 3 and (stage / "workspace/data").read_text() == "after"
    assert result["proof"]["equal"] == ["/workspace/data"]
    assert result["proof"]["state"] == "unverified"
    assert not (stage / "workspace/.env").exists()
    assert result["name_moved"] is False and result["state"] == "staged"


def test_guest_program_checks_disk_before_any_mutation(tmp_path):
    import hashlib
    import json
    import subprocess
    import sys
    from dot_bridge import compute_clone_wire as wire

    marker = tmp_path / "workspace/.dot-bridge-lease"
    marker.parent.mkdir()
    marker.write_text("first")
    private = tmp_path / "private"
    request = dict(
        id="a" * 24, kind="workspace", disk_hash=hashlib.sha256(b"second").hexdigest(), verb="previous", body={}
    )

    def call():
        program = wire.program(request, root=tmp_path, private=private)
        answer = subprocess.run([sys.executable, "-IB", "-"], input=program, capture_output=True, check=True)
        return json.loads(answer.stdout)

    assert call() == {"error": "clone_disk_changed"}
    assert not private.exists()
    request["disk_hash"] = hashlib.sha256(b"first").hexdigest()
    assert call() == {"value": None}


def test_excluded_entry_in_staging_blocks_proof_even_if_bytes_match():
    source = inventory([dict(path="/etc/machine-id", bytes=32, reason="machine identity excluded")])
    receipt = {"/etc/machine-id": "equal"}
    report = proof.compare(source, receipt, receipt, receipt, inventory([]))
    assert report["state"] == "unverified"
    assert not report["equal"]
    assert report["differ"] == [dict(path="/etc/machine-id", reason="excluded file present in staging")]


def test_final_report_names_whole_and_partial_omissions_without_double_counting():
    root = "/home/user"
    rows = [
        dict(path=root, kind="directory", bytes=408, reason="present on source"),
        dict(path=root + "/transfer", kind="directory", bytes=401, reason="present on source"),
        dict(path=root + "/transfer/work", kind="file", bytes=401, reason="present on source"),
        dict(path=root + "/.ssh", kind="directory", bytes=5, reason="secret excluded"),
        dict(path=root + "/.ssh/token", kind="file", bytes=5, reason="secret excluded"),
        dict(path=root + "/note", kind="file", bytes=2, reason="present on source"),
        dict(path=root + "/other", kind="directory", bytes=0, reason="external mount excluded"),
    ]
    receipt = {root: "dir", root + "/note": "ok"}
    report = proof.compare(inventory(rows), receipt, receipt, receipt, inventory([]))
    assert report["state"] == "unverified"
    assert report["folders_left_behind"] == [
        dict(path=root, bytes=406, reason="some entries not verified"),
        dict(path=root + "/.ssh", bytes=5, reason="secret excluded"),
        dict(path=root + "/other", bytes=None, reason="external mount excluded"),
        dict(path=root + "/transfer", bytes=401, reason="missing from copy"),
    ]
    assert report["missing"][0]["bytes"] == 401
    assert report["intentional"][0]["bytes"] == 5


def test_fresh_pinned_logins_bracket_both_restarts(tmp_path, monkeypatch):
    import sys
    import pytest
    from dot_bridge import compute_clone as clone, compute_replace_work as work, compute_session
    from dot_bridge.errors import BridgeError

    monkeypatch.setattr(clone, "OFFERED", True)
    item = dict(stage="copy", handle="old", id="a" * 24, candidates={"best": {"handle": "new"}}, winner="best")
    pins = {"old": "first", "new": "second"}
    monkeypatch.setattr(work, "recorded_disk", lambda manager, item, worker: (worker, {"workspace": worker}))
    monkeypatch.setattr(clone, "host_pins", lambda row: [pins[row]])
    events = []
    for worker in pins:
        folder = tmp_path / worker / ".local/state/login"
        folder.mkdir(parents=True)
        (folder / "node").write_text(worker)

    def ssh(manager, worker, row, route, command):
        events.append(worker)
        assert command == ["read-node"]
        return [
            sys.executable,
            "-IB",
            "-c",
            "import pathlib,sys;print(pathlib.Path(sys.argv[1]).read_text())",
            str(tmp_path / worker / ".local/state/login/node"),
        ], None

    monkeypatch.setattr(compute_session, "ssh_invocation", ssh)

    def restart(manager, reservation, worker, service):
        assert worker == "new" and reservation == item
        events.append(service)
        return True

    def check(action=restart, state="verified"):
        return clone.verify_activation(
            None, item, dict(state=state, name_moved=False), node_command=["read-node"], restart=action
        )

    with pytest.raises(BridgeError):
        check(state="unverified")
    assert not events
    assert check() == dict(state="verified", name_moved=False)
    assert events == ["old", "new", "login", "network", "new", "old"]
    events.clear()
    pins["new"] = "first"
    with pytest.raises(BridgeError):
        check()
    assert "login" not in events
    pins["new"] = "second"

    def collision(*args):
        (tmp_path / "new/.local/state/login/node").write_text("old")
        return restart(*args)

    with pytest.raises(BridgeError):
        check(collision)
    events.clear()
    with pytest.raises(BridgeError):
        check()
    assert "login" not in events
    (tmp_path / "new/.local/state/login/node").write_text("new")
    with pytest.raises(BridgeError):
        check(lambda *args: False)

    def broken(*args):
        (tmp_path / "new/.local/state/login/node").unlink(missing_ok=True)
        return restart(*args)

    with pytest.raises(BridgeError):
        check(broken)


def test_unchanged_second_pass_skips_transfer_and_still_checks_destination(tmp_path):
    import os
    import shutil
    import subprocess
    import pytest
    from dot_bridge import compute_clone_prepared as prepared

    if os.name != "posix" or not shutil.which("tar") or b"GNU tar" not in subprocess.check_output(["tar", "--version"]):
        pytest.skip("requires GNU tar")
    source = tmp_path / "source"
    source.mkdir()
    (source / "work").write_text("same")
    seen = inventory([dict(path="/work", bytes=4, kind="file", reason="present on source")])
    calls = []

    def send(path):
        import hashlib

        return dict(
            bytes=path.stat().st_size,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            decisions=[],
            measurements=[],
        )

    def remote(verb, body):
        calls.append(verb)
        if verb == "inspect":
            return dict(manifest={}, inventory=inventory([]))

    result = prepared.stage(source, tmp_path, lambda: seen, send, remote)
    assert calls == ["previous", "apply", "inspect"]
    assert result["passes"][1]["bytes"] == 0
    assert result["proof"]["state"] == "unverified"
    assert result["proof"]["differ"] == [dict(path="/work", reason="destination differs")]


def test_second_source_cannot_begin_while_first_program_runs(tmp_path, monkeypatch):
    import hashlib
    import subprocess
    import sys
    from dot_bridge import compute_clone_wire as wire

    marker = tmp_path / "workspace/.dot-bridge-lease"
    marker.parent.mkdir()
    marker.write_text("fixture")
    request = dict(
        id="b" * 24, kind="workspace", disk_hash=hashlib.sha256(b"fixture").hexdigest(), verb="stage", body={}
    )
    private = tmp_path / "private"
    folder = private / request["id"]
    private.mkdir(mode=0o700)
    folder.mkdir(mode=0o700)
    monkeypatch.setattr(wire, "stage", lambda *args: "ran")
    script = """import sys
from pathlib import Path
from dot_bridge.compute_clone_files import stage_lock
with stage_lock(Path(sys.argv[1])/"source"):
    print("ready",flush=True)
    sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(folder)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        try:
            assert process.stdout.readline() in (b"ready\n", b"ready\r\n")
            assert wire.serve(request, tmp_path, private) == {"error": "clone_staging_conflict"}
        finally:
            process.communicate(b"done\n", timeout=10)
    assert wire.serve(request, tmp_path, private) == {"value": "ran"}


def test_busy_first_pass_rescans_and_excludes_new_sign_in(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess
    import pytest
    from dot_bridge import compute_clone_prepared as prepared, compute_clone_guest as guest

    if os.name != "posix" or not shutil.which("tar") or b"GNU tar" not in subprocess.check_output(["tar", "--version"]):
        pytest.skip("requires GNU tar")
    root = tmp_path / "source"
    work = root / "workspace"
    work.mkdir(parents=True)
    changing = work / "ordinary"
    changing.write_text("initial")
    (work / "data").write_text("keep")
    pack = prepared.files.pack
    attempts = []

    def moving(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            changing.write_text('{"access_token":"fixture-only"}')
        return pack(*args, **kwargs)

    monkeypatch.setattr(prepared.files, "pack", moving)
    stage = tmp_path / "stage"
    received = tmp_path / "receiver"

    def send(path):
        import hashlib

        data = path.read_bytes()
        assert b"fixture-only" not in data
        digest = hashlib.sha256(data).hexdigest()
        folder = received / digest
        folder.mkdir(parents=True)
        (folder / "archive").write_bytes(data)
        return dict(bytes=len(data), sha256=digest, decisions=[], measurements=[])

    def remote(verb, body):
        return prepared.destination(verb, body, stage, received, lambda: inventory([]))

    def scan():
        return guest.inventory(root, run=lambda *_: None, privileged=True)

    result = prepared.stage(root, tmp_path, scan, send, remote)
    assert len(attempts) == 2 and len(result["passes"]) == 2
    assert result["proof"]["equal"] == ["/workspace/data"]
    assert not (stage / "workspace/ordinary").exists()


def test_final_inspection_reads_stage_once_and_rejects_stale_receipt(tmp_path, monkeypatch):
    import pytest
    from dot_bridge import compute_clone_prepared as prepared

    stage = tmp_path / "stage"
    stage.mkdir()
    data = stage / "work"
    data.write_text("first")
    receipt = prepared.files.manifest(stage, ["/work"])
    prepared.save(tmp_path / "stage.receipt", dict(previous=receipt))
    read = prepared.files.manifest
    checks = []

    def count(*args, **kwargs):
        checks.append(True)
        return read(*args, **kwargs)

    monkeypatch.setattr(prepared.files, "manifest", count)

    def check():
        return prepared.destination("inspect", {}, stage, tmp_path, lambda: inventory([]))

    assert check()["manifest"] == receipt and len(checks) == 1
    data.write_text("other")
    with pytest.raises(prepared.files.Conflict):
        check()


def test_bundled_guest_can_open_the_next_control_login(tmp_path):
    from pathlib import Path
    import shutil
    import subprocess
    import sys
    from dot_bridge import compute_clone_wire as wire

    if sys.platform != "linux":
        import pytest

        pytest.skip("The source guest opens the second guest login on Linux")
    package = tmp_path / "dot_bridge"
    package.mkdir()
    (package / "__init__.py").touch()
    for module in wire.MODULES:
        shutil.copy(Path(wire.__file__).with_name(module + ".py"), package)
    program = """
import sys
sys.path.insert(0, sys.argv[1])
from dot_bridge.compute_clone_wire import call
reply = "import sys; sys.stdin.buffer.read(); print('{\\"value\\":true}')"
assert call([sys.executable, "-IS", "-c", reply], {"verb": "ping"}, timeout=15) is True
"""
    subprocess.run([sys.executable, "-IS", "-c", program, str(tmp_path)], check=True, timeout=30)


def test_only_image_store_already_on_candidate_is_intentional():
    row = dict(path="/storage", reason="container storage needs an application backup", bytes=1)
    source = inventory([row])
    source["containers"]["podman"] = dict(images=["baseline"], volumes=[], containers=[], graph="/storage")
    other = inventory([])
    assert proof.compare(source, {}, {}, {}, other)["missing"]
    other["containers"]["podman"] = dict(images=["baseline"])
    seen = proof.compare(source, {}, {}, {}, other)
    assert not seen["missing"] and not seen["settings_to_verify"]
    assert "image" in seen["intentional"][0]["reason"]
