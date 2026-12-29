# SPDX-License-Identifier: 0BSD
"""Accounts of one pool can offer different context windows. A conversation keeps the one that it began with."""

import json
import sqlite3
import threading
import time
from contextlib import closing

import httpx
import pytest
from provider_harness import TOKEN
from test_fix24_turns import PATHS
from test_fix24_turns import request as provider_request
from test_limit_wait import until
from test_pool_recovery import Client, Gateway, user

from dot_bridge import dot_limits
from dot_bridge.errors import AuthError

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


def shut(gateway, name):
    """The time of the limit is over, nobody has tested the account, and the operator has closed it."""
    home = next(m.profile.codex_home for m in gateway.members if m.profile.name == name)
    at = time.time() - 700
    row = dict(at=at, first=at, count=1, source="worker", seen=[])
    dot_limits._update(home, dot_limits.WORKER, dot_limits.scope(home), lambda _: row)
    gateway.server.state.shares.set("account", name, 0, None)


def compact(client, text="Summary of the work so far."):
    """The client replaces its whole history. An open call is not in it any more."""
    # Its instructions, its tools and its environment stay at the beginning.
    start = Client(client.h, client.number).body["input"]
    client.body["input"] = [*start, user(text), user(f"go on task-{client.number}-{client.turn}")]
    return client


@pytest.mark.parametrize("closed", [False, True], ids=["limited", "closed and due"])
@pytest.mark.parametrize(
    "when", ["at once", "after an answer", "twice", "with an open call", "twice, with an open call"]
)
def test_a_compacted_conversation_leaves_its_account(pooled, when, closed):
    """After the first compaction of its client a conversation stayed at its account for ever, also at a limit."""
    gateway = pooled(a=LARGE, b=LARGE)
    limit(gateway, "b")
    client = Client(gateway).say("old words")
    client.patience = 60
    if "open call" in when:
        assert client.take(client.send())
        compact(client, "First summary." if "twice" in when else "Last summary.")
        if "twice" in when:
            client.turn += 1  # The service counts the calls of each task.
            compact(client)
            client.turn_id(f"turn-{client.turn}")
            assert client.take(client.send())
            compact(client, "Last summary.")
    else:
        assert client.work(60) == "finished after 1"
        client.turn += 1
        client.turn_id(f"turn-{client.turn}")
        compact(client, "First summary." if when == "twice" else "Last summary.")
        if when != "at once":
            assert client.work(60) == "finished after 1"
        if when == "twice":
            client.turn += 1
            client.turn_id(f"turn-{client.turn}")
            compact(client, "Last summary.")
        elif when == "after an answer":
            client.say()
    limit(gateway, "b", False)
    shut(gateway, "a") if closed else limit(gateway, "a")
    client.patience = 20
    asked = len(gateway.asb.added)
    client.ran.clear()
    assert client.work(20) == "finished after 1"
    new = [row for row in gateway.asb.added[asked:] if not row["test"]]
    assert {gateway.service.owner[row["thread"]] for row in new} == {"b"} and len({row["thread"] for row in new}) == 1
    # The new worker got what the client sent, once, and nothing of the history before it.
    told = "".join(row["text"] for row in new)
    assert told.count("Last summary.") == 1 and "old words" not in told and "First summary." not in told
    assert len(client.ran) == len(set(client.ran)) == 1
    # From now on it is an ordinary conversation again, and it can also go back.
    limit(gateway, "b")
    if closed:
        gateway.server.state.shares.remove("account", "a")
    limit(gateway, "a", False)
    assert client.say().work(20) == "finished after 1"
    assert workers(gateway)[-1][0] == "a"


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("copy", ["comes late", "waited here"])
def test_an_old_request_does_not_end_the_newer_open_call(pooled, named, copy):
    """An old request looks like a rewritten history: the present one is not its beginning."""
    gateway = pooled(a=LARGE, b=LARGE)
    limit(gateway, "b")
    gateway.service.steps = 3
    client = Client(gateway)
    client.patience = 60
    if not named:
        for name in ("x-codex-turn-id", "turn-id"):
            client.headers.pop(name, None)
        client.turn_id = lambda name: None
    client.say()
    late = dict(client.body), dict(client.headers)
    copy_, sent = Client(gateway), []
    copy_.patience = 6
    if copy == "waited here":
        # It never got an answer, so no receipt knows it. The client sent a changed one after it.
        late[0]["input"] = [user("another beginning"), *late[0]["input"]]
        limit(gateway, "a")
        copy_.patience = 30
        threading.Thread(target=lambda: sent.append(copy_.post(*late)), daemon=True).start()
        until(lambda: gateway.server.state.limit_waits.snapshot(), 10)
        gateway.server.state.limit_waits._waiting[0].not_before = time.monotonic() + 12
        limit(gateway, "a", False)
    for _ in range(2):
        assert client.take(client.send())
    limit(gateway, "b", False)
    limit(gateway, "a")
    before, turns = list(gateway.asb.interrupts), len([r for r in gateway.asb.added if not r["test"]])
    if copy == "comes late":
        copy_.post(*late)
    else:
        time.sleep(15)
    assert gateway.asb.interrupts == before and len([r for r in gateway.asb.added if not r["test"]]) == turns
    assert client.work(60) == "finished after 3"
    assert len(client.ran) == len(set(client.ran)) == 3


