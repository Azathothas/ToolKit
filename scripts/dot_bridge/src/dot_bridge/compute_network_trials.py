# SPDX-License-Identifier: 0BSD
"""Bounded timer observations and a sequential comparison with contemporaneous controls."""

import base64
import math
import json
import zlib
from bisect import bisect_left, bisect_right
from typing import NamedTuple

from . import compute_network as network

HORIZON = 6 * 3600
BRACKET_S = 24
STALE_S = 3 * 240
# The one-sided 95% upper bound from zero failures in 2,700 healthy requests.
HEALTHY = -math.expm1(math.log(0.05) / 2700)
ALTERNATIVE = 0.015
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


def read_hour(bucket):
    """Decode a bounded private hour; earlier review builds stored its list directly."""
    if isinstance(bucket, str):
        if len(bucket) > 32768:
            return []
        try:
            unpack = zlib.decompressobj()
            raw = unpack.decompress(base64.b64decode(bucket, validate=True), 16385)
            if not unpack.eof or unpack.unused_data or len(raw) > 16384:
                return []
            bucket = json.loads(raw)
        except (ValueError, zlib.error, RecursionError):
            return []
    return bucket if isinstance(bucket, list) and len(bucket) <= 16 else []


def hour_number(key):
    return int(key) if isinstance(key, str) and key.isascii() and key.isdigit() and len(key) <= 12 else -1


def batch_masks(rows):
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
    return {target: Masks(*bits) for target, bits in masks.items()}


