# SPDX-License-Identifier: 0BSD
"""The queue file does not answer for some seconds, during and after a restart. Nobody may lose a place or the order."""

import sqlite3
import threading
import time

import pytest
from test_limit_wait import until
from test_two_gateways import client, two  # noqa: F401


def stall(gateways, seconds):
    ready = threading.Event()

    def hold():
        db = sqlite3.connect(gateways.shares.path, timeout=30, isolation_level=None)
        db.execute("BEGIN IMMEDIATE")
        ready.set()
        time.sleep(seconds)
        db.execute("ROLLBACK")
        db.close()

    threading.Thread(target=hold, daemon=True).start()
    assert ready.wait(30)


@pytest.mark.parametrize(("seconds", "when"), [(6, "join"), (12, "later")])
def test_a_silent_queue_file_costs_no_place(two, seconds, when):  # noqa: F811
    gateways = two(wait="1", idle_yields=False)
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

    for number in range(2, 6):
        join(number)
    gateways.restart()
    if when == "join":
        stall(gateways, seconds)
    for number in range(6, 10):
        join(number)
    before = gateways.waiting()
    if when == "later":
        stall(gateways, seconds)
        time.sleep(seconds + 0.5)
    until(lambda: len(gateways.waiting()) == 8, 30)
    assert gateways.waiting() == before
    for served in range(1, 9):
        [holder] = gateways.visits("b")
        gateways.shares.leave(("account", "b"), holder)
        until(lambda count=served: failed or len(order) == count, 60)
        assert not failed
        assert order == list(range(2, 2 + served))
    assert gateways.waiting() == []
    assert not any(c.failures for c in clients[4:])