def test_two_clients_of_one_conversation_do_not_lose_work(pooled):
    """The same thread is open twice. The one asks while the other one runs a command, and the account is full."""
    gateway = pooled(a=LARGE, b=LARGE)
    limit(gateway, "b")
    one, two = Client(gateway).say(), Client(gateway)
    one.patience = two.patience = 60
    assert one.take(one.send())
    limit(gateway, "b", False)
    limit(gateway, "a")
    two.turn = 1
    assert two.say("a fork").work(60) == "finished after 1"
    assert one.work(60) == "finished after 1"
    for client in (one, two):
        assert len(client.ran) == len(set(client.ran)) == 1
    [left] = [
        r for r in map(json.loads, gateway.log_path.read_text().splitlines()) if r.get("event") == "open_call_left"
    ]
    assert left["conv"] and left["pool_index"] == 0


def test_a_compaction_during_the_wait_for_an_account(pooled):
    """The tool result waited for an account. Its client left, shortened its history and asked again."""
    gateway = pooled(a=LARGE, b=LARGE)
    limit(gateway, "b")
    client = Client(gateway).say("old words")
    client.patience = 60
    assert client.take(client.send())
    limit(gateway, "a")
    client.patience = 3
    assert client.post() is None
    compact(client, "Last summary.").patience = 60
    answers = []
    threading.Thread(target=lambda: answers.append(client.work(60)), daemon=True).start()
    time.sleep(2)
    assert not answers
    asked = len(gateway.asb.added)
    limit(gateway, "b", False)
    until(lambda: answers, 40)
    told = "".join(row["text"] for row in gateway.asb.added[asked:] if not row["test"])
    assert answers == ["finished after 1"] and told.count("Last summary.") == 1 and "old words" not in told


