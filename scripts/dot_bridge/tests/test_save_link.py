"""The actual collector and downloader behind a metered local SSH subprocess."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import random
import shlex
import sys
import time
from types import SimpleNamespace

import pytest
from filelock import FileLock
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401
from test_safe_stop import git, repository
from save_link import RATE, LOGIN, RTT
from dot_bridge import compute_checkpoint, compute_fleet_end, compute_guest, compute_save, compute_session
from dot_bridge.compute_session import ssh

pytestmark = pytest.mark.skipif(os.name == "nt", reason="The local peer executes the Linux collector")


@pytest.mark.parametrize("interrupt", [None, "stall", "corrupt"])
def test_save_over_portal(tmp_path, live, monkeypatch, interrupt):  # noqa: F811
    if interrupt:
        monkeypatch.delenv("SAVE_LINK_REAL", raising=False)
    work, home, shm, dest, ledger = (tmp_path / n for n in ("work", "home", "shm", "save", "link"))
    for p in (work, home, shm, ledger):
        p.mkdir()
    manager = live.m
    row = manager.record(HANDLE)
    row["compute"]["guest_options"] = {}
    manager._store(HANDLE, row)
    repo = repository(work / "repo")
    (repo / "a").write_text("stash")
    git(repo, "stash", "push", "-qm", "stash")
    (repo / "a").write_text("work")
    (repo / ".env").write_text("private")
    (repo / "note").write_text("new")
    expected = {}
    size = 2_000_000 if interrupt else 100_000_000
    for i in range(2):
        value = random.Random(i).randbytes(size)
        (work / str(i)).write_bytes(value)
        expected[str(i)] = hashlib.sha256(value).hexdigest()
        del value
    key = home / ".local/state/dot-bridge-cloud-worker/leases" / HANDLE / "host"
    key.parent.mkdir(parents=True)
    key.touch()

    def unavailable(*a, **kw):
        raise ConnectionError("connection reset")

    monkeypatch.setattr(compute_guest, "direct", unavailable)
    held = dict(jobs=[], containers=[], volumes=[], files=[], missed=[])
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *a: (held, None))
    monkeypatch.setattr(compute_checkpoint, "machine_proof", lambda *a: None)
    monkeypatch.setattr(compute_save, "check_machine", lambda *a: None)
    monkeypatch.setattr(compute_session, "ssh", ssh)
    fault = interrupt

    def command(manager, worker, row, route, argv, **kw):
        if fault:
            from dot_bridge.save_stream import SEND

        if fault and len(argv) > 3 and argv[3] == SEND:
            inject = (
                "sys.stdout.buffer.flush(); import select; poll = select.poll(); "
                "poll.register(sys.stdout, 0); poll.poll(30000); sys.exit(0)"
                if fault == "stall"
                else "data=bytes(len(data))"
            )
            source = SEND.replace("for name,size in requests:", "big=0\nfor name,size in requests:").replace(
                "        sys.stdout.buffer.write(data)",
                "        big += size == 524288\n        if big == 2: "
                + inject
                + "\n        sys.stdout.buffer.write(data)",
            )
            argv = [*argv[:3], source, *argv[4:]]
        program = argv[3] if len(argv) > 3 else ""
        assert len(shlex.join(argv)) < 8000
        if program == compute_checkpoint.LONG_PROGRAM:  # The collector is the only one that long.
            argv = [*argv, str(work), str(shm)]
        return [sys.executable, str(Path(__file__).with_name("save_link.py")), str(ledger), shlex.join(argv)], dict(
            os.environ, HOME=str(home)
        )

    monkeypatch.setattr(compute_session, "ssh_invocation", command)

    def count(name="calls"):
        p = ledger / name
        return len(p.read_bytes().splitlines()) if p.exists() else 0

    def elapsed():
        p = ledger / "wire"
        with FileLock(str(ledger / "bandwidth.lock")).acquire(poll_interval=0.001):
            wire_time = float(p.read_text()) if p.exists() else 0
        return count() * LOGIN + count("trips") * RTT + wire_time

    if os.getenv("SAVE_LINK_REAL") != "1":
        # Charge a 12-second link budget against each ordinary save deadline. The collector subprocess
        # still gets its normal wall-clock timeout while it hashes and stages the test files.
        scale = compute_save.SECONDS / 12 if not interrupt and not os.getenv("SAVE_LINK_BASELINE_LIMIT") else 1
        clock = SimpleNamespace(monotonic=lambda: start + elapsed() * scale, time=time.time)
        monkeypatch.setattr(compute_save, "time", clock)
        monkeypatch.setattr(compute_checkpoint, "time", clock)

        def metered_ssh(*args, timeout, **kwargs):
            # The phase budget and the simulated peer must use the same clock.
            before = elapsed()
            result = ssh(*args, **kwargs)
            assert elapsed() - before <= timeout, "portal command exceeded its simulated deadline"
            return result

        monkeypatch.setattr(compute_session, "ssh", metered_ssh)
    if os.getenv("SAVE_LINK_BASELINE_LIMIT"):
        monkeypatch.setattr(compute_save.save_collect, "FILE_LIMIT", 128 * 1024**2)
    syncs = []
    fsync = os.fsync

    def sync(fd):
        syncs.append(os.fstat(fd).st_size)
        fsync(fd)

    monkeypatch.setattr(os, "fsync", sync)
    start = time.monotonic()
    if os.getenv("SAVE_LINK_REAL") == "1" and not interrupt and not os.getenv("SAVE_LINK_BASELINE_LIMIT"):
        monkeypatch.setattr(compute_save, "SECONDS", 12)  # Each phase fits, the whole transfer does not.
    if fault:
        from dot_bridge import compute_copy, save_stream

        with monkeypatch.context() as timer:
            if fault == "stall":
                # The peer withholds its second full block. Advance the watchdog clock
                # when the downloader asks for it, after it has verified the first.
                now = 0
                reader = save_stream.reader

                @contextmanager
                def stalled_reader(*args):
                    with reader(*args) as read:
                        full_blocks = 0

                        def read_block(size):
                            nonlocal full_blocks, now
                            if size == 524288:
                                full_blocks += 1
                                if full_blocks == 2:
                                    now = 1
                            return read(size)

                        yield read_block

                timer.setattr(save_stream, "reader", stalled_reader)
                timer.setattr(compute_copy, "time", SimpleNamespace(monotonic=lambda: now))
                timer.setattr(compute_copy, "IDLE_TIMEOUT", 0.05)
            failure, code = compute_save.save(manager, HANDLE, dest)
        assert code == 1 and not (dest / "manifest.json").exists(), failure
        assert ("stopped making progress" if fault == "stall" else "changed save payload") in failure["detail"]
        first = next((dest / "objects").glob("*"))
        assert first.is_file()
        kept = {p.name for p in (dest / "objects").iterdir() if p.stat().st_size == 524288}
        assert kept
        fault = None
    initial_calls, initial_trips, initial_time = count(), count("trips"), elapsed()
    report, code = compute_save.save(manager, HANDLE, dest)
    duration = time.monotonic() - start if os.getenv("SAVE_LINK_REAL") == "1" else elapsed()
    print(
        dict(
            seconds=round(duration, 2),
            connections=count(),
            round_trips=count("trips"),
            wire_bytes=round((elapsed() - (count() * LOGIN + count("trips") * RTT)) * RATE)
            if os.getenv("SAVE_LINK_REAL") != "1"
            else None,
            fsyncs=len(syncs),
            block_syncs=syncs.count(512 * 1024),
            state=report.get("state"),
            detail=report.get("detail"),
            omissions=report.get("omissions"),
        )
    )
    assert code in (0, 2), report
    for name, digest in expected.items():
        with (dest / "objects" / digest).open("rb") as f:
            assert hashlib.file_digest(f, "sha256").hexdigest() == digest, name
    manifest = json.loads((dest / "manifest.json").read_bytes())
    (project,) = manifest["repositories"]
    assert project["head"] and project["stashes"] and project["unstaged"]
    assert any(f["path"].endswith("/repo/note") for f in manifest["files"])
    assert report["omissions"]["credential"] and "one-file size limit" not in report["omissions"]
    assert count() - initial_calls <= 4 and count("trips") - initial_trips <= 4
    if interrupt and os.getenv("SAVE_LINK_REAL") != "1":
        wire = (
            (elapsed() - initial_time) - (count() - initial_calls) * LOGIN - (count("trips") - initial_trips) * RTT
        ) * RATE
        assert wire < 2 * size - 400_000
