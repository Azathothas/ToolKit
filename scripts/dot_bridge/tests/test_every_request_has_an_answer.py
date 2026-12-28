# SPDX-License-Identifier: 0BSD
"""A fault inside the gateway is an answer in words, and not a connection that just ends."""

import logging

import pytest
from test_pool_recovery import Client, h  # noqa: F401

from dot_bridge import replay


@pytest.mark.parametrize("stream", [True, False])
def test_a_fault_of_the_gateway_is_an_answer(h, monkeypatch, caplog, stream):  # noqa: F811
    def broken(session):
        raise TypeError("private detail")

    client = Client(h, stream=stream).say()
    with monkeypatch.context() as patch:
        patch.setattr(replay, "recent_turns", broken)
        assert client.post() is None
    assert client.failures == [(500, "internal_error", None)]
    assert "Send the same request again" in client.message and "private" not in client.message
    [row] = [r for r in caplog.records if r.levelno >= logging.ERROR and "request failed" in r.getMessage()]
    assert "TypeError at test_every_request" in row.getMessage() and "private" not in row.getMessage()
    assert client.work(30) == "finished after 1"