@pytest.mark.parametrize("call", [False, True], ids=["after an answer", "with an open call"])
def test_the_compaction_itself_at_a_full_account(pooled, call):
    """The account is full when the client asks for the summary. The new history then stays where the summary came from."""
    gateway = pooled(a=LARGE, b=LARGE)
    limit(gateway, "b")
    client = Client(gateway).say("old words")
    client.patience = 30
    assert client.take(client.send()) if call else client.work(60) == "finished after 1"
    limit(gateway, "b", False)
    limit(gateway, "a")
    history = client.body["input"]
    client.body["input"] = [*history, user("Write a summary of this conversation.")]
    assert client.work(30).startswith("finished")
    assert workers(gateway)[-1][0] == "b"
    client.turn += 1
    client.turn_id(f"turn-{client.turn}")
    compact(client, "Last summary.")
    assert client.work(30) == "finished after 1" and client.say().work(30) == "finished after 1"
    assert [name for name, _ in workers(gateway)][:2] == ["a", "b"] and "a" not in dict(workers(gateway)[1:])
    assert len(client.ran) == len(set(client.ran))


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("sends", ["whole", "a new beginning", "only the new message", "no answers"])
def test_a_move_never_loses_what_the_own_account_would_keep(pooled, path, sends):
    """The client sent its messages without the answer. The new worker did not know it, and the client saw success."""
    gateway = pooled(a=LARGE, b=LARGE)
    gateway.service.steps = 0
    limit(gateway, "b")
    body = provider_request(path, True)
    key = "input" if "input" in body else "messages"
    first = dict(role="user", content="The secret word is KIWI. task-1-1")
    answer = dict(role="assistant", content="finished after 0")
    last = dict(role="user", content="And now? task-1-2")
    items = {
        "whole": [first, answer, last],
        "a new beginning": [dict(role="user", content="Summary: the word is KIWI."), last],
        "only the new message": [last],
        "no answers": [first, last],
    }[sends]

    def post(conversation, turn, items, seconds=60):
        headers = {"Authorization": f"Bearer {TOKEN}", "anthropic-version": "2023-06-01"}
        headers |= {"thread-id": conversation, "turn-id": turn}
        end = time.monotonic() + seconds
        with httpx.stream(
            "POST", gateway.base + path, json=body | {key: items}, headers=headers, timeout=seconds
        ) as reply:
            for _ in reply.iter_lines():
                if time.monotonic() > end:
                    return None  # It is held. The gateway sends signs of life meanwhile.
            return reply.status_code

    def sent():
        return [
            (gateway.service.owner[r["thread"]], r["thread"], r["text"]) for r in gateway.asb.added if not r["test"]
        ]

    # What the own account does while it is open.
    assert post("open", "one", [first]) == post("open", "two", items) == 200
    (_, old, _), (owner, thread, told) = sent()
    assert owner == "a"
    remembers = thread == old
    assert remembers is (sends in ("whole", "no answers"))
    # The same conversation once more, and now the account is full at the second message.
    assert post("full", "one", [first]) == 200
    limit(gateway, "b", False)
    limit(gateway, "a")
    if sends == "no answers":
        assert post("full", "two", items, 5) is None and len(sent()) == 3
        limit(gateway, "a", False)
        assert post("full", "two", items) == 200
        assert sent()[-1][:2] == sent()[2][:2]
        return
    assert post("full", "two", items, 30) == 200
    owner, thread, moved = sent()[-1]
    assert owner == "b" and thread != sent()[2][1]
    if sends == "whole":
        assert "KIWI" in moved and "finished after 0" in moved and "And now?" in moved
    else:
        # The new worker knows as much as a new one of its own account, and neither knows the old beginning.
        for text in (moved, told):
            assert all(item["content"] in text for item in items) and "The secret word" not in text


@pytest.mark.parametrize("sends", ["the result of an open call", "a new beginning", "the whole history"])
def test_an_account_without_a_sign_in_is_named(pooled, sends):
    """The client got "no compatible worker, retry shortly" until its tries were over, and nobody knew the reason."""
    gateway = pooled(a=LARGE, b=LARGE)
    limit(gateway, "b")
    client = Client(gateway).say()
    client.patience = 30
    if "result" in sends:
        assert client.take(client.send())
    else:
        assert client.work(30) == "finished after 1"
        if "whole" in sends:
            client.say()
        else:
            client.turn += 1
            client.turn_id(f"turn-{client.turn}")
            compact(client)
    limit(gateway, "b", False)
    member = next(m for m in gateway.members if m.profile.name == "a")
    auth = gateway.dispatcher._get_clients(member.profile).backend.auth
    login = member.profile.codex_home / "auth.json"
    saved = login.read_bytes()
    login.unlink()
    auth.read.side_effect = AuthError("signed out")
    asked = len(gateway.asb.added)
    if "whole" in sends:
        assert client.work(30) == "finished after 1" and workers(gateway)[-1][0] == "b"
        return
    assert client.post() is None
    assert client.failures[-1] == (503, "pool_unavailable", "60") and "sign in again" in client.message
    assert len(gateway.asb.added) == asked and not gateway.asb.interrupts
    assert rows(gateway)[-1]["reason"] == "owner_signed_out"
    # Somebody signed in again. The conversation goes on where it was, and the result arrives once.
    login.write_bytes(saved)
    auth.read.side_effect = None
    assert client.work(30) == "finished after 1"
    assert {name for name, _ in workers(gateway)} == {"a"} and len(client.ran) == len(set(client.ran))


