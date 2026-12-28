# SPDX-License-Identifier: 0BSD
"""A scanner or reader that holds a state file for a moment must not fail the write (WinError 5 and 32)."""

import json
import os
import threading
import time

import pytest

from dot_bridge import (
    agents,
    cloud_worker_env,
    documentation,
    fileio,
    fleet,
    remote_mcp,
    upgrade_install,
    user_scheduler,
)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")


class Held:
    """Keep the file open without delete sharing, as open() does, for a part of a second."""

    def __init__(self, path):
        self.stream = path.open("rb")
        self.thread = threading.Thread(target=self.release)

    def release(self):
        time.sleep(0.4)
        self.stream.close()

    def __enter__(self):
        self.thread.start()

    def __exit__(self, *_):
        self.thread.join()


def test_cloud_worker_selection(tmp_path):
    path = cloud_worker_env.write_selection(tmp_path, "first")
    with Held(path):
        cloud_worker_env.write_selection(tmp_path, "second")
    assert "second" in path.read_text()


def test_managed_document(tmp_path):
    documentation.refresh(tmp_path)
    path = tmp_path / "skills/dot-bridge/SKILL.md"
    current = path.read_bytes()
    path.write_text("local edits")
    with Held(path):
        documentation.refresh(tmp_path, force=True)
    assert path.read_bytes() == current


def test_scheduler_receipt(tmp_path):
    path = tmp_path / "receipt.json"
    path.write_text("old")
    with Held(path):
        user_scheduler.atomic(path, b"new")
    assert path.read_bytes() == b"new"


def test_fleet_report(tmp_path):
    report, pending = tmp_path / "report.md", tmp_path / "pending"
    report.write_text("old")
    pending.write_text("answer")
    with Held(report):
        assert fleet._publish({"pending_report": str(pending), "report": str(report), "exit_code": 0}) == "completed"
    assert report.read_text() == "answer"


def test_installer_pointer(tmp_path):
    path = tmp_path / ".dot-bridge-active"
    path.write_text("old")
    with Held(path):
        upgrade_install.atomic_text(path, "new")
    assert path.read_text() == "new"


@pytest.fixture
def held(monkeypatch):
    """Refuse every rename for the given number of simulated seconds."""
    waited, limit = [], []
    replace = os.replace

    def busy(source, target):
        if sum(waited) < limit[0]:
            raise PermissionError(13, "held", str(source), 32)
        replace(source, target)

    def hold(seconds):
        limit.append(seconds)
        monkeypatch.setattr(fileio.time, "sleep", waited.append)
        monkeypatch.setattr(fileio.os, "replace", busy)
        return waited

    return hold


def test_remote_token_can_be_scanned_longer_than_three_seconds(tmp_path, held):
    held(5)
    assert remote_mcp._prepare(tmp_path / "bridge/remote.token")
    assert len((tmp_path / "bridge/remote.token").read_text()) == 64


def test_a_build_outlives_a_program_that_holds_its_journal_for_ten_seconds(tmp_path, held):
    """A start that had waited minutes for its image ended because of one small file."""
    pending = cloud_worker_env._snapshot_pending(tmp_path)
    waited = held(10)
    cloud_worker_env._bind_pending(pending, cloud_worker_env.build_spec(), None)
    assert json.loads(pending.read_text(encoding="utf-8"))["fingerprint"]
    assert 10 <= sum(waited) < 60


def test_held_worker_file_frees_the_shared_lock_before_other_sessions_give_up(tmp_path, held):
    team = agents.AgentTeam(tmp_path, lambda: None, result_root=tmp_path)
    try:
        waited = held(3600)
        with pytest.raises(PermissionError), team.lock:
            fileio.atomic_write_text(team._path("job"), "{}")
        assert 0 < sum(waited) < team.lock.timeout - 1
    finally:
        team.close()


def test_a_reader_never_keeps_the_writer_out(tmp_path):
    """Programs that read one list again and again left its writer no gap, and it gave up after three seconds."""
    path = tmp_path / "names.conf"
    path.write_text("old")
    with open(fileio.open_shared(path), encoding="utf-8") as stream:
        began = time.monotonic()
        fileio.atomic_write_text(path, "new")
        assert time.monotonic() - began < 1
        assert stream.read() == "old"  # It still has the whole file that it opened.
    assert fileio.read_shared(path) == "new"
    with pytest.raises(FileNotFoundError):
        fileio.read_shared(tmp_path / "none")


def test_reading_the_journal_of_a_build_never_keeps_its_owner_out(tmp_path):
    """`configuration create` removes the journal while `compute list` or the lease timer reads it."""
    path = cloud_worker_env._snapshot_pending(tmp_path)
    path.parent.mkdir()
    path.write_bytes(b" " * 150_000_000 + b"{}")  # Its size only makes the read last.
    found = []
    reader = threading.Thread(target=lambda: found.append(cloud_worker_env._pending_record(path)))
    reader.start()
    time.sleep(0.03)
    try:
        assert not found
        path.unlink()  # At once, without a second try.
    finally:
        reader.join()
    assert found == [{}] and not path.exists()


def test_a_journal_that_comes_and_goes_is_read_without_an_error(tmp_path):
    path = cloud_worker_env._snapshot_pending(tmp_path)
    path.parent.mkdir()
    stop, errors, reads = threading.Event(), [], []

    def look():
        while not stop.is_set():
            try:
                reads.append(cloud_worker_env._pending_record(path))
            except Exception as exc:
                errors.append(repr(exc))

    readers = [threading.Thread(target=look) for _ in range(3)]
    for thread in readers:
        thread.start()
    try:
        for _ in range(200):
            fileio.retry_sharing_violation(path.touch)
            fileio.retry_sharing_violation(path.unlink)
    finally:
        stop.set()
        for thread in readers:
            thread.join()
    assert not errors, errors[:3]
    assert len(reads) > 20 and not any(reads)


def test_a_scanner_that_holds_the_journal_does_not_end_a_build(tmp_path):
    path = cloud_worker_env._snapshot_pending(tmp_path)
    path.parent.mkdir()
    path.write_text("{}")
    with Held(path):
        cloud_worker_env.remove_pending(path)
    assert not path.exists()
    cloud_worker_env.remove_pending(path)  # Another command was faster.
