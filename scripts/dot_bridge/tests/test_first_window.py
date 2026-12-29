# SPDX-License-Identifier: 0BSD
"""Accounts of one pool can offer different context windows. A conversation keeps the one that it began with."""

import json
import sqlite3
import threading
import time
from contextlib import closing

import pytest
from test_limit_wait import until
from test_pool_recovery import Client, Gateway

from dot_bridge import dot_limits

LARGE, SMALL = 872_000, 272_000


@pytest.fixture
def pooled(tmp_path, monkeypatch):
    made = []

    def make(**windows):
        gateway = Gateway(tmp_path, monkeypatch, windows)
        gateway.stop()
        gateway.config["limit_wait_seconds"] = 120
        gateway.start()
        made.append(gateway)
        return gateway

    yield make
    for gateway in made:
        gateway.stop()


def limit(gateway, name, on=True):
    getattr(gateway.service.limited, "add" if on else "discard")(name)
    home = next(m.profile.codex_home for m in gateway.members if m.profile.name == name)
    dot_limits._record(home, dot_limits.WORKER, dot_limits.scope(home), time.time(), success=not on, source="worker")


def workers(gateway):
    """Account and window of each worker of a conversation, in order."""
    talked = [row["thread"] for row in gateway.asb.added if not row["test"]]
    made = {
        f"fork-{n + 1}": f["config"] and f["config"]["model_context_window"] for n, f in enumerate(gateway.asb.forks)
    }
    return [(gateway.service.owner[thread], made[thread]) for thread in dict.fromkeys(talked)]


def begun(gateway, *, others=("b",), padding=0):
    """A conversation at account a with an answer. The others open afterwards."""
    for name in others:
        limit(gateway, name)
    client = Client(gateway).say()
    client.patience, client.padding = 60, "x" * padding
    assert client.work(60) == "finished after 1"
    client.padding = ""
    for name in others:
        limit(gateway, name, False)
    return client


def rows(gateway):
    return [r for r in map(json.loads, gateway.log_path.read_text().splitlines()) if r.get("path") == "/v1/responses"]


@pytest.mark.parametrize("known", ["kept", "from its worker"])
def test_a_short_conversation_shrinks_only_with_a_word(pooled, known):
    gateway = pooled(a=LARGE, b=SMALL)
    client = begun(gateway)
    assert workers(gateway) == [("a", LARGE)] and "context_window_reduced" not in rows(gateway)[-1]
    if known == "from its worker":  # A conversation from before the first window was kept.
        with closing(sqlite3.connect(gateway.pool_config.root / "affinity.sqlite3")) as db, db:
            assert db.execute("DELETE FROM windows").rowcount == 1
    limit(gateway, "a")
    assert client.say().work(30) == "finished after 1"
    assert workers(gateway) == [("a", LARGE), ("b", SMALL)]
    until(lambda: rows(gateway)[-1].get("context_window_reduced") == f"{LARGE}-to-{SMALL}")
    gateway.restart()
    # Back at an account with the first window, the conversation gets it again.
    limit(gateway, "a", False)
    limit(gateway, "b")
    assert client.say().work(30) == "finished after 1"
    assert workers(gateway) == [("a", LARGE), ("b", SMALL), ("a", LARGE)]
    until(lambda: len(rows(gateway)) == 6)
    assert "context_window_reduced" not in rows(gateway)[-1]


def test_the_header_names_both_windows(pooled):
    import httpx
    from provider_harness import TOKEN

    gateway = pooled(a=LARGE, b=SMALL)
    client = begun(gateway)
    limit(gateway, "a")
    client.say()
    headers = {"Authorization": f"Bearer {TOKEN}", **client.headers}
    reply = httpx.post(gateway.base + "/v1/responses", json=client.body, headers=headers, timeout=30)
    assert reply.status_code == 200
    assert reply.headers["x-dot-bridge-context-window-reduced"] == f"{LARGE}-to-{SMALL}"


def test_an_account_with_the_first_window_goes_first(pooled):
    gateway = pooled(a=LARGE, b=SMALL, c=LARGE)
    client = begun(gateway, others=("b", "c"))
    limit(gateway, "a")
    assert client.say().work(30) == "finished after 1"
    assert workers(gateway) == [("a", LARGE), ("c", LARGE)]


@pytest.mark.parametrize("at", ["a tool call", "a new message"])
def test_a_long_conversation_waits_for_its_account(pooled, at):
    gateway = pooled(a=LARGE, b=SMALL)
    gateway.service.steps = 2
    limit(gateway, "b")
    client = Client(gateway).say()
    client.patience, client.padding = 100, "x" * 900_000
    assert client.take(client.send())
    client.padding = ""
    if at == "a new message":
        assert client.work(60) == "finished after 2"
        client.say()
    else:
        assert client.take(client.send())
    limit(gateway, "b", False)
    limit(gateway, "a")
    turns, answers = len([r for r in gateway.asb.added if not r["test"]]), []
    threading.Thread(target=lambda: answers.append(client.work(100)), daemon=True).start()
    time.sleep(6)
    assert not answers and not client.failures
    assert len([r for r in gateway.asb.added if not r["test"]]) == turns
    limit(gateway, "a", False)
    until(lambda: answers, 60)
    assert answers == ["finished after 2"] and workers(gateway) == [("a", LARGE)]


