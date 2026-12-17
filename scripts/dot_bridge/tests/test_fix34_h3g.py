# SPDX-License-Identifier: 0BSD
"""The owner's exact replay of a keyed send returns its original receipt, even while recovery runs."""

from test_fix20_g2b import call
from test_fix22_g3 import snapshot
from test_fix_f import finish_batch, tool, wait_ready
from test_round3_core import dispatcher as dispatcher


def test_owner_replay_while_recovering_returns_original(dispatcher):
    d, _ = dispatcher
    call(d, "spawn", name="job", prompt="work")
    wait_ready(d, ["job"])
    send = dict(name="job", message="next", request_key="followup")
    first = call(d, "send", **send)
    finish_batch(d, "job", 2)
    row = snapshot(d)
    row["recovering"] = True  # The owner restarted and recovery is still running.
    d.team._save(row)

    replay = tool(d, "send", **send)
    assert not replay["isError"], replay["structuredContent"]
    assert replay["structuredContent"]["turn"] == first["turn"]
    assert replay["structuredContent"].get("replayed") is True

    # New work still waits for recovery to finish.
    fresh = tool(d, "send", name="job", message="other", request_key="new")["structuredContent"]
    assert fresh["error_code"] == "recovering"
