"""Run the PC implementation against recorded Linux answers, without a shell or a Linux filesystem."""

import base64
import errno
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import cli, compute_checkpoint, compute_fleet_end, compute_guest, compute_save, fileio, owner_only

RECORD = Path(__file__).with_name("fixtures") / "compute-save.json"


@pytest.fixture(params=["plain", "guest"])
def pc(request, lease, tmp_path, monkeypatch, capsys):  # noqa: F811
    manager = lease.m
    row = manager.record(HANDLE)
    row["compute"]["alias"] = "work"
    if request.param == "guest":
        row["compute"]["guest_options"] = {}
    else:
        row["compute"].pop("guest_options", None)
    manager._store(HANDLE, row)
    fixture = json.loads(RECORD.read_bytes())
    dest = tmp_path / "OneDrive - Work" / "Lease save"
    state = SimpleNamespace(dest=dest, manager=manager, reads=[], rechecks=[])
    objects = {name: base64.b64decode(data) for name, data in fixture["objects"].items()}

    def read(path):
        name = path.rsplit("/", 1)[1]
        state.reads.append(name)
        return objects[name]

    state.read = read

    def execute(argv):
        if argv[:3] == ["rm", "-rf", "--"]:
            return {"exit_code": 0}
        assert argv[:3] == ["python3", "-IB", "-c"]
        script = argv[3]
        if script == compute_save.RECHECK:
            state.rechecks.append(argv[4:])
            return {"exit_code": 0, "stdout": "a" * 64 if argv[-1] == "keep" else ""}
        if script == compute_checkpoint.READ_RANGE:
            value = state.read(argv[4])
            offset, size, total = map(int, argv[5:])
            assert len(value) == total
            return {"exit_code": 0, "stdout": base64.b64encode(value[offset : offset + size]).decode("ascii")}
        assert "\nprepare(Path(" in script
        assert len(script.encode()) <= 65_535
        answer = fixture["answers"]["credentials" if script.endswith(", True)") else "default"]
        raw = json.dumps(answer, sort_keys=True).encode()
        objects["manifest"] = raw
        return {"exit_code": 0, "stdout": json.dumps({"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})}

    monkeypatch.setattr(manager.service, "execute", lambda env, argv, **kw: execute(argv))
    monkeypatch.setattr(manager.service, "read_file", lambda env, path, **kw: state.read(path))
    monkeypatch.setattr(compute_guest, "direct", lambda manager, row, argv, **kw: execute(argv))
    held = dict(jobs=[], containers=[], volumes=[], files=[], missed=[])
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *a: (held, None))
    monkeypatch.setattr(compute_checkpoint, "machine_proof", lambda *a: None)
    monkeypatch.setattr(compute_save, "check_machine", lambda *a: None)
    monkeypatch.setattr("dot_bridge.env_access.Environments", lambda *a: manager)

    def command(action="save", *args):
        argv = [action, "work", *(["--save"] if action == "down" else []), str(dest), *args]
        code = cli.main(["--codex-home", str(manager.home), "compute", *argv])
        return code, json.loads(capsys.readouterr().out)

    state.command = command
    return state


def test_recorded_linux_names_stay_inside_the_archive(pc, monkeypatch):
    scratch_names = set()

    class InspectBeforeCleanup(tempfile.TemporaryDirectory):
        def __exit__(self, *exc):
            folder = Path(self.name)
            if folder.is_relative_to(pc.dest):
                scratch_names.update(p.name for p in folder.rglob("*"))
            return super().__exit__(*exc)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", InspectBeforeCleanup)
    code, receipt = pc.command()
    assert code == 0, receipt
    pinned = Path(receipt["snapshot_manifest"])
    manifest = json.loads(pinned.read_bytes())
    assert manifest == json.loads((pc.dest / "manifest.json").read_bytes())
    (repo,) = manifest["repositories"]
    assert repo["path"] == "workspace/project"
    assert repo["bundles"] and repo["staged"]["bytes"] and repo["unstaged"]["bytes"]
    for item in compute_save.artifacts(manifest):
        value = (pc.dest / "objects" / item["sha256"]).read_bytes()
        assert hashlib.sha256(value).hexdigest() == item["sha256"]
    # The complete PC-side tree is independent of the lease's path syntax.
    assert {p.name for p in pc.dest.iterdir()} - {".save.lock"} == {
        ".lease-" + HANDLE,
        "objects",
        "recipes",
        "manifest.json",
        "restore.sh",
    }
    assert not list((pc.dest / (".lease-" + HANDLE)).iterdir())
    assert all(p.is_file() and compute_save.DIGEST.fullmatch(p.name) for p in (pc.dest / "objects").iterdir())
    assert list((pc.dest / "recipes").iterdir()) == [pinned.parent]
    assert {p.name for p in pinned.parent.iterdir()} == {"steps", "manifest.json", "files.tar"}
    with tarfile.open(pinned.parent / "files.tar", encoding="utf-8", errors="surrogateescape") as archive:
        paths = set(archive.getnames())
        expected = {
            "home/" + name for name in ("note", "two\nlines", "a:b", "final.", "CON", "case", "CASE", "raw-\udcff")
        }
        assert "HEAD" in scratch_names  # The PC ran Git in its scratch repository.
        assert scratch_names.isdisjoint({p.rsplit("/", 1)[-1] for p in paths} | {"project", "tracked"})
        assert paths == expected | {"home/shortcut", "workspace/" + "long-" * 30 + "/" + "deep-" * 30 + "/leaf"}
        for path in expected:
            assert archive.extractfile(path).read() == path[5:].encode("utf-8", "surrogateescape")
        assert archive.getmember("home/shortcut").issym()
        assert archive.getmember("home/shortcut").linkname == "raw-\udcff"
        assert b"home/raw-\xff" in (pinned.parent / "steps").read_bytes()


def test_interrupted_transfer_resumes_from_verified_objects(pc):
    read = pc.read
    payloads = []

    def interrupt(path):
        data = read(path)
        if not path.endswith("/manifest"):
            payloads.append(path.rsplit("/", 1)[1])
            if len(payloads) == 2:
                return bytes([data[0] ^ 1]) + data[1:]
        return data

    pc.read = interrupt
    code, receipt = pc.command()
    assert code == 1 and receipt["state"] == "failed"
    assert not (pc.dest / "manifest.json").exists()
    assert "Repeat the save" in receipt["recovery"] and receipt["reason"] == "environment_unverified"
    first, damaged = payloads
    assert (pc.dest / "objects" / first).is_file()
    assert not (pc.dest / "objects" / damaged).exists()
    pc.read = read
    pc.reads.clear()
    assert pc.command()[0] == 0
    assert first not in pc.reads and damaged in pc.reads


def test_retry_refetches_only_the_damaged_object(pc):
    assert pc.command()[0] == 0
    pc.reads.clear()
    assert pc.command()[0] == 0
    assert pc.reads == ["manifest"]
    digest = hashlib.sha256(b"note").hexdigest()
    obj = pc.dest / "objects" / digest
    obj.write_bytes(b"oops")
    pc.reads.clear()
    assert pc.command()[0] == 0
    assert pc.reads == ["manifest", digest]
    assert obj.read_bytes() == b"note"


def test_two_saves_to_one_folder(pc):
    entered, release = threading.Event(), threading.Event()
    original = pc.read

    def hold(path):
        if not entered.is_set():
            entered.set()
            assert release.wait(20)
        return original(path)

    pc.read = hold
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(compute_save.save, pc.manager, HANDLE, pc.dest)
        try:
            assert entered.wait(20)
            code, receipt = pc.command()
            assert code == 1 and receipt["state"] == "failed"
            assert "lock" in receipt["detail"] and "Wait" in receipt["recovery"]
        finally:
            release.set()
        winner, code = first.result(timeout=20)
    assert code == 0 and Path(winner["snapshot_manifest"]).is_file()


def test_full_destination_preserves_previous_receipt(pc, monkeypatch):
    code, receipt = pc.command()
    assert code == 0
    previous = Path(receipt["manifest"]).read_bytes()
    original = os.replace

    def full(src, dst):
        if Path(dst) == pc.dest / "manifest.json":
            raise OSError(errno.ENOSPC, "destination full")
        return original(src, dst)

    monkeypatch.setattr(os, "replace", full)
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *a, **kw: pytest.fail("retired"))
    code, failure = pc.command("down", "--include-credentials")
    assert code == 1 and "destination full" in failure["detail"]
    assert (pc.dest / "manifest.json").read_bytes() == Path(receipt["snapshot_manifest"]).read_bytes() == previous


@pytest.mark.parametrize("kind", ["link", "writable"])
def test_shared_rejects_links_and_writable_directories(tmp_path, kind):
    folder = tmp_path / "private"
    folder.mkdir()
    assert fileio.restrict_to_owner(folder)
    assert not owner_only.shared(folder)
    if kind == "link":
        link = tmp_path / "link"
        try:
            link.symlink_to(folder, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Creating a symbolic link requires Windows Developer Mode or link privileges")
            raise
        assert owner_only.shared(link)
    else:
        if os.name == "nt":
            subprocess.run(["icacls", str(folder), "/grant", "*S-1-1-0:W"], check=True, capture_output=True)
        else:
            folder.chmod(0o702)
        assert owner_only.shared(folder)


def test_credential_save_sets_private_directory_and_files(pc):
    # Start with an empty, readable folder. Use a SID so this works on localized Windows.
    pc.dest.mkdir(parents=True)
    if os.name == "nt":
        subprocess.run(["icacls", str(pc.dest), "/grant", "*S-1-1-0:(OI)(CI)RX"], check=True, capture_output=True)
    else:
        pc.dest.chmod(0o755)
    assert owner_only.shared(pc.dest)
    code, receipt = pc.command("save", "--include-credentials")
    assert code == 0, receipt
    obj = pc.dest / "objects" / hashlib.sha256(b"fixture private bytes").hexdigest()
    assert obj.read_bytes() == b"fixture private bytes"
    recipe = Path(receipt["snapshot_manifest"]).parent
    assert all(not owner_only.shared(p) for p in (pc.dest, pc.dest / "objects", obj, recipe, recipe / "manifest.json"))
    if os.name == "nt":
        assert all(
            not owner_only.shared(p)
            for p in (recipe / "files.tar", recipe / "steps", pc.dest / ".includes-credentials")
        )


def test_brief_sharing_violation_on_publication(pc, monkeypatch):
    assert pc.command()[0] == 0
    target = pc.dest / "manifest.json"
    # A Windows reader holds the actual file without FILE_SHARE_DELETE until the first denied replace.
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys\nf=open(sys.argv[1], 'rb')\nprint('open',flush=True)\nsys.stdin.read(1)",
            str(target),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as reader:
        assert reader.stdout.readline().strip() == b"open"
        attempts = []
        original = os.replace
        busy = PermissionError(errno.EACCES, "temporary sharing violation")
        if os.name != "nt":
            # POSIX permits replacement under an open reader. Simulate only this Windows error.
            monkeypatch.setattr(fileio, "_transient", lambda exc: exc is busy)

        def replace(src, dst):
            if Path(dst) != target:
                return original(src, dst)
            attempts.append(True)
            try:
                if os.name != "nt" and len(attempts) == 1:
                    raise busy
                return original(src, dst)
            except PermissionError:
                if reader.poll() is None:
                    reader.communicate(b"x", timeout=10)
                raise

        monkeypatch.setattr(os, "replace", replace)
        try:
            code, receipt = pc.command()
            assert code == 0 and 2 <= len(attempts) <= fileio.REPLACE_ATTEMPTS, receipt
        finally:
            if reader.poll() is None:
                reader.communicate(b"x", timeout=10)


def test_credentials_refused_if_reused_folder_cannot_be_protected(pc, monkeypatch):
    assert pc.command()[0] == 0
    previous = (pc.dest / "manifest.json").read_bytes()
    monkeypatch.setattr(compute_save, "restrict_to_owner", lambda path: False)
    pc.reads.clear()
    code, receipt = pc.command("save", "--include-credentials")
    assert code == 1 and "protect" in receipt["detail"]
    assert not pc.reads and not (pc.dest / ".includes-credentials").exists()
    assert (pc.dest / "manifest.json").read_bytes() == previous


@pytest.mark.parametrize(
    "outcome", ["matched", "changed", "unreadable", "missing_confirmation", "prior_discard", "damaged_guard"]
)
def test_deferred_retirement_rechecks_the_original_save(pc, lease, monkeypatch, outcome):  # noqa: F811
    from dot_bridge import compute_draft, compute_lifecycle

    # A different invocation reaps a saved retirement after the PC process that requested it is gone.
    saved, code = compute_save.save(pc.manager, HANDLE, pc.dest, for_retirement=True)
    assert code == 0, saved
    guard = "damaged" if outcome == "damaged_guard" else saved["saved_source"]
    compute_lifecycle.request_retirement(pc.manager, HANDLE, skip_copy=True, saved_source=guard)
    assert pc.manager.record(HANDLE)["compute"]["saved_source"] == guard
    if outcome == "prior_discard":
        row = pc.manager.record(HANDLE)
        row["discard_revision"] = 1
        pc.manager._store(HANDLE, row)
    events = []
    changed = ["/workspace/one", "/workspace/two\nlines"]
    digest = saved["saved_source"]["sha256"]

    def verify(manager, row, argv, **kwargs):
        if argv[0] == "rm":
            return {"exit_code": 0}
        assert argv[3:] == [
            compute_save.RECHECK,
            "/tmp/dot-bridge-save-" + guard["token"] + ".check/observed",
            digest,
        ]
        events.append("recheck")
        if outcome == "unreadable":
            return {"exit_code": 2, "stdout": ""}
        if outcome == "missing_confirmation":
            return {"exit_code": 0, "stdout": ""}
        if outcome in ("changed", "prior_discard"):
            return {"exit_code": 1, "stdout": json.dumps(changed)}
        return {"exit_code": 0, "stdout": digest}

    def discard(method, request):
        assert method == "DISCARD_ONBOARDING"
        events.append("discard")
        return {}

    def proof(*args):
        return (None, {"phase": "deleted"}) if "discard" in events else (1, {"phase": "running"})

    monkeypatch.setattr(compute_save, "run_in_target", verify)
    monkeypatch.setattr(compute_draft, "retirement_proof", proof)
    monkeypatch.setattr(compute_draft, "has_ended", lambda *a, **kw: False)
    monkeypatch.setattr(lease.service, "_call", discard)
    monkeypatch.setattr(pc.manager, "_wait", lambda *a, **kw: {"phase": "deleted"})
    receipt, code = compute_lifecycle.command(pc.manager, "reap", HANDLE)
    if outcome == "matched":
        assert events == ["recheck", "discard"] and code == 0, receipt
        assert pc.manager.record(HANDLE) is None
    elif outcome == "prior_discard":
        assert events == ["recheck"] and code == 1, receipt
        assert receipt["reason"] == "saved_discard_unconfirmed" and receipt["changed_paths"] == changed
        assert f"compute status {HANDLE}" in receipt["detail"]
        assert pc.manager.record(HANDLE)["compute"]["saved_source"] == guard
    else:
        assert events == ([] if outcome == "damaged_guard" else ["recheck"]) and code == 1, receipt
        assert receipt["changed_paths"] == (changed if outcome == "changed" else [])
        assert pc.manager.record(HANDLE)["state"] == "running"
        assert not pc.manager.record(HANDLE)["compute"].get("skip_final_copy")
        assert pc.manager.gc(recheck=HANDLE, compute_only=True) == {"active": [HANDLE]}


def test_stale_registry_write_cannot_drop_a_pending_save_check(pc):
    from dot_bridge import compute_lifecycle
    from dot_bridge.errors import BridgeError

    stale = dict(pc.manager.record(HANDLE))
    guard = {"token": "a" * 32, "sha256": "b" * 64}
    compute_lifecycle.request_retirement(pc.manager, HANDLE, False, saved_source=guard)
    with pytest.raises(BridgeError):
        pc.manager._store(HANDLE, stale)
    pending = pc.manager.record(HANDLE)
    assert pending["state"] == "cleanup_pending" and pending["compute"]["saved_source"] == guard
    stale_pending = dict(pc.manager.record(HANDLE))
    pending["state"] = "running"
    pending["compute"].pop("saved_source")
    pc.manager._store(HANDLE, pending, cancel_saved_retirement=guard)
    with pytest.raises(BridgeError):
        pc.manager._store(HANDLE, stale_pending)
    assert pc.manager.record(HANDLE)["state"] == "running"


def test_save_waits_through_a_timer_lock_timeout(pc, monkeypatch, capsys):
    from dot_bridge import compute_draft, compute_lifecycle
    from dot_bridge.compute_record import LeaseBusy

    contended = threading.Event()

    def short_wait(manager, worker, action):
        lock = compute_draft.operation(manager, worker, wait=0.05, action=action)
        acquire = lock.acquire

        def attempt():
            try:
                return acquire()
            except LeaseBusy:
                contended.set()
                raise

        lock.acquire = attempt
        return lock

    monkeypatch.setattr(compute_save, "operation", short_wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with compute_draft.operation(pc.manager, HANDLE, action=compute_lifecycle.CHECK_WORK):
            future = pool.submit(compute_save.save, pc.manager, HANDLE, pc.dest)
            assert contended.wait(5)
            assert "Waiting for the save directory and lease" in capsys.readouterr().err
        report, code = future.result(timeout=15)
    assert code == 0, report


def change_member(manager, **fields):
    row = manager.record(HANDLE)
    row["compute"].update(fields)
    manager._store(HANDLE, row)


def older(clock, name, seconds):
    """This clock of the PC goes on by so much after the first check of the lease."""
    return SimpleNamespace(
        monotonic=lambda: clock.monotonic() + (seconds if name == "monotonic" else 0),
        time=lambda: clock.time() + (seconds if name == "time" else 0),
    )


@pytest.mark.parametrize(
    ("change", "checks"),
    [
        ("nothing", 1),
        ("a login stored its proof", 1),
        ("a minute by the monotonic clock", 2),
        ("a minute by the wall clock", 2),
        ("the wall clock was set back", 2),
        ("not running", 2),
        ("no record", 2),
        ("another environment", 2),
        ("another generation", 2),
        ("replaced", 2),
        ("restarted", 2),
        ("admitted again", 2),
        ("another boot", 2),
    ],
)
def test_the_first_check_of_the_lease_stands_only_for_the_same_machine(pc, monkeypatch, change, checks):
    seen, verify, real = [], compute_save.verify_repos, compute_save.time
    record = pc.manager.record
    monkeypatch.setattr(compute_save, "check_machine", lambda *args: seen.append(change))

    def meanwhile(*args):
        """Between the two checks."""
        row = record(HANDLE)
        other = {**row, "compute": {**row["compute"]}}
        if "monotonic" in change:
            monkeypatch.setattr(compute_save, "time", older(real, "monotonic", 60))
        elif "wall clock" in change:
            monkeypatch.setattr(compute_save, "time", older(real, "time", -5 if "back" in change else 60))
        elif change == "a login stored its proof":
            change_member(pc.manager, proof={"wall": real.time()})
        elif change == "no record":
            other = None
        elif change == "not running":
            other["state"] = "cleanup_pending"
        elif change == "another environment":
            other["environment_id"] = "other"
        elif change != "nothing":
            other["compute"].update(
                {
                    "another generation": {"generation": "env-" + "9" * 32},
                    "replaced": {"replaced": {"at": 1}},
                    "restarted": {"restart": {"at": 1}},
                    "admitted again": {"admission_revision": 99},
                    "another boot": {"ssh": {"boot_id": "other"}},
                }[change]
            )
        if change != "nothing" and "clock" not in change and "login" not in change:
            answers = [other]  # Only the one question of this rule gets it.
            monkeypatch.setattr(pc.manager, "record", lambda *a, **kw: answers.pop() if answers else record(*a, **kw))
        return verify(*args)

    monkeypatch.setattr(compute_save, "verify_repos", meanwhile)
    report, code = compute_save.save(pc.manager, HANDLE, pc.dest)
    assert code == 0 and len(seen) == checks, report


def test_a_second_check_that_refuses_ends_the_save(pc, monkeypatch):
    from dot_bridge.errors import BridgeError

    monkeypatch.setattr(compute_save, "PROVEN_S", 0)
    answers = [None, BridgeError("Another machine.", code="environment_unverified")]

    def check(*args):
        if answer := answers.pop(0):
            raise answer

    monkeypatch.setattr(compute_save, "check_machine", check)
    report, code = compute_save.save(pc.manager, HANDLE, pc.dest)
    assert code == 1 and "Another machine" in report["detail"] and not (pc.dest / "manifest.json").exists()


def test_a_holder_without_a_note_is_waited_for(pc, monkeypatch):
    """The note is written after the lock is taken and goes before it is given back. In between nobody can tell."""
    from dot_bridge.compute_record import LeaseBusy

    answers = [LeaseBusy("lock"), LeaseBusy("lock")]
    made = compute_save.operation

    def operation(*args, **kwargs):
        lock = made(*args, **kwargs)
        acquire = lock.acquire
        lock.acquire = lambda: _raise(answers.pop()) if answers else acquire()
        return lock

    monkeypatch.setattr(compute_save, "operation", operation)
    report, code = compute_save.save(pc.manager, HANDLE, pc.dest)
    assert code == 0 and not answers, report


def test_a_lock_that_never_says_who_has_it_ends_the_wait(pc, monkeypatch):
    from dot_bridge.compute_record import LeaseBusy

    monkeypatch.setattr(compute_save, "UNKNOWN_S", 0.05)
    monkeypatch.setattr(
        compute_save, "operation", lambda *a, **kw: SimpleNamespace(acquire=lambda: _raise(LeaseBusy("lock")))
    )
    report, code = compute_save.save(pc.manager, HANDLE, pc.dest)
    assert code == 1 and "The lease is busy: another process." in report["detail"]
    assert report["step"] == compute_save.LEASE_LOCK and report["next_argv"][-2:] == [HANDLE, str(pc.dest)]


def _raise(error):
    raise error


@pytest.mark.parametrize("windows", [False, True])
def test_a_long_program_goes_through_the_input(windows):
    """No program is too long for Windows then. Only arguments still count, and they are refused in words."""
    import random
    import zlib

    from dot_bridge.errors import CommandTooLong

    program = "import sys\nprint(sys.argv[1])\n# " + random.Random(1).randbytes(60_000).hex()
    command, data = compute_checkpoint.through_ssh(["python3", "-IB", "-c", program, "a"], windows)
    assert len(subprocess.list2cmdline(command)) < 400 and command[4:] == ["a"]
    done = subprocess.run([sys.executable, *command[1:]], input=data, capture_output=True, check=True)
    assert done.stdout.split() == [b"a"] and zlib.decompress(data).decode() == program
    short = ["python3", "-IB", "-c", "print(1)"]
    assert compute_checkpoint.through_ssh(short, windows) == (short, None)
    large = ["python3", "-IB", "-c", program, "a" * 40_000]
    if windows:
        with pytest.raises(CommandTooLong, match=r"Windows starts at most 32,767\. Nothing was sent\. Run it in WSL"):
            compute_checkpoint.through_ssh(large, windows)
    else:
        assert compute_checkpoint.through_ssh(large, windows)


def test_a_shorter_text_is_the_same_program(pc):
    import ast

    text = 'def f(a):\n    if a:\n        return """x\n    y"""\n    return (1,\n            2)\n'
    assert compute_save.tight(text) == text  # Four spaces inside a string are part of it.
    text = "def f(a):\n    if a:\n        return 1\n    return (1,\n            2)\n"
    short = compute_save.tight(text)
    assert len(short) < len(text) and ast.dump(ast.parse(short)) == ast.dump(ast.parse(text))
    assert compute_save.tight("    not a program (") == "    not a program ("


def test_many_tips_are_checked_with_few_processes(tmp_path, monkeypatch):
    """A command of Windows has room for some hundred names, and each process costs there."""
    import hashlib

    repo, objects = tmp_path / "repo", tmp_path / "save/objects"
    objects.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    parts = [
        b"commit refs/heads/b%d\ncommitter t <t@e.invalid> %d +0000\ndata 1\nx\n" % (n, 1700000000 + n)
        for n in range(1500)
    ]
    subprocess.run(["git", "-C", repo, "fast-import", "--quiet"], input=b"".join(parts), check=True)
    subprocess.run(["git", "-C", repo, "bundle", "create", "-q", str(tmp_path / "all"), "--all"], check=True)
    data = (tmp_path / "all").read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    (objects / digest).write_bytes(data)
    out = subprocess.run(["git", "-C", repo, "for-each-ref", "--format=%(refname) %(objectname)"], capture_output=True)
    refs = dict(line.split(" ") for line in out.stdout.decode().splitlines())
    row = dict(format="sha1", refs=refs, stashes=[], head="", branch="refs/heads/odd,name", shallow=[])
    row["bundles"] = [dict(sha256=digest)]
    calls, run = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *args, **kw: (calls.append(args[0]), run(*args, **kw))[1])
    compute_save.verify_repos({"repositories": [row]}, objects)
    assert len(calls) < 10 and max(len(subprocess.list2cmdline(map(str, argv))) for argv in calls) < 2000
    for bad in (
        {"refs": {**refs, "refs/heads/a.lock": refs["refs/heads/b0"]}},
        {"refs": {"refs/heads/b": "0" * 39 + "1"}},
    ):
        with pytest.raises((subprocess.CalledProcessError, ValueError, Exception)):
            compute_save.verify_repos({"repositories": [{**row, **bad}]}, objects)


@pytest.mark.parametrize(
    ("address", "outside"),
    [
        *((x, True) for x in ("https://example.invalid/a", "git@example.invalid:a", "ssh://git@example.invalid:22/a")),
        *((x, True) for x in ("https://me:p@w@example.invalid/a", "example.invalid:a", "git://[2001:db8::1]/a")),
        *((x, False) for x in ("/srv/a", "../a", "a", "file:///srv/a", "file://example.invalid/a", "ext::sh -c x")),
        *(
            (x, False)
            for x in ("http://localhost:3000/a", "ssh://git@127.0.0.1/a", "me@[::1]:a", "http://a.localhost/x")
        ),
        *((x, False) for x in ("https://me@LOCALHOST/a", "", "./a:b")),
        *((x, False) for x in ("ssh://buildhost/a", "buildhost:a", "http://2130706433/a", "http://0x7f000001/a")),
        *((x, True) for x in ("https://192.0.2.7/a", "me@192.0.2.7:a")),
    ],
)
def test_a_remote_lies_outside_of_the_machine(address, outside):
    from dot_bridge.guest_kit.save_rules import outside_address

    assert outside_address(address) == outside


def test_the_two_texts_make_one_program(pc):
    """The rules stand before what uses them, and neither asks for a file that is not on the machine."""
    import ast

    program = ast.parse(compute_save.collector())
    assert not [node for node in ast.walk(program) if isinstance(node, ast.ImportFrom) and node.level]
    names = [node.name for node in program.body if isinstance(node, (ast.FunctionDef, ast.ClassDef))]
    assert names.index("verdict") < names.index("survey") < names.index("Collection") < names.index("prepare")
    assert len(names) == len(set(names))


def test_the_program_of_the_save_has_room(pc):
    assert "def search_source(" not in compute_save.collector()
    look = compute_save.questions_of_the_look()
    compile(look, "look", "exec")
    assert "os.scandir" not in look and "def check(" in look and "while queue:" in look
    program = compute_save.collector() + repr(look)
    command, data = compute_checkpoint.through_ssh(["python3", "-IB", "-c", program], True)
    assert len(command[3]) < 300 and len(data) < 32 * 1024
    assert len(program.encode()) < 100_000  # The channel of the service takes 131,071 bytes in one argument.


def test_save_missing_alias_lists_available_leases(lease):  # noqa: F811
    report, code = compute_save.save(lease.m, "absent")
    assert code == 1 and report["reason"] == "no_active_record"
    assert "compute list --offline" in report["recovery"]


def test_transfer_timeout_counts_only_reusable_bytes(pc, monkeypatch):
    assert pc.command()[0] == 0
    digest = hashlib.sha256(b"note").hexdigest()
    (pc.dest / "objects" / digest).write_bytes(b"oops")
    read = pc.read

    def timeout(path):
        if path.endswith("/" + digest):
            raise TimeoutError()
        return read(path)

    pc.read = timeout
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *a, **kw: pytest.fail("retired"))
    code, receipt = pc.command("down")
    assert code == 1 and receipt["step"] == compute_save.TRANSFER
    assert receipt["saved"]["of"] - receipt["saved"]["bytes"] == len(b"note")


@pytest.mark.parametrize("when", ["partial", "timeout"])
@pytest.mark.parametrize("action,flag", [("down", "--skip-copy"), ("save", "--include-outputs")])
def test_save_retry_keeps_the_options_of_the_first_call(pc, monkeypatch, when, action, flag):
    def recheck(*args, **kwargs):
        if when == "timeout":
            raise TimeoutError()
        return None, [dict(path="/workspace/file", reason="changed after the look", partial=True)]

    monkeypatch.setattr(compute_save, "recheck", recheck)
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *a, **kw: pytest.fail("retired"))
    code, receipt = pc.command(action, flag, "--include-credentials")
    assert code == (1 if when == "timeout" else 2)
    assert receipt["next_argv"][-3:] == [str(pc.dest), flag, "--include-credentials"]
    code, receipt = pc.command(action, "--include-credentials")
    assert receipt["next_argv"][-2:] == [str(pc.dest), "--include-credentials"]