def test_a_busy_catalog_does_not_end_a_long_wait(pooled, monkeypatch):
    """Eleven conversations waited for hours. At the moment of the move the list of models can be slow."""
    from dot_bridge.errors import BridgeError

    gateway = pooled(a=LARGE, b=LARGE)
    client = begun(gateway)
    limit(gateway, "a")
    limit(gateway, "b")
    answers, asked = [], []
    client.patience = 100
    client.say()
    threading.Thread(target=lambda: answers.append(client.work(90)), daemon=True).start()
    until(lambda: gateway.server.state.limit_waits._waiting, 20)
    catalog = gateway.server.state.catalog
    real = catalog.rows

    def busy(*args, **kwargs):
        if len(asked) < 2:
            asked.append(True)
            raise BridgeError("The model catalog fetch is still running; retry shortly.", code="catalog_busy")
        return real(*args, **kwargs)

    monkeypatch.setattr(catalog, "rows", busy)
    limit(gateway, "b", False)
    until(lambda: answers, 60)
    assert answers == ["finished after 1"] and len(asked) == 2 and not client.failures


def outgrown(gateway, *, others=("b",)):
    """A conversation at account a whose worker is gone. Its history is larger than the small window of a."""
    gateway.service.steps = 4
    client = begun_with(gateway, others, 205_000)
    gateway.stop()
    path = gateway.members[0].profile.codex_home / ".dot_bridge/workers/registry.json"
    data = json.loads(path.read_text())
    for row in data["workers"].values():
        row["status"] = "archived"
    path.write_text(json.dumps(data))
    gateway.start()
    return client


def begun_with(gateway, others, padding):
    for name in others:
        limit(gateway, name)
    client = Client(gateway).say()
    client.patience, client.padding = 60, "x" * padding
    assert client.work(60) == "finished after 4"
    client.padding = ""
    return client


def last_text(gateway):
    return next(
        r["text"] for r in reversed(gateway.asb.added) if not r["test"] and "conversation_transcript" in r["text"]
    )


@pytest.mark.parametrize("room", ["now", "after its limit"])
def test_an_outgrown_history_goes_whole_to_a_member_that_can_hold_it(pooled, room):
    """The new worker got the history without its oldest entries, and the client saw plain success."""
    gateway = pooled(a=SMALL, b=LARGE)
    client = outgrown(gateway)
    answers = []
    if room == "now":
        limit(gateway, "b", False)
    client.patience = 100
    client.say()
    threading.Thread(target=lambda: answers.append(client.work(90)), daemon=True).start()
    if room != "now":
        time.sleep(5)
        assert not answers and not client.failures and len(workers(gateway)) == 1
        limit(gateway, "b", False)
    until(lambda: answers, 80)
    assert answers == ["finished after 4"]
    assert workers(gateway) == [("a", SMALL), ("b", LARGE)]
    text = last_text(gateway)
    assert text.count("x" * 205_000) == 4 and "omitted" not in text
    assert not any(row.get("history_entries_omitted") for row in rows(gateway))


@pytest.mark.parametrize("pool", [True, False])
def test_a_history_that_nobody_can_hold_goes_on_shortened_and_says_so(pooled, pool):
    import httpx
    from provider_harness import TOKEN

    gateway = pooled(a=SMALL, b=SMALL)
    if not pool:
        gateway.stop()
        gateway.config.pop("dot_pool")
        gateway.config["default_context_window"] = 128_000
        gateway.start()
    gateway.service.steps = 4
    client = outgrown(gateway) if pool else begun_with(gateway, (), 205_000)
    if pool:
        limit(gateway, "b", False)
    else:
        gateway.stop()
        for path in gateway.home.rglob("registry.json"):
            data = json.loads(path.read_text())
            for row in data["workers"].values():
                row["status"] = "archived"
            path.write_text(json.dumps(data))
        gateway.start()
    client.say()
    headers = {"Authorization": f"Bearer {TOKEN}", **client.headers}
    reply = httpx.post(gateway.base + "/v1/responses", json=client.body, headers=headers, timeout=30)
    assert reply.status_code == 200
    omitted = int(reply.headers["x-dot-bridge-history-entries-omitted"])
    assert omitted > 0 and f"{omitted} " in last_text(gateway) and "omitted for size" in last_text(gateway)
    until(lambda: rows(gateway)[-1].get("history_entries_omitted") == omitted)
