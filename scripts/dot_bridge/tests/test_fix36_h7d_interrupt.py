# SPDX-License-Identifier: 0BSD
"""0.1.12: a queued interrupt follow-up goes through the same omitted-model refusal guard as spawn and send."""

from test_fix20_g2b import call
from test_fix21_k3 import until
from test_fix32_f5 import ALT
from test_fix36_h7 import refused
from test_fix_f import finish_batch
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_worker_plane import notif

from dot_bridge import dot_limits, model_health


def test_queued_interrupt(dispatcher, tmp_path, monkeypatch):
    d, b, home = refused(dispatcher, tmp_path)
    b.asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft")
    ]
    call(d, "spawn", name="team", prompt="first")
    until(lambda: d.team._activity["team"].prefix.get(("team", "output")) == "draft")
    b.asb.script = respond("replacement")
    saved = d.team._save
    injections = []

    def record(row):
        ev = row.get("submissions", {}).get("2", {}).get("team", {})
        if not injections and ev.get("state") == "dispatching":
            model_health.observe(home, dot_limits.scope(home), ALT, accepted=False)
            injections.append(ALT)
        return saved(row)

    monkeypatch.setattr(d.team, "_save", record)
    receipt = call(d, "send", name="team", message="second", interrupt=True)
    assert receipt["follow_up"] == "queued", receipt
    finish_batch(d, "team", 1)
    finish_batch(d, "team", 2)
    assert injections == [ALT]
    assert len(b.asb.added) == 1
