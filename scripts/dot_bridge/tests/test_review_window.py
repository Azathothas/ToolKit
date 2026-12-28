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


def test_used_thread_needs_a_readable_frontier(h):
    client = Client(h).say()
    assert client.work() == "finished after 1"
    h.restart()
    h.asb.list_turns = lambda *args, **kwargs: {"data": {}}
    client.say().post()
    assert len(h.asb.added) == 1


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
