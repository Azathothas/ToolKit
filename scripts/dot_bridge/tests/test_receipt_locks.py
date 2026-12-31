# SPDX-License-Identifier: 0BSD
"""One writer per receipt and per pooled conversation, without a wait for unrelated work."""

import os
import random
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from filelock import FileLock
from provider_harness import CATALOG, Harness

from dot_bridge import affinity, replay
from dot_bridge.errors import BridgeError

A, B, C = "abc" + "1" * 61, "abc" + "2" * 61, "abd" + "3" * 61
SWEEP = "00" + "4" * 62  # Keys that start with 00 to 03 also clean up.

# One owner in another process. `inside` exists only while somebody works on the key.
WORKER = """
import os, sys, time
from pathlib import Path
from dot_bridge import replay
home, key, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
seconds = float(sys.argv[4]) if len(sys.argv) > 4 else None
inside = home / "inside"
if mode == "hold":
    with replay.claim(home, key) as receipt:
        receipt.save(state="submitting", created_at=time.time())
        print("held", flush=True)
        if seconds is None:
            sys.stdin.readline()
        else:
            time.sleep(seconds)
        receipt.rejected()
else:
    print("ready", flush=True)
    sys.stdin.readline()
    rounds, end = 0, time.monotonic() + seconds
    while time.monotonic() < end:
        with replay.claim(home, key) as receipt:
            os.close(os.open(inside, os.O_CREAT | os.O_EXCL))
            receipt.save(state="submitting", created_at=time.time())
            time.sleep(0.002)
            if mode == "remove":
                receipt.rejected()
            os.unlink(inside)
        rounds += 1
    print(rounds, flush=True)
"""


def folder(home):
    return home / ".dot_bridge" / "replay"


def owner_files(home):
    return [p.name for p in folder(home).glob("*.owner.lock")]


def repeat(action, done):
    """Cleanup never waits. Windows can report the lock or the file of a dead owner as busy for a moment."""
    end = time.monotonic() + 10
    while True:
        action()
        if done() or time.monotonic() > end:
            return done()
        time.sleep(0.05)


def sweep(home):
    with replay.claim(home, SWEEP):
        pass


def spawn(home, key, mode, seconds=None):
    argv = [sys.executable, "-c", WORKER, str(home), key, mode]
    if seconds is not None:
        argv.append(str(seconds))
    process = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert process.stdout.readline().strip() in ("held", "ready")
    return process


@contextmanager
def held(home, key):
    """Another request that works on `key` for the whole block."""
    up, done = threading.Event(), threading.Event()

    def hold():
        with replay.claim(home, key):
            up.set()
            done.wait(60)

    thread = threading.Thread(target=hold)
    thread.start()
    assert up.wait(10)
    try:
        yield
    finally:
        done.set()
        thread.join()


@pytest.fixture
def h(tmp_path):
    server = Harness(tmp_path, confirm_wait_seconds=0)
    try:
        yield server
    finally:
        server.stop()


def test_unrelated_conversations_never_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0)
    with held(tmp_path, A):
        for key in (C, B):
            with replay.claim(tmp_path, key):
                assert set(owner_files(tmp_path)) == {A + ".owner.lock", key + ".owner.lock"}
    assert owner_files(tmp_path) == []


@pytest.mark.parametrize("other", ["thread", "process"])
def test_second_writer_of_one_conversation_is_refused(tmp_path, monkeypatch, other):
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.3, raising=False)
    process = spawn(tmp_path, A, "hold", 60) if other == "process" else None
    try:
        with held(tmp_path, A if other == "thread" else C):
            with pytest.raises(BridgeError, match="Another writer") as caught, replay.claim(tmp_path, A):
                pytest.fail("two writers")
            assert caught.value.code == "conversation_conflict"
    finally:
        if process:
            process.kill()
            process.wait()


@pytest.mark.parametrize("mode", ["keep", "remove"])
def test_processes_never_overlap(tmp_path, mode):
    workers = [spawn(tmp_path, A, mode, 2) for _ in range(3)]
    for worker in workers:
        worker.stdin.write("go\n")
        worker.stdin.flush()
    rounds = [worker.communicate(timeout=30)[0].strip() for worker in workers]
    assert [worker.returncode for worker in workers] == [0, 0, 0]
    assert all(int(n) > 0 for n in rounds)
    assert owner_files(tmp_path) == []
    assert (folder(tmp_path) / (A + ".json")).exists() == (mode == "keep")


