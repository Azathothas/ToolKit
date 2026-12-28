# SPDX-License-Identifier: 0BSD
"""Migration and recovery across gateway workers."""

import pytest
from test_pool_recovery import Client, h as h
from test_w3_d import picture


@pytest.mark.parametrize("kind", ["pictures", "tool"])
def test_move_refuses_an_indivisible_history(h, kind):
    client = Client(h).say()
    if kind == "pictures":
        client.body["input"] += [dict(role="user", content=[picture()] * 17) for _ in range(2)]
    else:
        client.body["input"] = [
            dict(type="function_call", call_id="final", name="read", arguments="{}"),
            dict(type="function_call_output", call_id="final", output="z" * 5_000_000),
        ]
    client.patience = 30
    h.service.limited.add("a")
    h.service.limited.add("b")
    add = h.asb.add_user_message

    def once(thread, text, **kwargs):
        if not isinstance(text, str):
            text = "".join(p.text for p in text)
        try:
            return add(thread, text, **kwargs)
        finally:
            h.service.limited.clear()

    h.asb.add_user_message = once
    for _ in range(3):
        if client.post() or client.failures[-1][0] in (400, 413):
            break
    assert len(h.where()) == 1, [(len(row["text"]), "older attachment" in row["text"]) for row in h.asb.added]
    assert "does not fit" in client.message, client.failures


@pytest.mark.parametrize("data", [{}, {"values": []}], ids=["no list", "empty list"])
@pytest.mark.parametrize("lasts", ["a moment", "for ever"])
def test_used_thread_needs_a_readable_frontier(h, data, lasts):
    """Nothing goes to a used worker that lists no turn. The client comes through by itself, and never gets a 409."""
    client = Client(h).say()
    client.patience = 20
    assert client.work() == "finished after 1"
    h.restart()
    [first] = {row["thread"] for row in h.asb.added}
    listing, reads = h.asb.list_turns, []

    def unlisted(thread, **kwargs):
        if thread != first:
            return listing(thread, **kwargs)
        reads.append(len(h.asb.added))
        return listing(thread, **kwargs) if lasts == "a moment" and len(reads) > 2 else {"data": data}

    h.asb.list_turns = unlisted
    assert client.say().work(20) == "finished after 1"
    assert set(reads) == {1} or lasts == "a moment"  # Each read of the first worker came before a new turn.
    assert not client.failures and max(client.ran.count(step) for step in client.ran) == 1
    threads = [row["thread"] for row in h.asb.added]
    if lasts == "a moment":
        assert threads == [first] * 2
    else:
        assert len(threads) == 2 and threads[1] != first
        text = h.asb.added[1]["text"]
        assert "go on task-1-1" in text and "result of task-1-1 step 0" in text and "omitted" not in text


def test_later_page_must_not_omit_the_list():
    from types import SimpleNamespace
    from dot_bridge import replay
    from dot_bridge.errors import BridgeError

    client = SimpleNamespace(list_turns=lambda *args, **kwargs: {"data": {}})
    with pytest.raises(BridgeError):
        replay._page(client, "thread", 100, "second")


def test_archived_worker_replacement_preserves_all_results(h):
    import json
    from test_pool_recovery import long_conversation, whole

    client = long_conversation(h)
    h.stop()
    home = next(m.profile.codex_home for m in h.members if m.profile.name == h.where()[0])
    path = home / ".dot_bridge/workers/registry.json"
    data = json.loads(path.read_text())
    for row in data["workers"].values():
        row["status"] = "archived"
    path.write_text(json.dumps(data))
    h.start()
    assert client.say().work() == "finished after 4"
    assert len(h.asb.forks) == 2
    assert whole(h)


@pytest.mark.parametrize("empty", [True, False])
def test_legacy_rebuild_waits_for_the_catalog(h, monkeypatch, empty):
    import json
    import time
    from test_pool_recovery import lost
    from dot_bridge.errors import BridgeError

    client = lost(h, Client(h).say())
    h.stop()
    home = next(m.profile.codex_home for m in h.members if m.profile.name == h.where()[0])
    path = home / ".dot_bridge/workers/registry.json"
    data = json.loads(path.read_text())
    for row in data["workers"].values():
        row["requested"].pop("context_window")
    path.write_text(json.dumps(data))
    h.start()

    checked = []

    def down(*args, **kwargs):
        checked.append(True)
        if empty:
            return [], "none"
        raise BridgeError("offline", code="catalog_busy")

    with monkeypatch.context() as patch:
        patch.setattr(h.server.state.catalog, "rows", down)
        end = time.monotonic() + 15
        while not checked and time.monotonic() < end:
            client.post()
            time.sleep(0.2)
        assert checked
        assert len(h.asb.forks) == 1
    assert client.work(25) == "finished after 1"
    assert len(h.asb.forks) == 2


def test_tool_result_can_omit_the_initial_window(tmp_path, monkeypatch):
    from test_pool_recovery import Gateway

    gateway = Gateway(tmp_path, monkeypatch)
    try:
        client = Client(gateway).say()
        client.body["context_window"] = 128000
        assert client.take(client.send())
        gateway.restart()
        del client.body["context_window"]
        assert client.work() == "finished after 1"
        assert len(gateway.asb.forks) == 1
        assert len(gateway.service.taken) == 1
        assert gateway.asb.forks[0]["config"]["model_context_window"] == 128000
    finally:
        gateway.stop()


@pytest.mark.parametrize("reason", ["model", "revision"])
def test_rerouting_a_conversation_never_trims_it(h, monkeypatch, reason):
    from dataclasses import replace
    from test_pool_recovery import long_conversation, whole
    from dot_bridge import model_health

    client = long_conversation(h)
    first = h.where()[0]
    home = next(m.profile.codex_home for m in h.members if m.profile.name == first)
    if reason == "model":
        monkeypatch.setattr(
            model_health, "refused_models", lambda directory: {client.body["model"]} if directory == home else set()
        )
    else:
        h.stop()
        h.pool_config = replace(
            h.pool_config, revision="next", members=tuple(m for m in h.members if m.profile.name != first)
        )
        h.start()
    assert client.say().work() == "finished after 4"
    assert h.where()[-1] != first
    assert whole(h)