def test_manifest_sync_timeout_does_not_claim_a_complete_save(pc, monkeypatch):
    sync = compute_save.sync_directory

    def delayed(path):
        if path == pc.dest and (path / "manifest.json").is_file():
            raise TimeoutError()
        sync(path)

    monkeypatch.setattr(compute_save, "sync_directory", delayed)
    monkeypatch.setattr("dot_bridge.compute_lifecycle.down", lambda *args, **kwargs: pytest.fail("retired"))
    code, report = pc.command("down", "--include-credentials")
    assert (pc.dest / "manifest.json").is_file()
    assert code == 1 and "sync" in report["step"].lower()
    assert "manifest" in report["detail"].lower() and "is complete" not in report["detail"]


def test_missing_lease_recovery_lists_the_selected_profile(lease):  # noqa: F811
    from dot_bridge.compute_admission import prefix
    from dot_bridge.owned_compute import _display_command

    report, code = compute_save.save(lease.m, "absent")
    assert code == 1
    expected = [*prefix(lease.m), "list", "--offline"]
    assert report["next_argv"] == expected
    assert _display_command(expected)["action"] in report["recovery"]


def test_down_save_leaves_a_concurrent_incoming_copy_running(pc):
    from test_retirement_writers import child

    with child(pc.manager) as proc:
        try:
            assert proc.stdout.readline().strip() == "writing"
            code, report = pc.command("down", "--yes", "--skip-copy", "--include-credentials")
            assert code == 1 and report["reason"] == "lease_writer_active", report
            words = report["next_argv"]
            retry = cli._build_parser().parse_args(words[words.index("compute") :])
            assert retry.compute_action == "down" and retry.handle == HANDLE
            assert retry.save == str(pc.dest)
            assert retry.yes and retry.skip_copy and retry.include_credentials
            assert pc.manager.record(HANDLE)["state"] == "running"
        finally:
            proc.kill()