def test_killed_owner_frees_the_conversation(tmp_path, monkeypatch):
    process = spawn(tmp_path, A, "hold")
    owner = folder(tmp_path) / (A + ".owner.lock")

    class KillOnContention(replay.FileLock):
        def acquire(self, *args, **kwargs):
            try:
                return super().acquire(*args, **kwargs)
            except replay.Timeout:
                if Path(self.lock_file) == owner and process.poll() is None:
                    process.kill()
                    process.wait(timeout=30)
                raise

    monkeypatch.setattr(replay, "FileLock", KillOnContention)
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 4)
    try:
        with replay.claim(tmp_path, A) as receipt:
            assert process.poll() is not None
            assert receipt.data["state"] == "submitting"
    finally:
        process.kill()
        process.communicate(timeout=30)
    assert owner_files(tmp_path) == []


def test_files_of_killed_owners_are_removed(tmp_path):
    process = spawn(tmp_path, A, "hold", 60)
    process.kill()
    process.wait()
    with held(tmp_path, B):
        sweep(tmp_path)
        assert len(owner_files(tmp_path)) == 2  # The routine cleanup leaves recent files alone.
        old = time.time() - replay.TTL - 60
        for name in owner_files(tmp_path):
            os.utime(folder(tmp_path) / name, (old, old))
        assert repeat(lambda: sweep(tmp_path), lambda: owner_files(tmp_path) == [B + ".owner.lock"])
    assert owner_files(tmp_path) == []


def test_receipt_removed_while_others_wait(tmp_path):
    process = spawn(tmp_path, A, "hold", 0.5)
    active, order, wrong = [], [], []

    def wait(name):
        try:
            with replay.claim(tmp_path, A) as receipt:
                active.append(name)
                order.append(name)
                if len(active) != 1 or receipt.data:
                    wrong.append(name)
                receipt.save(state="submitting", created_at=time.time())
                time.sleep(0.02)
                receipt.rejected()
                active.remove(name)
        except BridgeError as exc:
            wrong.append(exc)

    threads = [threading.Thread(target=wait, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    process.communicate(timeout=10)
    assert wrong == [] and sorted(order) == list(range(8))
    assert owner_files(tmp_path) == []


def test_many_conversations_on_few_guards(tmp_path):
    keys = [f"{n % 4:03x}{n:061x}" for n in range(200)]
    active, guard, wrong, count = set(), threading.Lock(), [], [0]
    end = time.monotonic() + 5

    def work(seed):
        pick = random.Random(seed)
        while time.monotonic() < end:
            n = pick.randrange(200)
            try:
                with replay.claim(tmp_path, keys[n]) as receipt:
                    with guard:
                        if n in active:
                            wrong.append(f"two writers of {n}")
                        active.add(n)
                        count[0] += 1
                    receipt.save(state="submitting", created_at=time.time())
                    time.sleep(0.05)
                    if n % 2:
                        receipt.rejected()
                    with guard:
                        active.discard(n)
            except Exception as exc:
                wrong.append(repr(exc))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert wrong == [] and count[0] > 40
    assert owner_files(tmp_path) == []
    assert len(list(folder(tmp_path).glob("*.lock"))) <= 4


def test_threads_queue_for_a_guard(tmp_path, monkeypatch):
    """Threads that all poll for the guard file starve each other. Only the first of the queue may poll."""
    polling, most, count, up = 0, 0, threading.Lock(), threading.Event()

    class Counted(FileLock):
        def acquire(self, *args, **kwargs):
            nonlocal polling, most
            guard = not Path(self.lock_file).name.endswith(".owner.lock")
            with count:
                polling += guard
                most = max(most, polling)
            up.set()
            try:
                return super().acquire(*args, **kwargs)
            finally:
                with count:
                    polling -= guard

    monkeypatch.setattr(replay, "FileLock", Counted)
    served = []

    def work(n):
        with replay.owned(tmp_path, f"abc{n}", 60):
            served.append(n)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(20)]
    with FileLock(str(tmp_path / "abc.lock")):
        for thread in threads:
            thread.start()
        assert up.wait(10)
        time.sleep(0.1)  # Without the queue the others reach the file in this time.
    for thread in threads:
        thread.join()
    assert most == 1 and sorted(served) == list(range(20))


def test_cleanup_and_status_pass_unrelated_work(tmp_path):
    root = folder(tmp_path)
    with replay.claim(tmp_path, A) as receipt:
        receipt.save(state="complete")
    with replay.claim(tmp_path, C) as receipt:
        receipt.save(state="submitting", created_at=time.time() - replay.PENDING_TTL)
    old = time.time() - replay.TTL - 60
    os.utime(root / (A + ".json"), (old, old))
    with held(tmp_path, B), held(tmp_path, "abd" + "5" * 61):
        state = lambda: replay.Receipt(root / (C + ".json")).data["state"]  # noqa: E731
        assert repeat(lambda: replay.status(tmp_path, None), lambda: state() == "retired")
        assert repeat(lambda: sweep(tmp_path), lambda: not (root / (A + ".json")).exists())


def test_cleanup_and_status_leave_owned_receipts(tmp_path):
    with replay.claim(tmp_path, A) as receipt:
        receipt.save(state="submitting", created_at=time.time() - replay.PENDING_TTL)
        saved = receipt.path.read_bytes()
        old = time.time() - replay.TTL - 60
        os.utime(receipt.path, (old, old))
        assert replay.status(tmp_path, None)["retired"] == 0
        sweep(tmp_path)
        assert receipt.path.read_bytes() == saved


def test_gateway_serves_a_request_beside_unrelated_work(h, monkeypatch):
    fingerprint = replay.fingerprint
    monkeypatch.setattr(replay, "fingerprint", lambda *a, **kw: (k := fingerprint(*a, **kw)) and "abc" + k[3:])
    body = dict(model=CATALOG[0]["slug"], input="hello")
    with held(h.home, A):
        reply = h.post("/v1/responses", body, {"idempotency-key": "one"})
    assert reply.status_code == 200 and len(h.asb.added) == 1


def test_gateway_names_a_busy_store_and_waits_for_a_second_writer(h, monkeypatch):
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.2, raising=False)
    monkeypatch.setattr(replay, "GUARD_WAIT_S", 0.2, raising=False)
    body, headers = dict(model=CATALOG[0]["slug"], input="hello"), {"idempotency-key": "one"}
    assert h.post("/v1/responses", body, headers).status_code == 200
    key = next(replay._pending_paths(h.home)).stem
    with FileLock(str(folder(h.home) / (key[:3] + ".lock"))):
        busy = h.post("/v1/responses", body, headers)
    assert busy.status_code == 503 and int(busy.headers["Retry-After"]) >= 1
    assert busy.json()["error"]["code"] == "server_busy" and "receipt store" in busy.json()["error"]["message"]
    second, path = [], folder(h.home) / (key + ".json")
    published = path.read_bytes()
    with held(h.home, key):
        # A stored answer is final, so nobody waits for the writer to leave.
        early = h.post("/v1/responses", body, headers)
        assert early.status_code == 200 and early.headers["x-dot-bridge-replayed"] == "true"
        replay.Receipt(path).save(state="submitting", phase="dispatching", created_at=time.time())
        thread = threading.Thread(target=lambda: second.append(h.post("/v1/responses", body, headers)))
        thread.start()
        time.sleep(0.6)
        assert second == []
        path.write_bytes(published)
    thread.join(10)
    assert second[0].status_code == 200 and second[0].headers["x-dot-bridge-replayed"] == "true"
    assert h.post("/v1/responses", body, headers).headers["x-dot-bridge-replayed"] == "true"
    assert len(h.asb.added) == 1