def remember(member, rows, boot, now, *, measurement=False):
    """One guest batch per visit. Keep concurrent manual and timer histories independently."""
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
    budget = network.MEASURE_REQUESTS if measurement else network.TIMER_REQUESTS
    if rows[-1]["at"] - start > 240 or len(rows) > budget:
        return
    masks = batch_masks(rows)
    targets = list(masks)
    field = "network_measurements" if measurement else "network_trials"
    prior = member.get(field) or {}
    hours = {}
    if (
        isinstance(prior, dict)
        and prior.get("boot") == boot
        and prior.get("targets") == targets
        and isinstance(prior.get("hours"), dict)
    ):
        hours = {
            h: looks for h, looks in prior["hours"].items() if (now - HORIZON) // 3600 <= hour_number(h) <= now // 3600
        }
    key = str(int(start // 3600))
    offsets = base64.b64encode(bytes(math.ceil(r["at"] - start) for r in rows)).decode("ascii")
    error = max(r.get("timing_error_s", 0) for r in rows)
    entry = [start, offsets, math.ceil(error * 1000) / 1000, list(masks.values())]
    retained = [
        v
        for v in read_hour(hours.get(key))
        if isinstance(v, list) and len(v) == 4 and type(v[0]) in (int, float) and v[0] != start
    ]
    retained.append(entry)
    retained.sort(key=lambda batch: batch[0])
    packed = json.dumps(retained[-16:], separators=(",", ":")).encode()
    hours[key] = base64.b64encode(zlib.compress(packed, 1)).decode("ascii")
    member[field] = dict(boot=boot, targets=targets, hours=hours)
    return True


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
    def __init__(self, book, boot, now, *, max_rounds=network.TIMER_REQUESTS):
        self.looks = []
        self.witnesses = {}
        self.centers = []
        self.totals = {}
        if not isinstance(book, dict) or not boot or book.get("boot") != boot:
            return
        targets, hours = book.get("targets"), book.get("hours")
        if (
            not isinstance(targets, list)
            or not 1 <= len(targets) <= 4
            or not all(isinstance(k, str) for k in targets)
            or not isinstance(hours, dict)
        ):
            return
        for hour in sorted(hours, key=hour_number):
            if not (now - HORIZON - 240) // 3600 <= hour_number(hour) <= now // 3600:
                continue
            for item in read_hour(hours[hour]):
                try:
                    start, encoded, error, values = item
                    offsets = base64.b64decode(encoded, validate=True)
                    if (
                        not 1 <= len(offsets) <= max_rounds
                        or list(offsets) != sorted(offsets)
                        or not 0 <= error <= BRACKET_S
                    ):
                        continue
                    times = [start + n for n in offsets]
                    if (
                        not now - HORIZON < times[-1] <= now + 1.0
                        or self.looks
                        and times[0] <= self.looks[-1].times[-1]
                    ):
                        continue
                    masks = {k: Masks(*v) for k, v in zip(targets, values, strict=True)}
                    if all(
                        type(bits) is int and 0 <= bits < 1 << len(times) for m in masks.values() for bits in m
                    ) and all(m.bad & ~m.asked == 0 for m in masks.values()):
                        self.add(Look(times, error + 1.0, masks))
                except (ValueError, TypeError, OverflowError):
                    continue  # A damaged optional batch cannot withhold maintenance from other leases.

    def add(self, look):
        self.looks.append(look)
        self.centers.append((look.times[0] + look.times[-1]) / 2)
        for k, m in look.masks.items():
            if k not in self.witnesses:
                self.witnesses[k] = Witness()
            witness = self.witnesses[k]
            totals = self.totals.setdefault(k, [(0, 0)])
            asked, affected = totals[-1]
            bad = m.bad
            totals.append((asked + m.asked.bit_count(), affected + bad.bit_count()))
            for i, t in enumerate(look.times):
                if m.asked & (1 << i):
                    witness.add(t, bool(bad & (1 << i)), look.error)

    def control_counts(self, targets, start, end):
        a, b = bisect_left(self.centers, start), bisect_right(self.centers, end)
        asked = bad = 0
        for target in targets:
            if target in self.totals:
                totals = self.totals[target]
                asked += totals[b][0] - totals[a][0]
                bad += totals[b][1] - totals[a][1]
        return asked, bad

    def elevated(self, target, look):
        """Check recent control rates as well as the current batch. A shared intermittent fault
        need not hit two machines in the very same round."""
        totals = self.totals[target]
        a = bisect_left(self.centers, look.times[0] - 1800)
        b = bisect_right(self.centers, look.times[-1] + 120)
        for length in (2, 4, 8):
            i = max(a, b - length)
            asked = totals[b][0] - totals[i][0]
            bad = totals[b][1] - totals[i][1]
            if bad >= 2 and bad * BAD_WEIGHT + (asked - bad) * GOOD_WEIGHT >= 2.8:
                return True
        return False

    def nearest(self, look):
        center = (look.times[0] + look.times[-1]) / 2
        i = bisect_left(self.centers, center)
        nearest = min(
            self.looks[max(i - 1, 0) : i + 1], key=lambda v: abs((v.times[0] + v.times[-1]) / 2 - center), default=None
        )
        if nearest and max(look.times[0], nearest.times[0]) <= min(look.times[-1], nearest.times[-1]):
            return nearest
        return None


def exceeds_peer_rate(mask, controls):
    peer_bad = sum(v.bad.bit_count() for v in controls)
    peer_asked = sum(v.asked.bit_count() for v in controls)
    return peer_asked and peer_bad * mask.asked.bit_count() * 2 < mask.bad.bit_count() * peer_asked


def independent(look, target, mask, nearby):
    """Whether other batches on this endpoint allow attribution to the subject."""
    controls = [(peer, batch.masks[target]) for peer, batch in nearby if target in batch.masks]
    elevated = sum(p.elevated(target, look) for p, _ in controls)
    affected, asked = mask.bad.bit_count(), mask.asked.bit_count()
    shared = elevated and network.outage(1 + elevated, 1 + len(controls)) and affected < 0.25 * asked
    return not shared and exceeds_peer_rate(mask, [v for _, v in controls])


def shared_intervals(subject, peers, since):
    """Exclude shared endpoint incidents from the day history as well as the sequential verdict."""
    intervals = {}
    for look in subject.looks:
        if look.times[-1] < since:
            continue
        nearby = [(p, batch) for p in peers if (batch := p.nearest(look)) is not None]
        for target, mask in look.masks.items():
            if (
                mask.bad
                and any(target in batch.masks for _, batch in nearby)
                and not independent(look, target, mask, nearby)
            ):
                intervals.setdefault(target, []).append((look.times[0] - look.error, look.times[-1] + look.error))
    return intervals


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
        self.sampled_targets = set()
        self.asked = self.failed = self.slow = self.bad = 0
        self.since = None
        self.bad_looks = 0
        self.burst = False
        self.dense_burst = False
        self.recent_failures = []

    def observe(self, look, peers):
        if not self.score and not any(m.bad for m in look.masks.values()):
            return
        nearby = [(p, v) for p in peers if (v := p.nearest(look)) is not None]
        if peers and not nearby:
            return
        asked = failed = slow = bad = 0
        touched = set()
        times_of_fault = []
        for k, m in look.masks.items():
            confirmed = m.bad
            if peers and confirmed:
                if not independent(look, k, m, nearby):
                    confirmed = 0
                else:
                    witnesses = [p.witnesses[k] for p in peers if k in p.witnesses]
                    confirmed = supported(witnesses, look.times, look.error, confirmed)
            elif not peers:
                if len(look.masks) < 2:
                    continue
                healthy_other = 0
                for other, v in look.masks.items():
                    if other != k:
                        healthy_other |= v.asked & ~v.bad
                confirmed = confirmed & healthy_other if m.asked & ~m.bad else 0
            asked += m.asked.bit_count()
            failed += (m.failed & confirmed).bit_count()
            slow += (m.slow & confirmed).bit_count()
            bad += confirmed.bit_count()
            if confirmed:
                touched.add(k)
                while confirmed:
                    bit = confirmed & -confirmed
                    times_of_fault.append(look.times[bit.bit_length() - 1])
                    confirmed -= bit
        if not asked:
            return
        if self.last is None or look.times[0] - self.last > STALE_S:
            self.score = 0
        if self.score == 0:
            self.since = min(times_of_fault, default=None)
            self.asked = self.failed = self.slow = self.bad = 0
            self.targets.clear()
            self.sampled_targets.clear()
            self.bad_looks = 0
            self.burst = False
            self.dense_burst = False
            self.recent_failures.clear()
        self.score = max(0.0, min(2 * THRESHOLD, self.score + bad * BAD_WEIGHT + (asked - bad) * GOOD_WEIGHT))
        self.last = look.times[-1]
        self.asked += asked
        self.failed += failed
        self.slow += slow
        self.bad += bad
        self.targets.update(touched)
        self.sampled_targets.update(look.masks)
        self.bad_looks += bool(bad)
        # A collection boundary can fall in the middle of a burst. The last seven
        # failures suffice for both density checks, independently of batch size.
        times = self.recent_failures + sorted(times_of_fault)
        self.dense_burst |= any(end - start <= 45 for start, end in zip(times, times[5:]))
        self.burst |= self.dense_burst or any(end - start <= 180 for start, end in zip(times, times[7:]))
        self.recent_failures = times[-7:]

    def fault(self, peers, now):
        if (
            self.score < THRESHOLD
            or self.bad_looks < 3
            and not self.burst
            or self.last is None
            or now - self.last >= STALE_S
            or not peers
            and len(self.targets) < 2
        ):
            return None
        if peers:
            # Sparse failures need evidence that the comparison group itself is healthy.
            # At onset a few successful controls alone cannot rule out a new fleet-wide problem.
            weights = []
            start, end = max(self.since, self.last - 1800), self.last + 120
            if self.burst:
                # Include the overlapping comparison batches even when the first failure
                # fell after their midpoint. Concentrated faults still need healthy peers.
                start = self.last - 360
            # Choose the comparison independently of which subject requests failed. Selecting
            # only its worst endpoint would make a shared sparse fault look machine-specific.
            reference = set()
            for target in self.sampled_targets:
                counts = [peer.control_counts((target,), start, end) for peer in peers]
                if any(n and k < 0.4 * n for n, k in counts):
                    reference.add(target)
            # Six failures in 45 seconds affect roughly half the default probes in
            # that interval. One isolated peer error cannot explain such a burst.
            comparison_rate = 0.25 if self.dense_burst else 0.03
            for peer in peers:
                n, k = peer.control_counts(reference, start, end)
                if n:
                    weights.append(
                        k * math.log(HEALTHY / comparison_rate)
                        + (n - k) * math.log((1 - HEALTHY) / (1 - comparison_rate))
                    )
            positive = [w for w in weights if w > 0]
            if len(positive) * 2 <= len(weights) or (not self.burst and sum(positive) < 9.0):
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


def clean_segment(look, target, start, end, witnesses=()):
    """One endpoint inside a common time interval, allowing for each observation's timing error."""
    left = bisect_right(look.times, start + look.error)
    right = bisect_left(look.times, end - look.error)
    series = Series(None, None, 0)
    if right - left >= 2:
        keep = (1 << (right - left)) - 1
        mask = Masks(*((bits >> left) & keep for bits in look.masks[target]))
        times = look.times[left:right]
        if witnesses:
            confirmed = sum(
                1 << i
                for i, t in enumerate(times)
                if mask.bad & (1 << i) and all(w.vote(t, look.error) is False for w in witnesses)
            )
            mask = Masks(mask.asked, mask.failed & confirmed, mask.slow & confirmed)
        if mask.asked.bit_count() >= 2:
            series.add(Look(times, look.error, {target: mask}))
    return series


def separate_incident(look, peers, now):
    """A common outage later in the same manual look does not invalidate the earlier clean controls, or vice versa."""
    nearby = [(peer, batch) for peer in peers if (batch := peer.nearest(look)) is not None]
    for target, mask in look.masks.items():
        controls = [(peer, batch) for peer, batch in nearby if target in batch.masks]
        masks = [batch.masks[target] for _, batch in controls]
        if len(controls) < 2 or not all(m.bad for m in masks) or not exceeds_peer_rate(mask, masks):
            continue
        # Require the subject and all these peers to have witnessed a common failure on this endpoint.
        if not any(
            mask.bad & (1 << i) and all(peer.witnesses[target].vote(stamp, look.error) is True for peer, _ in controls)
            for i, stamp in enumerate(look.times)
        ):
            continue
        bad = [
            (stamp - batch.error, stamp + batch.error)
            for _, batch in controls
            for i, stamp in enumerate(batch.times)
            if batch.masks[target].bad & (1 << i)
        ]
        batches = [look, *(batch for _, batch in controls)]
        # The controls alone set the cuts. Keep only a common prefix or suffix clear of every peer failure.
        for start, end in (
            (max(b.times[0] for b in batches), min(lo for lo, _ in bad)),
            (max(hi for _, hi in bad), min(b.times[-1] for b in batches)),
        ):
            if start < end:
                rest = [clean_segment(b, target, start, end) for _, b in controls]
                if all(peer.looks for peer in rest):
                    witnesses = [peer.witnesses[target] for peer in rest]
                    subject = clean_segment(look, target, start, end, witnesses)
                    if fault := evaluate(subject, rest, now):
                        return fault
    return None


def evaluate(subject, peers, now, *, measurement=False):
    if not subject.looks or now - subject.looks[-1].times[-1] >= STALE_S:
        return None
    evidence = Evidence()
    for look in subject.looks:
        evidence.observe(look, peers)
    fault = evidence.fault(peers, now)
    if fault is None and measurement:
        return separate_incident(subject.looks[-1], peers, now)
    return fault
