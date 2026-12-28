# SPDX-License-Identifier: 0BSD
"""Who waits for a build stands in a line: in the order of arrival, with a place and a likely time."""

import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from filelock import FileLock, Timeout

from dot_bridge import compute_record, compute_repeat


def until(true, seconds=30):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end
        time.sleep(0.01)


def tickets(path):
    return sorted(path.with_suffix(".queue").glob("*.ticket"))


@contextmanager
def held(path):
    """Another thread has this lock until `free` is set or the block ends."""
    began, free = threading.Event(), threading.Event()

    def hold():
        with FileLock(str(path)):
            began.set()
            free.wait(60)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert began.wait(30)
        yield free
    finally:
        free.set()
        thread.join(30)


def test_the_line_is_in_the_order_of_arrival_and_says_place_and_time(tmp_path):
    path = tmp_path / "build.lock"
    entered, said = [], [[] for _ in range(4)]

    def wait(index):
        with compute_repeat.minutes(said[index].append), compute_repeat.take(path, 60, typical_s=450):
            with compute_record.noted(path, "configuration"):
                entered.append(index)
                if index < 3:  # The next one sees that it is the first now, before it gets the lock.
                    until(lambda: any(line.startswith("Now place 1 in the line") for line in said[index + 1]))

    with ThreadPoolExecutor(4) as pool:
        with compute_repeat.take(path, 5), compute_record.noted(path, "configuration"):
            jobs = []
            for index in range(4):
                jobs.append(pool.submit(wait, index))
                until(lambda index=index: len(tickets(path)) == index + 1)
            until(lambda: all(said))
        for job in jobs:
            job.result()
    assert entered == [0, 1, 2, 3]
    for index, minutes in enumerate((8, 15, 23, 30)):
        assert said[index][0].endswith(f": place {index + 1} in the line, about {minutes} min to wait")
    assert not tickets(path)


def test_somebody_who_comes_later_does_not_pass_the_first_one(tmp_path):
    """Seen live: one that came later went first, and three waited 18 minutes."""
    path = tmp_path / "build.lock"
    order = []

    def first():
        with compute_repeat.take(path, 60, pause=lambda s: time.sleep(0.5)):  # It looks seldom.
            order.append("first")

    def later():
        with compute_repeat.take(path, 60, pause=lambda s: time.sleep(0.001)):
            order.append("later")

    with held(path) as free:
        waiting = [threading.Thread(target=first)]
        waiting[0].start()
        until(lambda: len(tickets(path)) == 1)
        waiting.append(threading.Thread(target=later))
        waiting[1].start()
        until(lambda: len(tickets(path)) == 2)
        free.set()
        for thread in waiting:
            thread.join(60)
    assert order == ["first", "later"]


def test_a_waiter_that_was_killed_gives_its_place_up(tmp_path):
    path = tmp_path / "build.lock"
    program = "import sys; from dot_bridge.compute_repeat import take; take(sys.argv[1], 60)"
    source = str(Path(compute_repeat.__file__).parents[1])
    with ThreadPoolExecutor(1) as pool:
        with compute_repeat.take(path, 5):
            killed = subprocess.Popen(
                [sys.executable, "-c", program, str(path)], env={**os.environ, "PYTHONPATH": source}
            )
            try:
                until(lambda: len(tickets(path)) == 1)

                def wait():
                    with compute_repeat.take(path, 60):
                        return True

                job = pool.submit(wait)
                until(lambda: len(tickets(path)) == 2)
            finally:
                killed.kill()
                killed.wait(30)
        assert job.result(60)
    assert not tickets(path)


def test_the_end_of_the_wait_leaves_no_ticket(tmp_path):
    path = tmp_path / "build.lock"
    with held(path), pytest.raises(Timeout):
        compute_repeat.take(path, 0.2)
    assert not tickets(path)
    with compute_repeat.take(path, 0):
        pass