def test_short_key_does_not_meet_its_own_guard(tmp_path):
    first, second = replay.owned(tmp_path, "abc"), replay.owned(tmp_path, "abc")
    with first, replay.owned(tmp_path, "abcd"), pytest.raises(OSError), second:
        pytest.fail("two owners")
    assert list(tmp_path.glob("*.owner*")) == []


@pytest.mark.parametrize("by", ["conversation", "request"])
def test_pooled_conversations_never_wait_for_unrelated_work(tmp_path, by):
    store = affinity.Affinity(tmp_path)

    def lock(n, wait):
        name, request = (n, None) if by == "conversation" else (f"{n:064x}", f"abc{n:061x}")
        return store.lock(
            scope="s",
            fingerprint=request,
            revision="r",
            explicit=str(name),
            previous="",
            prefixes=[],
            outputs=[],
            fallback="",
            deadline=time.monotonic() + wait,
        )

    first, second = 1, 2
    if by == "conversation":
        seen = {}
        for second in range(100000):
            if (first := seen.setdefault(affinity.digest("s", str(second))[:3], second)) != second:
                break
    with lock(first, 5):
        with lock(second, 1) as conversation:
            assert conversation.key == str(second if by == "conversation" else f"{second:064x}")
        with pytest.raises(affinity.PoolError), lock(first, 0.3):
            pytest.fail("two owners")
    assert list(tmp_path.glob("*.owner*")) == []


def test_pool_start_removes_files_of_killed_owners(tmp_path):
    names = [A + ".owner.lock", B + ".owner.retry.lock"]
    for name in names:
        (tmp_path / name).touch()
    assert repeat(lambda: affinity.Affinity(tmp_path), lambda: not any((tmp_path / name).exists() for name in names))
