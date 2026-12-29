# SPDX-License-Identifier: 0BSD
"""Seeded acceptance trials. Each simulated controller collects its previous guest batch on the next visit."""

import math
import random
from collections import defaultdict
from statistics import median

import pytest

from dot_bridge import compute_network as network, compute_network_trials as trials
from dot_bridge.compute_machine import OBSERVE_S

ROUNDS = network.TIMER_REQUESTS // len(network.DEFAULT)
ALL = (1 << ROUNDS) - 1
OFFSETS = tuple(math.ceil(i * 224 / (ROUNDS - 1)) for i in range(ROUNDS))
CASES = {
    "three_percent": (0.03, 1800),
    "one_percent": (0.01, 21600),
    "burst": (2 / 3, 600),
    "shared_outage": (1.0, 1800),
    "fleet_replay": (0.03, 1800),
    "short_pulse": (0.03, 1800),
    "shared_intermittent": (0.03, 21600),
}


def random_mask(rng, probability):
    return sum(1 << i for i in range(ROUNDS) if rng.random() < probability)


def make_look(rng, start, subject, scenario, probability):
    times = [start + delta for delta in OFFSETS]
    masks = {}
    for index, target in enumerate(("a", "b")):
        rate = probability if subject or scenario == "shared_intermittent" else trials.HEALTHY
        if scenario == "shared_outage":
            # One address fails for everybody through a three-minute interval.
            bad = sum(1 << i for i, t in enumerate(times) if 0 <= t < 180 and index == 0)
        elif scenario == "fleet_replay" and subject:
            # Sixty distinct request slots per three-minute look, two addresses per round.
            # Their original order is unknown. Fix the failing slots for phase reproducibility.
            bad = sum(
                1 << i
                for i, t in enumerate(times)
                if t >= 0 and 2 * int(t % 180 // 6) + index in (5, 12, 23)[: (1, 2, 3)[int(t // 180) % 3]]
            )
        elif times[0] >= 0 and scenario not in ("burst", "short_pulse"):
            bad = random_mask(rng, rate)
        else:
            end = {"burst": 180, "short_pulse": 600}.get(scenario, math.inf)
            bad = sum(1 << i for i, t in enumerate(times) if rng.random() < (rate if 0 <= t < end else trials.HEALTHY))
        # Every injected fault is a 503 arriving after five seconds (both failed and slow).
        masks[target] = trials.Masks(ALL, bad, bad)
    return trials.Look(times, 1.05, masks)


def first_alert(rng, machines, scenario, *, whole_fleet=False):
    rate, deadline = CASES[scenario]
    streams = [trials.Series(None, None, 0) for _ in range(machines)]
    collections = defaultdict(list)
    for member in range(machines):
        phase = rng.randrange(OBSERVE_S)
        for start in range(phase - 3 * OBSERVE_S, deadline, OBSERVE_S):
            tick = 30 * math.ceil((start + OBSERVE_S + 1) / 30)
            if tick <= deadline:
                collections[tick].append((member, start))
    for tick, completed in sorted(collections.items()):
        for member, start in completed:
            streams[member].add(make_look(rng, start, member == 0, scenario, rate))
        if tick >= 0:
            for member in range(machines if whole_fleet else 1):
                if trials.evaluate(streams[member], streams[:member] + streams[member + 1 :], tick):
                    return tick
    return None


def run_trials(scenario, machines, count, seed):
    # An early alert in one trial cannot change the random inputs of the next trial.
    times = [t for i in range(count) if (t := first_alert(random.Random(seed + i), machines, scenario)) is not None]
    return (
        len(times),
        median(times) if times else None,
        sorted(times)[math.ceil(0.95 * len(times)) - 1] if times else None,
    )


@pytest.mark.parametrize("machines", [3, 4])
@pytest.mark.parametrize("scenario", ["three_percent", "one_percent", "burst", "shared_outage"])
def test_default_timer_detection_targets(machines, scenario):
    count = 200
    hits, _, _ = run_trials(scenario, machines, count, 385300)
    if scenario == "shared_outage":
        assert hits == 0
    else:
        assert hits >= 0.95 * count


def test_burst_split_across_two_timer_collections():
    # Independent controller phases put the burst across two guest batches.
    assert first_alert(random.Random(825264), 4, "burst") is not None


def test_peer_baseline_starts_with_first_corroborated_failure():
    # An intermittent fleet-wide fault started after a long clean interval.
    # Most successes in the peer baselines precede the first corroborated failure.
    def sample(start, first=(), second=()):
        masks = {}
        for key, slots in (("a", first), ("b", second)):
            bad = sum(1 << slot for slot in slots)
            masks[key] = trials.Masks(ALL, bad, bad)
        return trials.Look([start + round(i * 224 / (ROUNDS - 1)) for i in range(ROUNDS)], 0.55, masks)

    subject = trials.Series(None, None, 0)
    for batch in (
        sample(-673),
        sample(-433, second=(23,)),
        sample(-193, second=(29,)),
        sample(47, (11, 25, 29), (11,)),
    ):
        subject.add(batch)
    peers = []
    for phase in (-523, -639):
        peer = trials.Series(None, None, 0)
        for start in range(phase, 91, 240):
            peer.add(sample(start))
        peers.append(peer)
    assert trials.evaluate(subject, peers, 330) is None


def test_scattered_exceptions_in_one_batch_need_the_sparse_peer_check():
    # One of three equally affected leases returns eight scattered exceptions.
    # The comparison group itself has intermittent failures.
    rng = random.Random(1473854)
    assert first_alert(rng, 3, "shared_intermittent", whole_fleet=True) is None


def test_isolated_peer_error_does_not_hide_a_dense_burst():
    assert first_alert(random.Random(12747357), 3, "burst") is not None
