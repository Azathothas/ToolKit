"""One limit for the uploads of all programs of the user on this PC, and a broken upload that goes on."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from dot_bridge import upload_slots
from dot_bridge.cloud_env import EnvService
from dot_bridge.errors import AsbRpcError, CloudEnvOfflineError

SRC = str(Path(upload_slots.__file__).parents[1])


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_slots, "folder", lambda: tmp_path / "uploads")
    monkeypatch.setattr(upload_slots, "PAUSES", (0, 0, 0, 0))
    monkeypatch.delenv(upload_slots.SETTING, raising=False)
    return tmp_path


class Line:
    """The service, which counts how many files are on their way at once. With `full` it holds the first ones until so
    many are there together, so a slow machine changes nothing."""

    def __init__(self, takes=0.05, faults=(), full=0):
        self.now = self.most = self.sent = 0
        self.full, self.together = full, threading.Event()
        self.takes, self.faults, self.lock = takes, list(faults), threading.Lock()

    def unary(self, method, request, *, timeout):
        with self.lock:
            self.now, self.sent = self.now + 1, self.sent + 1
            self.most = max(self.most, self.now)
            if self.now >= self.full:
                self.together.set()
        self.together.wait(60)
        with self.lock:
            fault = self.faults.pop(0) if self.faults else None
        time.sleep(self.takes)
        with self.lock:
            self.now -= 1
        if fault:
            raise fault
        return {}


def test_twenty_eight_starts_upload_eight_at_a_time():
    line = Line(full=upload_slots.AT_ONCE)
    service = EnvService(line)
    threads = [threading.Thread(target=service.write_file, args=("env", f"/f{n}", b"x")) for n in range(28)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert line.sent == 28 and line.most == upload_slots.AT_ONCE == 8


HOLD = """
import sys, time
from pathlib import Path
from dot_bridge import upload_slots
upload_slots.folder = lambda: Path(sys.argv[1])
with upload_slots.upload_slot() as got:
    print("holds" if got else "free", flush=True)
    time.sleep(600)
"""


def test_the_limit_holds_over_processes_and_a_killed_one_frees_its_place(home, monkeypatch):
    monkeypatch.setenv(upload_slots.SETTING, "2")
    env = {**os.environ, "PYTHONPATH": SRC}
    argv = [sys.executable, "-c", HOLD, str(home / "uploads")]
    held = [subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    try:
        assert [one.stdout.readline().strip() for one in held] == ["holds", "holds"]
        with upload_slots.upload_slot(0.3) as got:
            assert got is False  # It waited, and then it goes on without a place: a limit never loses an upload.
        held[0].kill()
        held[0].wait(20)
        with upload_slots.upload_slot(20) as got:
            assert got is True
            with upload_slots.upload_slot(0) as inner:
                assert inner is True  # The same place, so nobody waits for himself.
    finally:
        for one in held:
            one.kill()
            one.wait(20)
            one.stdout.close()


@pytest.mark.parametrize("text, wanted", [("3", 3), ("0", 8), ("65", 8), ("many", 8), ("", 8)])
def test_only_a_sensible_number_changes_the_limit(monkeypatch, text, wanted):
    monkeypatch.setenv(upload_slots.SETTING, text)
    assert upload_slots.at_once() == wanted


def cut(number):
    fault = AsbRpcError(f"ASB WriteFile transport error: [WinError {number}]", method="WriteFile")
    fault.__cause__ = httpx.WriteError(f"[WinError {number}]")
    return fault


def test_a_broken_upload_repeats_its_step_and_frees_its_place_meanwhile(home):
    from dot_bridge.compute_guest import packed_kit
    from dot_bridge.compute_session import write_guest

    line = Line(0, [cut(10035), cut(10053), cut(10054)])
    manager = SimpleNamespace(service=EnvService(line))
    write_guest(manager, {"environment_id": "env"}, "/workspace/file", b"x")
    assert line.sent == 4
    line = Line(0, [cut(10054)])
    kit = {"a": os.urandom(200_000)}
    assert packed_kit(SimpleNamespace(service=EnvService(line)), {"environment_id": "env"}, kit).startswith("file:")
    assert line.sent == 2


@pytest.mark.parametrize(
    "fault",
    [
        AsbRpcError("denied", rpc_code="PERMISSION_DENIED", status_code=403),
        CloudEnvOfflineError("environment_offline", status_code=409),
        ValueError("a bug"),
    ],
)
def test_a_refusal_and_a_machine_that_is_away_are_not_sent_again(fault):
    line = Line(0, [fault, fault])
    with pytest.raises(type(fault)):
        upload_slots.upload(lambda: EnvService(line).write_file("env", "/f", b"x"))
    assert line.sent == 1


def test_an_upload_without_a_place_waits_once(home, monkeypatch):
    """The step that repeats a write and the write itself both ask for a place."""
    monkeypatch.setattr(upload_slots, "_take", lambda places: None)
    asked = []
    monkeypatch.setattr(upload_slots, "WAIT_S", 0.3)
    monkeypatch.setattr(upload_slots.time, "sleep", lambda seconds: asked.append(seconds) or time.monotonic())
    real, line = upload_slots.upload_slot, Line(0)
    waits = []

    def counted(wait_s=upload_slots.WAIT_S):
        waits.append(upload_slots._held.get())
        return real(wait_s)

    monkeypatch.setattr(upload_slots, "upload_slot", counted)
    upload_slots.upload(lambda: EnvService(line).write_file("env", "/f", b"x"))
    assert line.sent == 1 and waits == [None, False]  # The second one knows that the first has waited.
    with real(0) as outer, real(60) as inner:
        assert (outer, inner) == (False, False)


def test_a_folder_that_cannot_be_made_does_not_stop_an_upload(home):
    (home / "uploads").write_text("a file")
    with upload_slots.upload_slot(5) as got:
        assert got is False


def test_long_slot_settings_use_the_numeric_range(monkeypatch):
    for text, expected in (("9" * 5000, upload_slots.AT_ONCE), ("0" * 5000 + "3", 3)):
        monkeypatch.setenv(upload_slots.SETTING, text)
        assert upload_slots.at_once() == expected
