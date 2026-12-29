# SPDX-License-Identifier: 0BSD
"""A gateway session preparing its next turn is not an idle eviction candidate."""

import threading
from concurrent.futures import ThreadPoolExecutor

from provider_harness import Harness

from dot_bridge import replay


def test_no_eviction_between_acquire_and_dispatch(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    preparing, resume = threading.Event(), threading.Event()
    recent = replay.recent_turns

    def pause(session, **options):
        if not preparing.is_set():
            preparing.set()
            assert resume.wait(10)
        return recent(session, **options)

    def ask(name):
        return h.post(
            "/v1/responses",
            {"model": "gpt-6.3-astra", "input": name, "stream": False},
            {"thread-id": name, "x-client-request-id": "request-" + name},
        )

    try:
        assert ask("warm").status_code == 200
        h.pools[0].max_workers = 1
        monkeypatch.setattr(replay, "recent_turns", pause)
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(ask, "first")
            try:
                assert preparing.wait(5)
                second = ask("second")
            finally:
                resume.set()
            reply = first.result()
        assert reply.status_code == 200, reply.text
        assert second.status_code == 429 and second.json()["error"]["code"] == "busy"
        assert ask("second").status_code == 200
        assert [row["text"] for row in h.asb.added] == ["warm", "first", "second"]
    finally:
        h.stop()
