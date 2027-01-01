# SPDX-License-Identifier: 0BSD
"""The look for the foreground gateway: every connection of a machine worker asks, and the process table is large."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import psutil
import pytest

from dot_bridge import machine_link, runtime_env
from dot_bridge.machine_supervisor import Gateway

SUPERVISOR, LAUNCHER, SERVER, OPENER, PORT = 10, 11, 12, 9, 18444


class Computer:
    """Windows with one gateway that was handed over: its socket still carries the number of the opener."""

    def __init__(self, monkeypatch, root):
        self.root, self.reads, self.looks = root, 0, 0
        self.listening = True
        # Process ID: (start, parent). The opener has ended.
        self.processes = {1: (1.0, 0), SUPERVISOR: (5.0, 1), LAUNCHER: (20.0, SUPERVISOR), SERVER: (21.0, LAUNCHER)}
        computer = self

        class Process:
            def __init__(self, pid):
                if pid not in computer.processes:
                    raise psutil.NoSuchProcess(pid)
                self.pid = pid

            def create_time(self):
                if self.pid not in computer.processes:
                    raise psutil.NoSuchProcess(self.pid)
                return computer.processes[self.pid][0]

            def net_connections(self, kind):
                computer.looks += 1
                return []

            def parents(self):
                found, pid = [], self.pid
                while pid := computer.processes[pid][1]:
                    computer.reads += 1  # psutil reads the whole table for each parent.
                    if pid not in computer.processes:
                        break
                    found.append(Process(pid))
                return found

        def connections(kind):
            computer.reads += 1
            here = SimpleNamespace(ip="127.0.0.1", port=PORT)
            return [SimpleNamespace(pid=OPENER, status=psutil.CONN_LISTEN, laddr=here)] if computer.listening else []

        def children():
            computer.reads += 1
            found = {}
            for pid, (_, parent) in computer.processes.items():
                found.setdefault(parent, []).append(pid)
            return found

        monkeypatch.setattr(psutil, "Process", Process)
        monkeypatch.setattr(psutil, "net_connections", connections)
        monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid in computer.processes)
        monkeypatch.setattr(runtime_env, "_windows_children", children)
        # Only this module sees Windows. The paths of the test stay those of the system.
        monkeypatch.setattr(machine_link, "os", SimpleNamespace(name="nt", stat=os.stat))
        self.token = root / "bearer"
        self.token.write_text("synthetic-bearer")
        self.record(SERVER)

    def record(self, pid, **fields):
        proof = hashlib.sha256(self.token.read_bytes()).hexdigest()
        row = dict(
            pid=pid,
            port=PORT,
            token_file=str(self.token),
            token_sha256=proof,
            settings={},
            instance=None,
            mode="worker",
            **fields,
        )
        (self.root / f"serve-{PORT}.json").write_text(json.dumps(row))

    def find(self):
        return machine_link.foreground_gateway(self.root)


@pytest.fixture
def computer(monkeypatch, tmp_path):
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    return Computer(monkeypatch, root)


def test_many_connections_prove_a_gateway_once(computer):
    """Each of them read the tables of the whole PC several times. That took a whole processor core."""
    assert all(computer.find()["pid"] == SERVER for _ in range(200))
    assert (computer.looks, computer.reads) == (1, 1)


def test_connections_at_the_same_time_share_one_proof(computer):
    gateway = Gateway(computer.root.parent)

    async def ask():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(16))
        return await asyncio.gather(*(asyncio.to_thread(gateway.record) for _ in range(200)))

    assert {row["pid"] for row in asyncio.run(ask())} == {SERVER}
    assert (computer.looks, computer.reads) == (1, 1)


def test_an_opener_that_still_works_costs_one_reading_of_the_process_table(computer):
    computer.processes[OPENER] = 7.0, 8
    computer.processes[8] = 6.0, SUPERVISOR
    assert computer.find()
    assert computer.reads == 2  # The connections and the processes.


@pytest.mark.parametrize("reused", ("opener", "server"))
def test_a_reused_number_is_no_parent(computer, reused):
    """The supervisor has ended, and a younger program has its number. The openers must not meet in it."""
    computer.processes[OPENER] = (7.0, SUPERVISOR) if reused == "opener" else (40.0, SUPERVISOR)
    computer.processes[SUPERVISOR] = (30.0, 1) if reused == "server" else (8.0, 1)
    assert computer.find() is None


def test_a_stranger_on_the_port_is_no_gateway(computer):
    computer.processes[OPENER] = 7.0, 50
    computer.processes[50] = 6.0, 51
    computer.processes[51] = 5.0, 1
    assert computer.find() is None


def new_process(computer):
    computer.processes[13] = 30.0, LAUNCHER
    computer.record(13)


def reused_number(computer):
    computer.processes[SERVER] = 30.0, LAUNCHER


def new_record(computer):
    computer.record(SERVER, version="next")


def touched_record(computer):
    path = computer.root / f"serve-{PORT}.json"
    os.utime(path, ns=(1, 1))


def new_token(computer):
    computer.token.write_text("another-synthetic-bearer")
    computer.record(SERVER)


def touched_token(computer):
    os.utime(computer.token, ns=(1, 1))


@pytest.mark.parametrize(
    "change",
    (new_process, reused_number, new_record, touched_record, new_token, touched_token),
    ids=lambda f: f.__name__,
)
def test_every_change_asks_again(computer, change):
    assert computer.find() and computer.find()
    assert computer.looks == 1
    change(computer)
    assert computer.find() and computer.find()
    assert computer.looks == 2


def test_another_port_asks_again(computer):
    assert computer.find()
    row = json.loads((computer.root / f"serve-{PORT}.json").read_text())
    (computer.root / f"serve-{PORT}.json").write_text(json.dumps(row | {"port": PORT + 1}))
    assert computer.find() is None


def test_an_ended_process_is_no_gateway(computer):
    assert computer.find()
    del computer.processes[SERVER]
    assert computer.find() is None


def test_a_token_that_does_not_fit_the_record_is_refused_at_once(computer):
    assert computer.find()
    computer.token.write_text("another-synthetic-bearer")
    assert computer.find() is None


def test_a_starting_gateway_is_found_fast(computer, monkeypatch):
    now = 100.0
    monkeypatch.setattr(machine_link, "time", SimpleNamespace(monotonic=lambda: now))
    computer.listening = False
    assert not any(computer.find() for _ in range(50))
    assert computer.looks == 1
    computer.listening = True
    now += 1  # The supervisor asks again after a second.
    assert computer.find()


def test_a_refused_connection_ends_an_old_proof(computer, monkeypatch):
    now = 100.0
    monkeypatch.setattr(machine_link, "time", SimpleNamespace(monotonic=lambda: now))
    assert computer.find()
    now += 1
    computer.listening = False
    assert computer.find()
    machine_link.forget_gateway(computer.root)
    assert computer.find() is None


def test_an_ended_process_with_an_open_handle_has_no_start():
    """Its data stays readable while its parent holds it, on Windows by a handle and elsewhere by a missing wait."""
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        assert machine_link._born(child.pid) == psutil.Process(child.pid).create_time()
    finally:
        child.stdin.close()
        if os.name == "nt":
            child.wait()
        else:
            os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    assert machine_link._born(child.pid) is None
    child.wait()
    assert machine_link._born(None) is None


@pytest.mark.parametrize("code", ["validation_error", "gateway_busy"])
def test_supervisor_rechecks_socket_ownership_after_a_refusal(computer, monkeypatch, code):
    from dot_bridge import gateway_client, machine_supervisor
    from dot_bridge.errors import ValidationError

    now = 100.0
    monkeypatch.setattr(machine_link, "time", SimpleNamespace(monotonic=lambda: now))
    assert computer.find()
    now += 1
    computer.listening = False
    gateway = Gateway(computer.root.parent)
    monkeypatch.setattr(machine_supervisor, "GATEWAY_WAIT_S", -1)

    def refuse(*args):
        raise ValidationError("refused", code=code)

    monkeypatch.setattr(gateway_client, "verified_connection", refuse)
    with pytest.raises(machine_supervisor.HttpError):
        asyncio.run(gateway.connect())
    assert computer.find() is None


def test_a_reused_parent_number_cannot_be_its_own_ancestor(computer, monkeypatch):
    inspected = []
    process = psutil.Process

    def inspect(pid):
        inspected.append(pid)
        assert len(inspected) <= 3, "walked beyond two parents"
        return process(pid)

    monkeypatch.setattr(psutil, "Process", inspect)
    assert machine_link._above(SERVER, {SERVER: SERVER}) == set()


@pytest.mark.parametrize("record", [True, False], ids=["record", "token"])
def test_replacing_a_file_with_preserved_timestamps_drops_the_proof(computer, record):
    assert computer.find()
    path = computer.root / f"serve-{PORT}.json" if record else computer.token
    info = path.stat()
    replacement = path.with_suffix(".new")
    replacement.write_bytes(path.read_bytes())
    os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
    os.replace(replacement, path)
    computer.listening = False
    assert computer.find() is None


def test_a_refusal_during_the_first_half_second_expires_without_another_failure(computer, monkeypatch):
    now = 50.0
    monkeypatch.setattr(machine_link, "time", SimpleNamespace(monotonic=lambda: now))
    assert computer.find()
    computer.listening = False
    machine_link.forget_gateway(computer.root)
    assert computer.find() and computer.looks == 1  # Simultaneous failures still share a lookup.
    now += machine_link.RECHECK_S
    assert computer.find() is None


@pytest.mark.parametrize(
    "field,value", [("token_file", 1), ("settings", None), ("instance", "missing"), ("mode", "other")]
)
def test_incomplete_foreground_record_is_skipped(computer, field, value):
    path = computer.root / f"serve-{PORT}.json"
    row = json.loads(path.read_text()) | {"instance": None, "settings": {}}
    if value == "missing":
        del row[field]
    else:
        row[field] = value
    path.write_text(json.dumps(row))
    assert computer.find() is None