def test_job_dispatch_after_save_invalidates_retirement_decision(pc):
    from dot_bridge import compute_lifecycle
    from dot_bridge.errors import BridgeError

    receipt, code = compute_save.save(pc.manager, HANDLE, pc.dest, for_retirement=True)
    assert code == 0
    row = pc.manager.record(HANDLE)
    row["compute"]["job_generation"] = 1
    pc.manager._store(HANDLE, row)
    with pytest.raises(BridgeError, match="job start"):
        compute_lifecycle.request_retirement(pc.manager, HANDLE, False, saved_source=receipt["saved_source"])
    assert pc.manager.record(HANDLE)["state"] == "running"


def test_ssh_retry_after_save_commit_continues_the_existing_save(pc, monkeypatch):
    from dot_bridge import compute_maintenance, compute_writers
    from dot_bridge.errors import BridgeError

    def busy(*args):
        raise BridgeError("SSH is running vim.", code="ssh_command_active")

    monkeypatch.setattr(compute_maintenance, "ensure_for_leases", lambda *a: None)
    monkeypatch.setattr(compute_writers, "check_final_copy", busy)
    code, report = pc.command("down", "--skip-copy", "--include-credentials")
    assert code == 1 and report["reason"] == "ssh_command_active"
    row = pc.manager.record(HANDLE)
    assert row["state"] == "cleanup_pending" and row["compute"]["saved_source"]
    words = report["next_argv"]
    retry = cli._build_parser().parse_args(words[words.index("compute") :])
    assert retry.compute_action == "down" and retry.handle == HANDLE and retry.yes
    assert retry.save is None and not retry.include_credentials


