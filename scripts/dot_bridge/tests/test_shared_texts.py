# SPDX-License-Identifier: 0BSD
"""Conversations of one client have the same long instructions. A gateway keeps them once."""

import gc
import threading

from provider_harness import Harness


def test_conversations_share_their_instructions(tmp_path):
    gateway = Harness(tmp_path)
    text = "Keep to the rules of this project. " * 2000
    try:
        for n in range(4):
            body = dict(model="gpt-6.3-astra", input=f"question {n}", instructions=text)
            assert gateway.post("/v1/responses", body, {"thread-id": f"conversation-{n}"}).status_code == 200
        state = gateway.server.bridge.state(gateway.dispatcher.profile_ctx, gateway.bundle)
        expired = state.store.known()[0]
        clock = state.store.clock
        # The gateway can still save the last conversation in its own thread. Only this save may get the old time.
        me = threading.get_ident()
        state.store.clock = lambda: 1 if threading.get_ident() == me else clock()
        state.store.save(expired, required=True)
        state.store.clock = clock
        assert gateway.server.bridge.sweep_all() == 1
        assert len(state.store.known()) == 3
        assert gateway.post("/v1/responses", body, {"thread-id": "conversation-3"}).status_code == 200
        gc.collect()
        held = {
            id(value)
            for thing in gc.get_objects()
            if str(type(thing).__module__).startswith("dot_bridge.") and hasattr(thing, "__dict__")
            for value in vars(thing).values()
            if type(value) is str and text.strip() in value
        }
    finally:
        gateway.stop()
    # One for the workers, which add an introduction, one for the conversations, and the last request.
    assert 1 <= len(held) <= 3
