# SPDX-License-Identifier: 0BSD
"""Explicit acceptance experiment for a pool recovering from an all-account limit."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from test_w3_f import ANSWER, base, configure, request, run  # noqa: F401

from dot_bridge import codex_limits, dot_limits
from dot_bridge.errors import BridgeError
from dot_bridge.gateway_share import CODEX, Shares
from dot_bridge.limit_wait import LimitWaits, Wait
from dot_bridge.pool import DotPool
from dot_bridge.profiles import ProfileInfo

OPENINGS = (0, 2, 5, 9)
TURNS = (*OPENINGS, 11)
PEERS = range(12)


@pytest.fixture(params=[dot_limits, codex_limits], ids=["dot", "capped"])
def installed(request, base, tmp_path, monkeypatch):  # noqa: F811
    limits = request.param
    profiles = tuple(ProfileInfo(str(n), tmp_path / str(n)) for n in range(4))
    for profile in profiles:
        profile.codex_home.mkdir()
    config = configure(replace(base, discovered=profiles), members=[p.name for p in profiles])
    pool = DotPool(config, limits=limits, prefer_expiring_windows=limits is dot_limits)
    now = [-1]
    shares = Shares(tmp_path)
    shares.set(*CODEX, len(PEERS), None)

    def evidence(home):
        opens = OPENINGS[int(home.name)]
        if now[0] >= opens:
            return dict(state="unknown", count=0)
        until = datetime.fromtimestamp(2_000_000_000 + 60 * opens, UTC).isoformat()
        return dict(state="refused", count=1, retry_after=until)

    monkeypatch.setattr(limits, "health", evidence)
    monkeypatch.setattr(limits, "member_evidence", evidence)

    def admit(member, conversation):
        subject = CODEX if limits is codex_limits else ("account", member.profile.name)
        shares.admit([subject], conversation)

    return pool, limits, now, admit


def batches(installed):
    pool, limits, now, admit = installed
    histories = [request(str(i), text=f"job {i}") for i in PEERS]
    homes = {m.profile.codex_home: m.profile for m in pool.config.members} if limits is dot_limits else {}
    queue = LimitWaits(3600, None)
    queue._thread = True  # The experiment calls one scheduler step per release event.
    waiters = []
    for req in histories:
        with pytest.raises(BridgeError) as refused:
            run(pool, req, admit_member=admit)
        assert refused.value.code == limits.WORKER
        wait = Wait(homes.values(), 3600)
        queue.join(wait)
        waiters.append(wait)

    for minute in TURNS:
        now[0] = minute
        owners = []
        for i, req in enumerate(histories):
            if minute == 0:
                assert queue._step(homes) and waiters[i].go.is_set()
            turn = run(pool, req, response=f"r-{i}-{minute}", admit_member=admit)
            owners.append(int(turn.member.profile.name))
            req.items = [*req.items, ANSWER, {"type": "message", "role": "user", "content": f"continue {minute}"}]
        yield minute, owners


def test_reopened_accounts_take_waited_work(installed):
    rows = {minute: [owners.count(n) for n in range(4)] for minute, owners in batches(installed)}
    print(rows)
    assert rows[0] == [12, 0, 0, 0]
    assert all(rows[11]), rows