def test_distant_fallback_groups_four_mebibytes(tmp_path):
    from dot_bridge.guest_kit import save_collect

    source = {}
    manifest = {"files": [], "repositories": [], "packed": True, "pack_version": 2}
    for i in range(64):
        data = bytes([i]) * 65536
        digest = hashlib.sha256(data).hexdigest()
        source[digest] = data
        manifest["files"].append(
            dict(path=f"workspace/{i}", mode=0o600, bytes=len(data), sha256=digest, blocks=[digest])
        )
    for i, group in enumerate(save_collect.small_groups(manifest)):
        source[f"pack-{i}"] = b"".join(source[digest] for digest, _, _ in group)
    requests = []

    def read(name, size):
        requests.append(name)
        return source[name]

    compute_save.download(manifest, tmp_path, read, None)
    assert len(requests) == 8  # At two seconds per request, 16 seconds of latency for the payload.
    for item in manifest["files"]:
        assert (tmp_path / item["sha256"]).read_bytes() == source[item["sha256"]]


def test_compressing_a_guest_program_does_not_format_two_debug_trees(monkeypatch):
    import ast

    text = "def read(value):\n    return [item for item in value if item]\n"
    monkeypatch.setattr(ast, "dump", lambda *args, **kwargs: pytest.fail("formatted the entire syntax tree"))
    assert compute_save.tight(text) == "def read(value):\n return [item for item in value if item]"