def test_tool_result_keeps_context_that_the_client_previously_omitted(pooled):
    gateway = pooled(a=LARGE, b=LARGE)
    gateway.service.steps = 0
    limit(gateway, "b")
    client = Client(gateway).say()
    # Do not append the answer. The worker can continue because this client
    # sends every user message, including the first one.
    assert client.post()["output_text"] == "finished after 0"
    gateway.service.steps = 1
    assert client.take(client.say().post())
    assert len({r["thread"] for r in gateway.asb.added}) == 1

    limit(gateway, "b", False)
    limit(gateway, "a")
    client.headers["X-Dot-Bridge-Limit-Wait"] = "0"
    assert client.post() is None
    assert client.failures[-1][0] in (400, 429, 503)
    assert not gateway.asb.interrupts
    limit(gateway, "a", False)
    assert client.post()["output_text"] == "finished after 1"
    assert len({r["thread"] for r in gateway.asb.added}) == 1
    assert len(gateway.service.taken) == 1


@pytest.mark.parametrize("saved_window", [True, False], ids=["current", "older-record"])
def test_sign_in_step_for_the_second_member_preserves_its_result(pooled, saved_window):
    gateway = pooled(a=LARGE, b=LARGE)
    limit(gateway, "a")
    client = Client(gateway).say()
    assert client.take(client.post())
    limit(gateway, "a", False)
    if not saved_window:
        with closing(sqlite3.connect(gateway.pool_config.root / "affinity.sqlite3")) as db, db:
            assert db.execute("DELETE FROM windows").rowcount == 1
    member = gateway.members[1]
    auth = gateway.dispatcher._get_clients(member.profile).backend.auth
    login = member.profile.codex_home / "auth.json"
    saved = login.read_bytes()
    login.unlink()
    auth.read.side_effect = AuthError("signed out")
    client.headers["X-Dot-Bridge-Limit-Wait"] = "0"
    assert client.post() is None
    assert client.failures[-1] == (503, "pool_unavailable", "60")
    assert "member 2" in client.message and "dot_bridge --profile PROFILE doctor --local-only" in client.message
    assert not gateway.asb.interrupts and not gateway.service.taken
    assert Client(gateway, 2).say().work() == "finished after 1"
    login.write_bytes(saved)
    auth.read.side_effect = None
    assert client.post()["output_text"] == "finished after 1"
    assert len([result for _, result in gateway.service.taken if "task-1-1" in result]) == 1


def test_an_old_idle_conversation_leaves_an_account_without_a_sign_in(pooled):
    gateway = pooled(a=LARGE, b=LARGE)
    client = begun(gateway)
    with closing(sqlite3.connect(gateway.pool_config.root / "affinity.sqlite3")) as db, db:
        assert db.execute("DELETE FROM windows").rowcount == 1
    member = gateway.members[0]
    gateway.dispatcher._get_clients(member.profile).backend.auth.read.side_effect = AuthError("signed out")
    (member.profile.codex_home / "auth.json").unlink()
    assert client.say().work(30) == "finished after 1"
    assert [name for name, _ in workers(gateway)] == ["a", "b"]
