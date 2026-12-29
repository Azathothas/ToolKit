# SPDX-License-Identifier: 0BSD
"""Bounded timer observations and a sequential comparison with contemporaneous controls."""

import base64
import math
from bisect import bisect_left, bisect_right
from typing import NamedTuple

from . import compute_network as network

HORIZON = 6 * 3600
BRACKET_S = 24
STALE_S = 3 * 240
# The one-sided 95% upper bound from zero failures in 2,700 healthy requests.
HEALTHY = -math.expm1(math.log(0.05) / 2700)
ALTERNATIVE = 0.02
BAD_WEIGHT = math.log(ALTERNATIVE / HEALTHY)
GOOD_WEIGHT = math.log((1 - ALTERNATIVE) / (1 - HEALTHY))
THRESHOLD = 9.5


class Masks(NamedTuple):
    """A bit per request round, so a shared outage costs the same space as an idle afternoon."""

    asked: int
    failed: int
    slow: int

    @property
    def bad(self):
        return self.failed | self.slow


class Look(NamedTuple):
    times: list
    error: float
    masks: dict


def remember(member, rows, boot, now):
    """One guest batch per visit. Keep hour buckets and at most six hours of comparisons."""
    rows = sorted(
        (
            r
            for r in rows
            if not r.get("busy")
            and r.get("timing_error_s", 0) <= BRACKET_S
            and now - HORIZON < r["at"] <= now
            and r["at"] >= network.settled_after(member)
        ),
        key=lambda r: r["at"],
    )
    if not rows:
        return
    start = rows[0]["at"]
    if rows[-1]["at"] - start > 240 or len(rows) > network.TIMER_REQUESTS:
        return
    targets = sorted({target for r in rows for target in r["targets"]})
    masks = {k: [0, 0, 0] for k in targets}
    for i, r in enumerate(rows):
        bit = 1 << i
        for target, (code, ms) in r["targets"].items():
            m = masks[target]
            m[0] |= bit
            if network.failed(code):
                m[1] |= bit
            if ms >= network.SLOW_MS:
                m[2] |= bit
    prior = member.get("network_trials") or {}
    hours = {}
    if prior.get("boot") == boot and prior.get("targets") == targets:
        hours = {h: looks for h, looks in prior["hours"].items() if int(h) >= (now - HORIZON) // 3600}
    key = str(int(start // 3600))
    offsets = base64.b64encode(bytes(round(r["at"] - start) for r in rows)).decode("ascii")
    error = max(r.get("timing_error_s", 0) for r in rows)
    entry = [start, offsets, round(error, 3), list(masks.values())]
    hours[key] = sorted([*hours.get(key, []), entry], key=lambda v: v[0])[-16:]
    member["network_trials"] = dict(boot=boot, targets=targets, hours=hours)


class Witness:
    """Intervals bracketed by samples on one endpoint from one other lease."""

    def __init__(self):
        self.starts = []
        self.ends = []
        self.bad = []
        self.previous = None

    def add(self, stamp, bad, error):
        if self.previous:
            before, was_bad, margin = self.previous
            affected = was_bad or bad
            if 0 < stamp - before <= BRACKET_S:
                if self.ends and self.ends[-1] == before - margin and self.bad[-1] == affected:
                    self.ends[-1] = stamp - error
                else:
                    self.starts.append(before)
                    self.ends.append(stamp - error)
                    self.bad.append(affected)
        self.previous = stamp, bad, error

    def vote(self, stamp, error):
        i = bisect_right(self.starts, stamp - error) - 1
        if i >= 0 and stamp <= self.ends[i]:
            return self.bad[i]
        return None


class Series:
    def __init__(self, book, boot, now):
        self.looks = []
        self.witnesses = {}
        self.centers = []
        if not book or not boot or book.get("boot") != boot:
            return
        for hour in sorted(book["hours"], key=int):
            for start, encoded, error, values in book["hours"][hour]:
                times = [start + n for n in base64.b64decode(encoded)]
                if times and now - HORIZON < times[-1] <= now + 0.5:
                    masks = {k: Masks(*v) for k, v in zip(book["targets"], values, strict=True)}
                    if len(times) <= network.TIMER_REQUESTS and all(
                        type(bits) is int and 0 <= bits < 1 << len(times) for m in masks.values() for bits in m
                    ):
                        self.add(Look(times, error + 0.5, masks))

    def add(self, look):
        self.looks.append(look)
        self.centers.append((look.times[0] + look.times[-1]) / 2)
        for k, m in look.masks.items():
            if k not in self.witnesses:
                self.witnesses[k] = Witness()
            witness = self.witnesses[k]
            bad = m.bad
            for i, t in enumerate(look.times):
                if m.asked & (1 << i):
                    witness.add(t, bool(bad & (1 << i)), look.error)

    def nearest(self, look):
        center = (look.times[0] + look.times[-1]) / 2
        i = bisect_left(self.centers, center)
        nearest = min(
            self.looks[max(i - 1, 0) : i + 1], key=lambda v: abs((v.times[0] + v.times[-1]) / 2 - center), default=None
        )
        if nearest and max(look.times[0], nearest.times[0]) <= min(look.times[-1], nearest.times[-1]):
            return nearest
        return None


def supported(witnesses, times, error, bad):
    confirmed = 0
    while bad:
        bit = bad & -bad
        bad -= bit
        t = times[bit.bit_length() - 1]
        votes = [v for w in witnesses if (v := w.vote(t, error)) is not None]
        if votes and not network.outage(sum(votes), len(votes)) and not all(votes):
            confirmed |= bit
    return confirmed


class Evidence:
    def __init__(self):
        self.score = 0.0
        self.last = None
        self.targets = set()
        self.asked = self.failed = self.slow = self.bad = 0
        self.since = None

    def observe(self, look, peers):
        nearby = [(p, v) for p in peers if (v := p.nearest(look)) is not None]
        if peers and not nearby:
            return
        asked = failed = slow = bad = 0
        touched = set()
        for k, m in look.masks.items():
            confirmed = m.bad
            if peers and confirmed:
                controls = [v.masks[k] for _, v in nearby if k in v.masks]
                peer_bad = sum(v.bad.bit_count() for v in controls)
                peer_asked = sum(v.asked.bit_count() for v in controls)
                # An endpoint similarly degraded on other leases is inconclusive.
                if not peer_asked or peer_bad * m.asked.bit_count() * 2 >= confirmed.bit_count() * peer_asked:
                    continue
                witnesses = [p.witnesses[k] for p in peers if k in p.witnesses]
                confirmed = supported(witnesses, look.times, look.error, confirmed)
            elif not peers:
                if len(look.masks) < 2:
                    continue
                healthy_other = 0
                for other, v in look.masks.items():
                    if other != k:
                        healthy_other |= v.asked & ~v.bad
                confirmed &= healthy_other
            asked += m.asked.bit_count()
            failed += (m.failed & confirmed).bit_count()
            slow += (m.slow & confirmed).bit_count()
            bad += confirmed.bit_count()
            if confirmed:
                touched.add(k)
        if not asked:
            return
        if self.last is None or look.times[0] - self.last > STALE_S:
            self.score = 0
        if self.score == 0:
            self.since = look.times[0]
            self.asked = self.failed = self.slow = self.bad = 0
            self.targets.clear()
        self.score = max(0.0, min(2 * THRESHOLD, self.score + bad * BAD_WEIGHT + (asked - bad) * GOOD_WEIGHT))
        self.last = look.times[-1]
        self.asked += asked
        self.failed += failed
        self.slow += slow
        self.bad += bad
        self.targets.update(touched)

    def fault(self, peers, now):
        if (
            self.score < THRESHOLD
            or self.last is None
            or now - self.last >= STALE_S
            or not peers
            and len(self.targets) < 2
        ):
            return None
        return dict(
            since=self.since,
            until=self.last + STALE_S,
            window_s=HORIZON,
            asked=self.asked,
            failed=self.failed,
            slow=self.slow,
            affected=self.bad,
            witness="peers" if peers else "addresses",
        )


def evaluate(subject, peers, now):
    if not subject.looks or now - subject.looks[-1].times[-1] >= STALE_S:
        return None
    evidence = Evidence()
    for look in subject.looks:
        evidence.observe(look, peers)
    return evidence.fault(peers, now)
