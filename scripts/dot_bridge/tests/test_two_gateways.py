# SPDX-License-Identifier: 0BSD
"""Two real gateway processes on one home: during a graceful restart, after a kill, and after a crash at each step."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import psutil
import pytest
from conftest import write_auth_json
from ports import free_port
from provider_harness import TOKEN
from shared_service import STEPS, host
from test_limit_wait import until
from test_pool_recovery import Client, same_window

from dot_bridge import dot_limits
from dot_bridge.gateway_restart import request_restart
from dot_bridge.gateway_share import CODEX, Shares
from dot_bridge.http_server import DEFAULT_SOCKET_TIMEOUT

DEADLINE = 4  # seconds that an open tool call may wait for its result


class Gateways:
    """`dot_bridge serve` on one home and port, started as an operator starts it."""

    def __init__(
        self,
        root,
        monkeypatch,
        wait="1",
        deadline=DEADLINE,
        codex=False,
        separate_clients=False,
        managed=False,
        pooled=True,
        idle_yields=True,
    ):
        self.root, self.home, self.port = root, root / "home", free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.managed, self.pooled = managed, pooled
        if managed:
            (root / "managed").touch()
            monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
        self.remote, port = host(managed)
        self.service, self.shares = self.remote.service, Shares(self.home)
        (self.home / ".dot_bridge").mkdir(parents=True)
        if not pooled:
            write_auth_json(self.home, account_id="fixture", user_id="fixture")
        for name in ("a", "b"):
            write_auth_json(root / name, account_id="acct-" + name, user_id="user-" + name)
        tokens = [TOKEN, "synthetic-other-client"] if separate_clients else [TOKEN]
        principals = [f"tok:{hashlib.sha256(token.encode()).hexdigest()[:12]}:default" for token in tokens]
        self.credentials = ["--token", TOKEN]
        if separate_clients:
            self.credentials = []
            for name, token in zip(("first", "other"), tokens, strict=True):
                path = root / f"{name}.token"
                path.write_text(token)
                self.credentials.extend(["--token-file", str(path)])
        pool = dict(id="fixture", members=["a", "b"], principals=principals, share_history=True, probe=False)
        (self.home / ".dot_bridge/dot-pools.json").write_text(json.dumps([pool]))
        profiles = root / "profiles.json"
        profiles.write_text(json.dumps({"profiles": {n: {"codexHomeDir": str(root / n)} for n in ("a", "b")}}))
        start = root / "start"
        start.mkdir()
        (start / "sitecustomize.py").write_text(
            "import sys, db_offline_guard\n"
            "from pathlib import Path\n"
            "db_offline_guard.install()\n"
            "if any('gateway_restart import _worker' in word for word in sys.orig_argv):\n"
            f"    sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
            "    import shared_service\n"
            f"    shared_service.install(Path({str(root)!r}), {port})\n"
        )
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(start), os.environ["PYTHONPATH"]]))
        monkeypatch.setenv("CG_PROFILES_CONFIG", str(profiles))
        monkeypatch.setenv("TWO_GATEWAYS_WAIT", wait)
        # Without it a place counts as at work for its whole time. For tests about who waits.
        monkeypatch.setenv("TWO_GATEWAYS_IDLE_YIELDS", str(int(idle_yields)))
        monkeypatch.setenv("TWO_GATEWAYS_DEADLINE", str(deadline))
        self.proc, self.codex = None, codex
        self.start()

    def start(self):
        marker = self.home / f".dot_bridge/restart-{self.port}.json"
        marker.unlink(missing_ok=True)
        words = f"serve --port {self.port} --pool-slots 20 --worker-max 24"
        if self.pooled:
            words += " --dot-pool fixture"
        words += " --worker-environment managed --limit-wait 0" if self.managed else " --limit-wait 600"
        if self.codex:
            words += " --allow-codex-credits --codex-model gpt-6.3-astra"
        command = [
            sys.executable,
            "-m",
            "dot_bridge",
            "--codex-home",
            str(self.home),
            *words.split(),
            *self.credentials,
        ]
        with open(self.root / "gateway.log", "ab") as log:
            self.proc = subprocess.Popen(command, stdout=log, stderr=log)
        end = time.monotonic() + 60
        while not marker.exists():
            assert time.monotonic() < end and self.proc.poll() is None, self.log()
            time.sleep(0.05)

    def log(self):
        return (self.root / "gateway.log").read_text(errors="replace")[-3000:]

    def workers(self):
        """The processes that serve, the oldest first."""
        found = {}
        for child in psutil.Process(self.proc.pid).children(recursive=True):
            try:
                if any("gateway_restart import _worker" in word for word in child.cmdline()):
                    found[child.pid] = child, child.create_time(), child.ppid()
            except psutil.Error:
                continue
        # On Windows the python.exe of a venv starts the real one with the same words.
        launchers = {parent for _, _, parent in found.values()}
        serving = [(born, child) for child, born, _ in found.values() if child.pid not in launchers]
        return [child for _, child in sorted(serving, key=lambda row: row[0])]

    def restart(self, **options):
        """A graceful restart. Returns the old process and the new one."""
        [old] = self.workers()
        assert request_restart(self.home, self.port, **options)["restarted"]
        new = next(w for w in self.workers() if w.pid != old.pid)
        return old, new

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate() if os.name == "nt" else self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(30)
            except subprocess.TimeoutExpired:
                for child in self.workers():
                    child.kill()
                self.proc.kill()
                self.proc.wait()

    def reopen(self, name):
        self.service.limited.discard(name)
        home = self.root / name
        dot_limits._record(home, dot_limits.WORKER, dot_limits.scope(home), time.time(), success=True, source="worker")

    def limit(self, name):
        """The success of a turn that has just ended can still be on its way to the record. The limit is the last word."""
        self.service.limited.add(name)
        home = self.root / name
        # On a busy computer it is written later than the look below lasts. The record names the turns it has seen.
        ended = {t["row"]["id"] for t in self.turns(name) if t["row"]["status"] == "TURN_STATUS_COMPLETED"}
        missing = {hashlib.sha256(turn.encode()).hexdigest() for turn in ended}
        # A turn whose reader had left is never recorded, so this wait has an end.
        end = time.monotonic() + 10
        while not missing <= self.recorded(home) and time.monotonic() < end:
            time.sleep(0.02)
        held = 0
        while held < 5:
            if dot_limits.blocked(dot_limits.member_evidence(home)):
                held += 1
            else:
                held = 0
                dot_limits._record(home, dot_limits.WORKER, dot_limits.scope(home), time.time(), source="worker")
            time.sleep(0.1)

    @staticmethod
    def recorded(home):
        """The turns that the record of the account has seen, each as a digest."""
        rows = dot_limits._read(dot_limits._path(home, dot_limits.WORKER))
        return set(rows.get(dot_limits.scope(home), {}).get("seen", ()))

    def due(self, name):
        """The time of the limit is over, and nobody has tested the account since."""
        self.limit(name)
        home, held = self.root / name, 0
        while held < 5:
            # The success of a turn that has just ended can still be on its way to the record.
            evidence = dot_limits.member_evidence(home)
            if evidence.get("probe_due") and not dot_limits.blocked(evidence):
                held += 1
            else:
                held, at = 0, time.time() - 700
                row = dict(at=at, first=at, count=1, source="worker", seen=[])
                dot_limits._update(home, dot_limits.WORKER, dot_limits.scope(home), lambda _, row=row: row)
            time.sleep(0.1)

    def waiting(self):
        with self.shares.transaction() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT conversation FROM queue ORDER BY since")]

    def visits(self, name):
        with self.shares.transaction() as db:
            rows = db.execute("SELECT conversation FROM visits WHERE kind='account' AND name=?", (name,))
            return [row[0] for row in rows]

    def turns(self, name):
        turns = list(self.service.turns.values())
        return [t for t in turns if self.service.owner.get(t["thread"]) == name and t["task"] != "test"]


@pytest.fixture
def two(tmp_path, monkeypatch):
    started = []

    def make(**options):
        started.append(Gateways(tmp_path, monkeypatch, **options))
        return started[-1]

    yield make
    for gateways in started:
        gateways.stop()
        same_window(gateways.remote.asb)


def client(gateways, number):
    made = Client(gateways, number)
    made.patience = 120
    return made


def paused(gateways):
    """A conversation at the first account whose tool call is open. The client has run it."""
    gateways.shares.set("account", "b", 0, None)
    one = client(gateways, 1).say()
    assert one.take(one.send(30))
    assert [len(gateways.turns(name)) for name in "ab"] == [1, 0]
    gateways.shares.remove("account", "b")
    return one


def moved_once(gateways, one, answer):
    assert answer == "finished after 1"
    assert one.ran == ["task-1-1 step 0"]
    [new] = gateways.turns("b")
    told = [m["text"] for m in gateways.remote.asb.added if m["turn"] == new["row"]["id"]]
    assert "result of task-1-1 step 0" in str(told)
    time.sleep(DEADLINE + 1.5)
    assert len(gateways.turns("a")) == len(gateways.turns("b")) == 1
    assert gateways.service.offered == [], "the first worker got an answer to its call after the move"
    assert gateways.turns("a")[0]["row"]["status"] == "TURN_STATUS_INTERRUPTED"


@pytest.mark.parametrize("old_process", ["hands over", "keeps the call", "keeps the call, then killed"])
def test_a_tool_result_moves_while_another_process_holds_its_call(two, old_process):
    deadline = 25  # The restart takes some seconds on a busy computer. The move must come before the deadline.
    gateways = two(deadline=deadline)
    # An old request keeps the first process alive.
    slow = client(gateways, 2).say()
    gateways.service.silent = True
    answers = []
    pending = threading.Thread(target=lambda: answers.append(slow.post()), daemon=True)
    pending.start()
    until(lambda: gateways.service.turns, 30)
    gateways.service.silent = False
    if old_process != "hands over":
        (gateways.root / "keep").touch()
    first = [name for name in "ab" if gateways.turns(name)]
    gateways.shares.set("account", "b", 0, None)
    one = client(gateways, 1).say()
    called = time.monotonic()
    assert one.take(one.send(30))
    [turn] = [t for t in gateways.turns("a") if t["task"] == "task-1-1"]
    gateways.shares.remove("account", "b")
    old, new = gateways.restart()
    assert first and old.is_running() and new.is_running()
    if old_process != "hands over":
        # A reader that opens its stream again is away for a moment.
        until(lambda: turn["thread"] in gateways.remote.reading(old.pid), 30)
    gateways.limit("a")
    if old_process.endswith("killed"):
        old.kill()
        old.wait(10)
    answer = one.work(60)
    assert time.monotonic() - called < deadline, "too slow: the deadline was over before the move"
    assert answer == "finished after 1" and one.ran == ["task-1-1 step 0"]
    assert old_process.endswith("killed") or old.is_running()
    time.sleep(max(0, called + deadline + 3 - time.monotonic()))
    turns = [t for name in "ab" for t in gateways.turns(name) if t["task"] == "task-1-1"]
    assert [gateways.service.owner[t["thread"]] for t in turns] == ["a", "b"]
    assert not [row for row in gateways.service.offered if row[0].startswith(turn["row"]["id"] + "-")]
    assert turn["row"]["status"] == "TURN_STATUS_INTERRUPTED"
    if not old_process.endswith("killed"):
        gateways.service.wake(old=True)
        until(lambda: answers, 30)
    pending.join(5)
    assert not pending.is_alive()


@pytest.mark.parametrize("codex", [False, True], ids=["pool", "codex credits"])
@pytest.mark.parametrize(
    ("drain", "full"), [(2, False), (None, False), (None, True)], ids=["short drain", "default drain", "disk full"]
)
def test_restart_with_a_tool_timeout_already_sent(two, tmp_path, monkeypatch, drain, codex, full):
    deadlines = tmp_path / "expire-tools"
    deadlines.mkdir()
    if full:
        (tmp_path / "full-on-claim").touch()
    # A gateway cuts a connection that is idle for 15 s. Here it has to stay, however slow the restart is.
    monkeypatch.setenv("TWO_GATEWAYS_IDLE", "3600")
    gateways = two(deadline=DEADLINE if full else 900, codex=codex)
    sent, release, finished = (threading.Event() for _ in range(3))
    respond = gateways.remote.asb.respond_server_request

    def receive(*args, success=True, **kwargs):
        if success:
            # Both gateways answered the same open call. Let the service accept the timeout first.
            release.set()
            assert finished.wait(30)
            return respond(*args, success=True, **kwargs)
        sent.set()
        assert release.wait(60)
        try:
            return respond(*args, success=False, **kwargs)
        finally:
            finished.set()

    gateways.remote.asb.respond_server_request = receive
    try:
        one = client(gateways, 1).say()
        if codex:
            gateways.shares.set(*CODEX, 1, None)
            one.body["model"] = "gpt-6.3-astra"
        assert one.take(one.send(30))
        [turn] = gateways.service.running()
        if not full:
            (deadlines / turn["row"]["id"]).touch()
        assert sent.wait(30)
        if full:
            assert (tmp_path / "claim-write-failed").exists()
        # Hold a connection that the old process accepted. The short drain cuts it before the client returns.
        with httpx.Client() as connection:
            assert connection.get(gateways.base + "/healthz").status_code == 200
            idle = time.monotonic()
            old, _ = gateways.restart(drain=drain)
            if drain:
                old.wait(30)
            assert one.work(30) == "finished after 1"
            running = old.is_running()
            if not drain and time.monotonic() - idle < DEFAULT_SOCKET_TIMEOUT:  # Then it cuts an idle connection.
                assert running
        release.set()
        assert finished.wait(30)
        assert one.ran == ["task-1-1 step 0"] and not one.failures
        result = "result of task-1-1 step 0"
        direct = sum(text.count(result) for _, text in gateways.service.taken)
        history = sum(m["text"].count(result) for m in gateways.remote.asb.added)
        assert direct + history == 1, (direct, history)
    finally:
        release.set()


@pytest.mark.parametrize("restart", [True, False])
def test_result_on_a_draining_connection_after_the_timeout_arrived(two, tmp_path, restart):
    deadlines = tmp_path / "expire-tools"
    deadlines.mkdir()
    gateways = two(deadline=900)
    one = paused(gateways)
    [turn] = gateways.service.running()
    gateways.limit("a")
    gateways.shares.set("account", "b", 0, time.time() + 500)
    (tmp_path / "keep").touch()  # The held request resumes before this reader hands over.
    accepted, reply = threading.Event(), threading.Event()
    respond = gateways.remote.asb.respond_server_request

    def receive(*args, success=True, **kwargs):
        result = respond(*args, success=success, **kwargs)
        if not success:
            accepted.set()
            assert reply.wait(60)
        return result

    gateways.remote.asb.respond_server_request = receive
    with ThreadPoolExecutor(max_workers=1) as clients:
        answer = clients.submit(one.work, 30)
        try:
            until(lambda: httpx.get(gateways.base + "/healthz").json().get("limit_wait", {}).get("waiting") == 1, 30)
            old = gateways.restart()[0] if restart else gateways.workers()[0]
            (deadlines / turn["row"]["id"]).touch()
            assert accepted.wait(30)
            gateways.reopen("a")
            assert answer.result(30) == "finished after 1" and old.is_running()
            assert not one.failures and one.ran == ["task-1-1 step 0"]
            result = "result of task-1-1 step 0"
            assert sum(m["text"].count(result) for m in gateways.remote.asb.added) == 1
            assert not any(result in text for _, text in gateways.service.taken)
        finally:
            reply.set()


@pytest.mark.parametrize("still_limited", [True, False])
@pytest.mark.parametrize("step", STEPS)
def test_a_crash_in_the_middle_of_a_move(two, tmp_path, step, still_limited):
    deadlines = tmp_path / "expire-tools"
    deadlines.mkdir()
    # Only the end of the test makes a call late. A slow start or a slow disk before it must not.
    gateways = two(deadline=900)
    one = paused(gateways)
    gateways.limit("a")
    (gateways.root / "die").write_text(step)
    assert one.post() is None, "the gateway did not die"
    assert (gateways.root / "died").exists(), one.failures
    gateways.proc.wait(30)
    if not still_limited:
        # The first account takes requests again before the client comes back.
        gateways.service.limited.clear()
        home = gateways.root / "a"
        dot_limits._record(home, dot_limits.WORKER, dot_limits.scope(home), time.time(), success=True, source="worker")
    gateways.start()
    answer = one.work(90)
    assert answer == "finished after 1" and one.ran == ["task-1-1 step 0"]
    # Whoever still reads one of these turns now finds its call late and would answer it with a failure.
    for turn_id in gateways.service.turns:
        (deadlines / turn_id).touch()
    time.sleep(1.5)
    # The result went to one worker, once: as the reply to its call, or in the history of a new turn.
    delivered = [row for row in gateways.service.taken if "result of task-1-1 step 0" in row[1]]
    delivered += [m for m in gateways.remote.asb.added if "result of task-1-1 step 0" in m["text"]]
    assert len(delivered) == 1, delivered
    assert all(success for _, _, success in gateways.service.offered)
    running = [t for name in "ab" for t in gateways.turns(name) if t["row"]["status"] == "TURN_STATUS_IN_PROGRESS"]
    assert not running


@pytest.mark.parametrize("wait", ["1", "10"])
@pytest.mark.parametrize("killed", [False, True])
def test_twelve_clients_keep_their_order_over_a_restart(two, killed, wait):
    gateways = two(wait=wait, idle_yields=False)
    gateways.shares.set("account", "a", 0, None)
    gateways.shares.set("account", "b", 1, None)
    gateways.service.steps = 0
    assert client(gateways, 1).say().work(30) == "finished after 0"
    order, failed, clients = [], [], []

    def work(number):
        try:
            assert clients[number - 2].work(400) == "finished after 0"
            order.append(number)
        except BaseException as exc:  # noqa: BLE001
            failed.append((number, repr(exc)))

    def join(number):
        clients.append(client(gateways, number).say())
        clients[-1].patience = 400
        threading.Thread(target=work, args=(number,), daemon=True).start()
        until(lambda: len(gateways.waiting()) == number - 1, 60)

    for number in range(2, 8):
        join(number)
    old, new = gateways.restart()
    for number in range(8, 14):
        join(number)
    ranks = gateways.waiting()
    if killed:
        old.kill()
        old.wait(10)
    for served in range(1, 13):
        [holder] = gateways.visits("b")
        gateways.shares.leave(("account", "b"), holder)
        until(lambda count=served: failed or len(order) == count, 45)
        assert not failed
        assert order == list(range(2, 2 + served))
        assert gateways.visits("b") == [ranks[served - 1]]
    assert gateways.waiting() == []
    assert new.is_running()
    assert len(gateways.turns("b")) == 13
    if killed:
        assert all(c.failures for c in clients[:6]) and not any(c.failures for c in clients[6:])


def test_an_idle_place_goes_down_the_queue_by_itself(two):
    """One place, eight clients over two gateways. Nobody gives a place back, and nobody waits three minutes."""
    gateways = two()
    gateways.shares.set("account", "a", 0, None)
    gateways.shares.set("account", "b", 1, None)
    gateways.service.steps = 0
    gateways.shares.admit([("account", "b")], "at work", run="held")
    order, failed = [], []

    def work(number, one):
        try:
            assert one.work(200) == "finished after 0"
            order.append(number)
        except BaseException as exc:  # noqa: BLE001
            failed.append((number, repr(exc)))

    for number in range(1, 9):
        if number == 5:
            gateways.restart()
        one = client(gateways, number).say()
        one.patience = 200
        threading.Thread(target=work, args=(number, one), daemon=True).start()
        until(lambda count=number: len(gateways.waiting()) == count, 60)
    began = time.monotonic()
    gateways.shares.end_place("held", True, True)
    until(lambda: failed or len(order) == 8, 90)
    assert not failed and order == list(range(1, 9)) and time.monotonic() - began < 90
    assert len(gateways.turns("b")) == 8 and not gateways.waiting()


@pytest.mark.parametrize("way", ["stay", "switch"])
@pytest.mark.parametrize("late", [False, True], ids=["in time", "after the tool deadline"])
def test_open_calls_leave_a_closed_account_when_another_opens(two, way, late):
    """Ten conversations waited for hours at an account whose limit was over, but which the operator had closed."""
    gateways = two(deadline=3 if late else 900)
    gateways.shares.set("account", "b", 0, None)
    clients, answers, failed = [client(gateways, n).say() for n in range(1, 11)], {}, []
    for one in clients:
        one.patience = 200
        assert one.take(one.send(30))
    if late:  # The gateway has answered the open calls with a failure, and their turns are over.
        until(lambda: not gateways.service.running(), 30)
    gateways.due("a")
    gateways.shares.set("account", "a", 0, time.time() + 9000)
    gateways.shares.set("account", "b", 0, time.time() + 500)
    before = len(gateways.service.turns)

    def work(one):
        try:
            answers[one.number] = one.work(200)
        except BaseException as exc:  # noqa: BLE001
            failed.append((one.number, repr(exc)))

    for one in clients:
        threading.Thread(target=work, args=(one,), daemon=True).start()
    until(lambda: failed or len(gateways.waiting()) == 10, 30)
    assert not failed
    health = httpx.get(gateways.base + "/healthz").json()
    assert health["limit_wait"]["waiting"] == 10
    if way == "switch":
        # The held streams stay at the old process as long as it runs. Its end sends the clients to the new one.
        old, _ = gateways.restart(drain=2)
        old.wait(60)
        until(lambda: httpx.get(gateways.base + "/healthz").json().get("limit_wait", {}).get("waiting") == 10, 30)
    assert not answers and len(gateways.service.turns) == before
    gateways.shares.remove("account", "b")
    until(lambda: failed or len(answers) == 10, 60)
    assert not failed and set(answers.values()) == {"finished after 1"}
    time.sleep(4)
    told = [row[1] for row in gateways.service.taken] + [m["text"] for m in gateways.remote.asb.added]
    for one in clients:
        assert one.ran == [f"task-{one.number}-1 step 0"]
        assert sum(f"result of task-{one.number}-1 step 0" in text for text in told) == 1
        assert len(one.failures) <= (way == "switch")
    assert len(gateways.turns("a")) == len(gateways.turns("b")) == 10
    assert not [
        t
        for t in gateways.service.turns.values()
        if t["task"] == "test" and t["thread"] in {k for k, name in gateways.service.owner.items() if name == "a"}
    ]
    assert late or gateways.service.offered == [], "the first worker got an answer to its call after the move"
    assert not [t for t in gateways.turns("a") if t["row"]["status"] == "TURN_STATUS_IN_PROGRESS"]
    rows = [json.loads(line) for line in (gateways.home / ".dot_bridge/gateway-access.jsonl").read_text().splitlines()]
    assert len({r["conv"] for r in rows if r.get("event") == "limit_wait"}) == 10


class RestartClient(Client):
    def post(self, *args, **kwargs):
        response = super().post(*args, **kwargs)
        if response is None:
            status, event, _ = self.failures[-1]
            if status:
                assert (status, event) == (200, "response.failed"), self.failures
                assert self.last["response"]["error"]["code"] == "stream_lost", self.last
        return response


@pytest.mark.parametrize("opens", ["first account", "other account"])
@pytest.mark.parametrize("way", ["graceful", "graceful, short drain", "stop and start"])
@pytest.mark.parametrize("late", [False, True], ids=["in time", "after the tool deadline"])
def test_waiting_conversations_survive_a_restart(two, tmp_path, way, opens, late):
    """The account of all conversations is at its limit, and the other one is closed until later."""
    deadlines = tmp_path / "expire-tools"
    if late:
        deadlines.mkdir()
    gateways = two(deadline=900)
    gateways.shares.set("account", "b", 0, None)
    clients, answers, failed = [RestartClient(gateways, n).say() for n in range(1, 7)], {}, []
    for one in clients:
        one.patience = 200
        assert one.take(one.send(30))
    for one in clients[3:]:  # These three have their answer and a new message. The others send a tool result.
        assert not one.take(one.send(30))
        one.say()

    def workers():  # Without that of the small test turn.
        return {turn["thread"] for name in "ab" for turn in gateways.turns(name)}

    first = workers()
    running = gateways.service.running()
    assert {t["task"] for t in running} == {f"task-{n}-1" for n in (1, 2, 3)}
    pending = {t["row"]["id"]: t["open"] for t in running}
    if late:
        # Only the three outstanding results are late. Setup and subsequent turns keep their full deadline.
        for turn_id in pending:
            (deadlines / turn_id).touch()
        # The turn completion can update quota evidence. Record the fixture limit after that write.
        until(lambda: all((deadlines / f"{turn_id}.ended").exists() for turn_id in pending), 30)
        assert not gateways.service.running()
        assert {rid for rid, _, ok in gateways.service.offered if not ok} == set(pending.values())
    gateways.limit("a")
    gateways.shares.set("account", "b", 0, time.time() + 500)

    def work(one):
        try:
            answers[one.number] = one.work(200)
        except BaseException as exc:  # noqa: BLE001
            failed.append((one.number, repr(exc)))

    for one in clients:
        threading.Thread(target=work, args=(one,), daemon=True).start()
    log = gateways.root / "home/.dot_bridge/gateway-access.jsonl"

    def all_waiting():
        return httpx.get(gateways.base + "/healthz").json().get("limit_wait", {}).get("waiting") == len(clients)

    until(lambda: failed or all_waiting(), 60)
    assert not answers and not failed, log.read_text()[-3000:]
    if way == "stop and start":
        gateways.stop()
        gateways.start()
    else:
        old, _ = gateways.restart(**({"drain": 2} if "short" in way else {}))
        if "short" in way:
            old.wait(60)
        else:
            assert old.is_running()
    if way != "graceful":
        until(lambda: failed or all_waiting(), 60)
    assert not answers and not failed
    if opens == "first account":
        gateways.reopen("a")
    else:
        gateways.shares.remove("account", "b")
    until(lambda: failed or len(answers) == 6, 90)
    assert not failed
    assert set(answers.values()) == {"finished after 1"}
    assert all(max(one.ran.count(step) for step in one.ran) == 1 for one in clients)
    repeats = {one.number: one.failures for one in clients}
    assert (not any(repeats.values())) == (way == "graceful"), repeats
    made = len(workers() - first)
    # The first workers go on where they were. At another account each conversation needs a new one.
    # A result after the deadline finds its turn ended, and goes on with a new worker from the history.
    assert made == ((3 if late else 0) if opens == "first account" else 6), made
    for number in (1, 2, 3):
        result = f"result of task-{number}-1 step 0"
        history = sum(m["text"].count(result) for m in gateways.remote.asb.added)
        direct = sum(text.count(result) for _, text in gateways.service.taken)
        assert (direct, history) == ((0, 1) if late or opens == "other account" else (1, 0))
    assert len(gateways.turns("b")) >= (0 if opens == "first account" else 6)


@pytest.mark.parametrize("at", ["a tool call", "an answer", "a running turn"])
@pytest.mark.parametrize("way", ["graceful", "stop and start"])
def test_a_conversation_on_codex_credits_survives_a_restart(two, way, at):
    gateways = two(deadline=900, codex=True)
    gateways.shares.set(*CODEX, 1, None)
    one = client(gateways, 1)
    one.body["model"] = "gpt-6.3-astra"
    one.say()
    answers = []
    if at == "a running turn":
        gateways.service.silent = True
        threading.Thread(target=lambda: answers.append(one.work(90)), daemon=True).start()
        until(lambda: gateways.service.running(), 30)
    else:
        assert one.take(one.send(30))
        if at == "an answer":
            assert not one.take(one.send(30))
            one.say()
    if way == "graceful":
        gateways.restart()
    else:
        gateways.stop()
        gateways.start()
    if at == "a running turn":
        gateways.service.wake(old=True)
        until(lambda: answers, 60)
    else:
        answers.append(one.work(60))
    assert answers == ["finished after 1"], one.failures
    assert max(one.ran.count(step) for step in one.ran) == 1
    assert all("prewarm" in row for row in gateways.remote.asb.forks)
    # Nobody else gets the one place in between, and the restart loses none.
    with gateways.shares.transaction() as db:
        assert db.execute("SELECT count(*) FROM visits WHERE kind='codex'").fetchone() == (1,)


def test_a_request_that_does_not_wait_overtakes_nobody(two):
    gateways = two(idle_yields=False)
    gateways.shares.set("account", "a", 0, None)
    gateways.shares.set("account", "b", 1, None)
    gateways.service.steps = 0
    assert client(gateways, 1).say().work(30) == "finished after 0"
    streams = client(gateways, 2).say()
    answers = []
    threading.Thread(target=lambda: answers.append(streams.work(60)), daemon=True).start()
    until(lambda: gateways.waiting(), 15)
    asks = client(gateways, 3).say()
    asks.body["stream"] = False
    asks.headers["X-Dot-Bridge-Limit-Wait"] = "0"
    [holder] = gateways.visits("b")
    refused = httpx.post(
        gateways.base + "/v1/responses",
        json=asks.body,
        headers={"Authorization": f"Bearer {TOKEN}", **asks.headers},
        timeout=30,
    )
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "gateway_share_limit"
    gateways.shares.leave(("account", "b"), holder)
    while not answers:
        assert asks.post() is None or answers
        assert asks.failures[-1][:2] == (429, "gateway_share_limit") and int(asks.failures[-1][2]) >= 1
        time.sleep(0.05)
    [holder] = gateways.visits("b")
    gateways.shares.leave(("account", "b"), holder)
    assert asks.work(30) == "finished after 0"


def test_a_start_with_a_signed_out_member(two):
    """The healthy member serves, and the open call of the other one waits for its sign-in."""
    gateways = two(deadline=900)
    one = paused(gateways)
    login = gateways.root / "a" / "auth.json"
    saved = login.read_bytes()
    login.unlink()
    gateways.stop()
    gateways.start()

    def health():
        return httpx.get(gateways.base + "/healthz", timeout=30).json()

    assert health()["signed_out_members"] == [1]
    listed = httpx.get(gateways.base + "/v1/codex/models", headers={"Authorization": f"Bearer {TOKEN}"}, timeout=30)
    assert listed.status_code == 200 and listed.json()["models"]
    assert client(gateways, 2).say().work(60) == "finished after 1"
    assert len(gateways.turns("b")) == 1
    assert one.post() is None
    assert one.failures[-1] == (503, "pool_unavailable", "60") and "member 1" in one.message
    assert len(gateways.turns("a")) == len(gateways.turns("b")) == 1 and not gateways.remote.asb.interrupts
    login.write_bytes(saved)
    assert one.work(60) == "finished after 1" and one.ran == ["task-1-1 step 0"]
    assert "signed_out_members" not in health()
    result = "result of task-1-1 step 0"
    assert sum(result in text for _, text in gateways.service.taken) == 1
    assert not any(result in row["text"] for row in gateways.remote.asb.added)


def test_all_revoked_on_running_gateway_and_restart(two):
    from dot_bridge.auth import AuthManager, load_auth_file

    gateways = two(deadline=900)
    for n in "ab":
        path = gateways.root / n
        AuthManager(path).refused("token_revoked", load_auth_file(path).access_token)
    health = httpx.get(gateways.base + "/healthz", timeout=15).json()
    assert health["signed_out_members"] == [1, 2]
    gateways.stop()
    with pytest.raises(AssertionError, match="usable sign-in"):
        gateways.start()
    write_auth_json(gateways.root / "b", account_id="acct-b", user_id="user-b")
    gateways.start()
    assert httpx.get(gateways.base + "/healthz", timeout=15).json()["signed_out_members"] == [1]
    assert client(gateways, 1).say().work(45) == "finished after 1"
    assert not gateways.turns("a") and gateways.turns("b")


@pytest.mark.parametrize("codex", [False, True], ids=["worker", "capped model"])
def test_client_share_wait_survives_pool_restart(two, codex):
    gateways = two(codex=codex, separate_clients=True, idle_yields=False)
    gateways.service.steps = 0
    gateways.shares.set("client", "first", 1, None)
    if codex:
        gateways.shares.set(*CODEX, 5, None)

    def turn(number):
        request = client(gateways, number).say()
        if codex:
            request.body["model"] = "gpt-6.3-astra"
        return request

    assert turn(1).work(30) == "finished after 0"
    queued = turn(2)
    queued.headers["X-Dot-Bridge-Limit-Wait"] = "1"
    with ThreadPoolExecutor(1) as threads:
        # One HTTP request, with no retry by the worker.
        future = threads.submit(queued.post)
        try:
            until(lambda: gateways.waiting() or future.done(), 20)
            assert gateways.waiting() and not future.done()
            gateways.restart()
            other = turn(3)
            other.token = "synthetic-other-client"
            assert other.work(30) == "finished after 0"
            impatient = turn(4)
            impatient.headers["X-Dot-Bridge-Limit-Wait"] = "0"
            assert impatient.post() is None and impatient.failures[-1][:2] == (429, "gateway_share_limit")
        finally:
            gateways.shares.remove("client", "first")
        assert future.result(timeout=45)["status"] == "completed" and queued.failures == []
    assert not gateways.waiting()
