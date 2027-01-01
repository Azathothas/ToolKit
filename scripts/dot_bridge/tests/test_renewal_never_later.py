# SPDX-License-Identifier: 0BSD
"""Without a setting, no lease is renewed later than before the lead could be set."""

from itertools import product

from dot_bridge import compute_maintenance
from dot_bridge import compute_lifecycle as life
from dot_bridge.compute_admission import was_admitted

NOW = 100_000.0


def base_renewal_due(row, grant, now, ahead=0):
    """`renewal_due` of 92c0ed714, copied. Do not change it."""
    member = row["compute"]
    if compute_maintenance._in_timer and not ahead and "guest_options" in member and grant == member.get("grant"):
        return False
    if life.another_machine(member) or ("admission" in member and not was_admitted(row)):
        return False
    requested = life.renewal_target(row)
    lead = max(1800, life.checkpoint_margin(row)) if "guest_options" in member else 600
    previous = member.get("renewal", {})
    current = life.service_time(now)
    left = grant - current
    if life.is_kept(row, current):
        requested = max(requested, life.kept_until(row))
        lead = max(lead, 5400)
    if life.quiet_deadline(member) > current:
        requested = max(requested, member["quiet_until"])
        lead = max(lead, 5400)
    lead += ahead
    if ahead and (previous.get("unanswered") or previous.get("reauth_required")):
        return grant < requested and 0 < left <= lead
    if left > 1800 and 0 <= now - previous.get("attempt_at", 0) < 600:
        return False
    since = life.service_time(previous.get("attempt_at", now))
    retry_window = min(60, (grant - since) / 3)
    just_attempted = grant in (previous.get("observed_grant"), previous.get("verified_grant")) and (
        (previous.get("dispatched", True) or previous.get("unanswered"))
        and 0 <= now - previous.get("attempt_at", 0) < retry_window
    )
    return grant < requested and 0 < left <= lead and not just_attempted


EDGES = [600, 1800, 1860, 5400, 5460, 6000, 7200, 10800, 10860, 11400, 12600, 15400, 16200, 18000, 23400]
LEFT = sorted({-5, 0, 1, 61, 30_000, *(edge + step for edge in EDGES for step in (-1, 0, 1))})
CHECKPOINT_S = [None, 10, 899, 900, 901, 2700, 5000, 9000]
AHEAD = [0, 60, 5400, 7000]
# Where the asked lifetime ends, from now: before the grant or after it.
TTL_END = [-100, 12_000, 200_000]
KEPT = [None, {"off": True}, {}, {"until": -10}, {"until": 12_000}, {"until": 200_000}]
QUIET = [None, -10, 12_000, 200_000]
ATTEMPT = [None, {"unanswered": True, "attempt_at": NOW - 100}, {"attempt_at": NOW - 100}, {"reauth_required": True}]


def cases():
    for guest, checkpoint, ttl_end, kept, quiet in product((False, True), CHECKPOINT_S, TTL_END, KEPT, QUIET):
        member = {"ttl_seconds": 1000}
        if guest:
            member["guest_options"] = {}
        if checkpoint is not None:
            member["checkpoint"] = {"duration_seconds": checkpoint}
        if kept is not None:
            member["keep"] = {k: (NOW + v if k == "until" else v) for k, v in kept.items()}
        if quiet is not None:
            member["quiet_until"] = NOW + quiet
        yield {"compute": member, "create_at": NOW + ttl_end - 1000}


def later_than_base(home, rows, attempts=ATTEMPT):
    found = []
    for row, previous, ahead, left in product(rows, attempts, AHEAD, LEFT):
        member = row["compute"]
        member.pop("renewal", None)
        if previous is not None:
            member["renewal"] = previous
        grant = member["grant"] = NOW + left
        if base_renewal_due(row, grant, NOW, ahead) and not life.renewal_due(row, grant, NOW, ahead, home):
            found.append((row, ahead, left))
            if len(found) == 5:
                break
    return found


def test_without_a_setting_never_later(monkeypatch):
    rows = list(cases())
    for in_timer in (False, True):
        monkeypatch.setattr(compute_maintenance, "_in_timer", in_timer)
        assert not (found := later_than_base(None, rows)), found


def test_a_bad_setting_is_no_setting(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nkeep_lead = "6h"\n')
    monkeypatch.setattr(compute_maintenance, "_in_timer", True)
    rows = [row for i, row in enumerate(cases()) if not i % 7]
    assert not (found := later_than_base(tmp_path, rows, ATTEMPT[:1])), found


def test_a_long_checkpoint_counts_with_a_short_lead_too():
    row = {
        "compute": {"ttl_seconds": 60, "guest_options": {}, "checkpoint": {"duration_seconds": 2000}},
        "create_at": 0,
    }
    row["compute"]["keep"] = {"lead_seconds": 1800}
    assert life.renewal_due(row, NOW + 4000, NOW)
    assert not life.renewal_due(row, NOW + 4001, NOW)