def test_compaction_compares_trees_without_rendering_them(monkeypatch):
    import ast

    monkeypatch.setattr(ast, "dump", lambda *a, **kw: pytest.fail("rendered a syntax tree"))
    assert compute_save.tight("if True:\n    pass") == "if True:\n pass"


def test_collector_compacts_each_module_in_one_parse(monkeypatch, tmp_path):
    import ast
    from types import SimpleNamespace

    parse = ast.parse
    parses = []

    def counted(*args, **kwargs):
        parses.append(1)
        return parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counted)
    path = tmp_path / "guest.py"
    text = "def held():\n    x = b'''bytes\n    four'''\n    return x\n"
    path.write_text(text, encoding="utf-8")
    short = compute_save.program_of(SimpleNamespace(__file__=path))
    assert ast.dump(parse(short)) == ast.dump(parse(text))
    assert len(short) < len(text)
    parses.clear()
    program = compute_save.collector()
    assert len(parses) == 2
    parse(program)


def test_collector_goes_through_the_program_without_its_bare_names(monkeypatch):
    import ast

    walk, slow, fast = ast.walk, [], []
    nodes_of = compute_save.nodes_of
    monkeypatch.setattr(ast, "walk", lambda tree: pytest.fail("the slow walk"))
    monkeypatch.setattr(compute_save, "nodes_of", lambda tree: (fast.append(1) or node for node in nodes_of(tree)))
    found = compute_save.collector()
    monkeypatch.setattr(compute_save, "nodes_of", lambda tree: (slow.append(1) or node for node in walk(tree)))
    assert compute_save.collector() == found
    assert len(fast) < len(slow) / 2


