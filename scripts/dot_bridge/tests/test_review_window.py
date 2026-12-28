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
