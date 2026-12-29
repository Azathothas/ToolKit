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
from dot_bridge.pool import DotPool, Windows
from dot_bridge.placement import Window, input_tokens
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
    openings = list(OPENINGS)
    shares = Shares(tmp_path)
    shares.set(*CODEX, len(PEERS), None)

    def evidence(home):
        opens = openings[int(home.name)]
        if now[0] >= opens:
            return dict(state="served", count=0)
        until = datetime.fromtimestamp(2_000_000_000 + 60 * opens, UTC).isoformat()
        return dict(state="refused", count=1, retry_after=until)

    monkeypatch.setattr(limits, "health", evidence)
    monkeypatch.setattr(limits, "member_evidence", evidence)

    def admit(member, conversation):
        subject = CODEX if limits is codex_limits else ("account", member.profile.name)
        shares.admit([subject], conversation)

    return pool, limits, now, admit, openings


class Forecast:
    """Counterfactual scheduler. Each active conversation does 100 units of useful work per minute."""

    def __init__(self):
        self.owner = {}
        self.spent = [0] * 4
        self.replayed = 0
        self.moves = 0
        self.minute = 0

    def advance(self, minute):
        for owner in self.owner.values():
            self.spent[owner] += 100 * (minute - self.minute)
        self.minute = minute

    def choose(self, job, eligible, remaining, replay, ends=(float("inf"),) * 4):
        owner = self.owner.get(job)
        if len(eligible) == 1:
            return eligible[0]
        projected = self.spent.copy()
        for account in self.owner.values():
            projected[account] += remaining
        budget = 10_000  # Synthetic soft operating budget for each equal-sized window.

        def priority(n):
            cost = replay if owner is not None and n != owner else 0
            return (projected[n] + remaining + cost > budget, ends[n], projected[n])

        choices = sorted(eligible, key=priority)
        if owner is None:
            return choices[0]
        if projected[owner] <= budget:
            return owner
        for dest in choices:
            if dest == owner:
                continue
            peak = max(projected[owner] - remaining, projected[dest] + remaining + replay)
            if projected[owner] - peak > replay:
                return dest
        return owner

    def accepted(self, job, dest, replay):
        if job in self.owner and self.owner[job] != dest:
            self.moves += 1
            self.replayed += replay
            self.spent[dest] += replay
        self.owner[job] = dest


def batches(installed, forecast, proposed):
    pool, limits, now, admit, openings = installed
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

    # Local observations in units common to the experiment. Only the design arm overrides compatibility.
    pool._observations.read = lambda member, limits, model, client_home: (
        [Window(2_000_000_000, forecast.spent[int(member.profile.name)] / 10_000, 10_000)],
        [100 * (20 - now[0])],
    )
    for minute in TURNS:
        now[0] = minute
        forecast.advance(minute)
        eligible = [n for n, opens in enumerate(openings) if opens <= minute]
        replay = 20 + 100 * minute  # Starting history plus the completed turns.
        owners = []
        for i, req in enumerate(histories):
            if minute == 0:
                assert queue._step(homes) and waiters[i].go.is_set()
            options = dict(
                waited=minute == 0, windows=Windows(lambda a: 872000, lambda m, r: 872000, lambda r, n: True)
            )
            if minute:
                # Replay the exact serialized input charged by the simulation, retaining every earlier prefix.
                req.items[-1]["content"] += "x" * (4 * (replay - input_tokens(req)))
                assert input_tokens(req) == replay
            if proposed and minute in openings:
                # Test-only adapter: use the pool's existing full-history failover to enact the model decision.
                dest = forecast.choose(i, eligible, 100 * (20 - minute), replay)
                options["compatible"] = lambda member, req: int(member.profile.name) == dest
            turn = run(pool, req, response=f"r-{i}-{minute}", admit_member=admit, **options)
            owner = int(turn.member.profile.name)
            forecast.accepted(i, owner, replay)
            owners.append(owner)
            req.items = [*req.items, ANSWER, {"type": "message", "role": "user", "content": f"continue {minute}"}]
        yield minute, owners


@pytest.mark.parametrize("proposed", [False, True], ids=["installed", "design"])
def test_reopened_accounts_take_waited_work(installed, proposed):
    forecast = Forecast()
    rows = {minute: [owners.count(n) for n in range(4)] for minute, owners in batches(installed, forecast, proposed)}
    print(rows, forecast.spent, forecast.replayed, forecast.moves)
    assert rows[0] == [12, 0, 0, 0]
    assert all(rows[11]), rows
    assert sum(forecast.spent) == 12 * 11 * 100 + forecast.replayed
    assert max(forecast.spent) + forecast.replayed < 12 * 11 * 100


@pytest.mark.parametrize("proposed", [False, True], ids=["installed", "design"])
def test_only_one_reopens(installed, proposed):
    *_, openings = installed
    openings[1:] = [60, 60, 60]
    forecast = Forecast()
    for _, owners in batches(installed, forecast, proposed):
        assert owners == [0] * len(PEERS)
    assert forecast.spent == [13_200, 0, 0, 0]
    assert forecast.moves == forecast.replayed == 0


def test_expiry_and_replay_cost():
    forecast = Forecast()
    assert forecast.choose(0, [0, 1], 500, 0, ends=(9, 5)) == 1
    forecast.owner[0] = 0
    forecast.spent[0] = 11_000
    assert forecast.choose(0, [0, 1], 500, 500) == 0
    assert forecast.choose(0, [0, 1], 500, 499) == 1