def test_collector_compacts_indentation_without_serializing_syntax_trees(monkeypatch):
    import ast

    dump = ast.dump
    calls = []

    def record(tree):
        calls.append(type(tree).__name__)
        return dump(tree)

    monkeypatch.setattr(ast, "dump", record)
    compact = compute_save.collector(), compute_save.questions_of_the_look()
    assert calls == []
    monkeypatch.setattr(compute_save, "tight", lambda text: text)
    original = compute_save.collector(), compute_save.questions_of_the_look()
    for before, after in zip(original, compact, strict=True):
        assert dump(ast.parse(after)) == dump(ast.parse(before))


def test_compact_program_preserves_multiline_literals_and_continuations():
    import ast

    text = '''def message(name):
    value = f"""first
        {name}
    last"""
    return value, b"""one
    two""", (
        "three"
        "four"
    )
'''
    compact = compute_save.tight(text)
    assert compact == text
    assert ast.dump(ast.parse(compact)) == ast.dump(ast.parse(text))


def test_new_save_folder_protection_explains_repair(pc, monkeypatch):
    monkeypatch.setattr(compute_save, "restrict_to_owner", lambda path: False)
    code, report = pc.command()
    assert code == 1 and str(pc.dest) in report["detail"]
    assert "empty folder" in report["detail"] and not pc.reads
