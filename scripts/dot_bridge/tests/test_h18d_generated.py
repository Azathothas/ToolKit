# SPDX-License-Identifier: 0BSD
"""Generated room turns through every consumer, against an oracle written from the design.

`room_cases.generate` builds seeded, deterministic cases over the input space of a room turn;
`room_cases.expect` gives the design's outcome; `room_drivers` runs the real consumers: the delegation
manager, project sessions, HTTP Messages and Responses on the manager, project Responses on the
sessions, and the dots coordinator. Every run must match the oracle, and consumers with the same
semantics must agree run by run. CI runs `CASES` cases per seed over the fixed `SEEDS`, that is
20,000 per consumer; set `DOT_BRIDGE_ROOM_CASES` for a longer local run. Each counterexample the
generator found is a named test at the end. The synthetic shapes assert local reconciliation only.
"""

from __future__ import annotations

import copy
import json
import os

import pytest
import room_cases as rc
import room_drivers

SEEDS = (1801, 1802, 1803, 1804)
CASES = int(os.environ.get("DOT_BRIDGE_ROOM_CASES", "5000"))
WORKERS = int(os.environ.get("DOT_BRIDGE_ROOM_WORKERS", "8"))
GROUPS = {"managers": ("delegate", "project", "dots"), "http": ("messages", "responses", "project-http")}
# Consumers whose outcomes must be identical run by run.
ALIKE = (("delegate", "messages", "responses"), ("project", "project-http"))


def _mismatch(case, consumer, actual, expected):
    return f"{consumer} {case['id']}: actual {actual} expected {expected}\n{json.dumps(case, sort_keys=True)}"


def check(results) -> list[str]:
    """Every consumer against the oracle, and alike consumers against each other, run by run."""
    failures = []
    for case, seen, extras in results:
        for consumer, actual in seen.items():
            expected = rc.expect(case, consumer)
            if actual != expected:
                failures.append(_mismatch(case, consumer, actual, expected))
            elif consumer == "delegate":
                notices = rc.notices_of(case)
                if notices is not None and sorted(extras.get("notices") or []) != sorted(notices):
                    failures.append(_mismatch(case, "delegate-notices", extras.get("notices"), notices))
        for alike in ALIKE:
            outcomes = {json.dumps(seen[c]) for c in alike if c in seen}
            if len(outcomes) > 1:
                failures.append(_mismatch(case, "/".join(alike), sorted(outcomes), "one outcome"))
    return failures


@pytest.mark.parametrize("group", sorted(GROUPS))
@pytest.mark.parametrize("seed", SEEDS)
def test_generated_turns_match_the_design(tmp_path, seed, group):
    results = room_drivers.run_many(rc.generate(seed, CASES), GROUPS[group], tmp_path, workers=WORKERS)
    failures = check(results)
    assert not failures, f"{len(failures)} mismatches\n\n" + "\n\n".join(failures[:10])


def test_generator_is_deterministic():
    assert rc.generate(7, 50) == rc.generate(7, 50)
    assert rc.generate(7, 50) != rc.generate(8, 50)


def test_generator_covers_every_dimension():
    cases = [case for seed in SEEDS for case in rc.generate(seed, 5000)]
    coverage = rc.coverage(cases)
    # Each dimension occurs in at least 2% of the CI cases (deleted copies and late-page failures, which
    # need two rows of one ID or two pages, in at least 0.5%).
    rare = {"deleted copy", "read failure after page one", "cancelled failed read"}
    thin = {k: v for k, v in coverage.items() if v < (100 if k in rare else 400)}
    assert len(coverage) >= 50 and not thin, thin


# --- Counterexamples found by the generator, each fixed and kept as a named case ---------------------------


def _row(rid, text="answer", *, parent=rc.POST, code=None, **extra):
    row = {
        "id": rid,
        "created_at": rc._stamp(1, extra.pop("slot", 1)),
        "role": "user",
        "account_user_id": "u-dot",
        "content": {"text": text},
        "message_metadata": {"turn_trigger": "chatgpt_messaging"},
        **extra,
    }
    if parent is not None:
        row["reply_to_message_id"] = parent
    if code:
        row["message_metadata"]["server_notice"] = code
    return row


def _case(rows, *steps, frames=(), keyed=False, page=None):
    return {
        "id": "named",
        "rows": rows,
        "frames": list(frames),
        "page": page,
        "overlap": False,
        "keyed": keyed,
        "steps": list(steps) or [{"run": 0, "fail": None, "cancel": False}],
    }


def _run(tmp_path, case, consumers=rc.CONSUMERS):
    results = room_drivers.run_many([case], tuple(consumers), tmp_path, workers=1)
    return results[0][1]


def _daily_push(post=rc.POST):
    message = {"id": "n1", "reply_to": post, "message_metadata": {"server_notice": rc.DAILY}}
    return [
        [{"topic": "calpico-messaging", "payload": {"type": rc.MESSAGE_ADD, "room_id": rc.ROOM, "message": message}}]
    ]


def test_counterexample_blank_ids_are_distinct_messages(tmp_path):
    """1803-36: the reader merged two rows whose ID is a blank string into one contradictory message."""
    rows = [
        _row("r1", rc.REPORT),
        _row("", "text 2", parent=None, slot=2, reply_to={"id": rc.OTHER}, root_message_id=rc.POST),
        _row("", rc.REPORT, parent=None, code=rc.DAILY, slot=3, reply_to={"message_id": "r1"}),
    ]
    rows[1]["server_notice"] = rc.THRU
    case = _case(rows)
    seen = _run(tmp_path, case)
    for consumer, actual in seen.items():
        assert actual == rc.expect(case, consumer) == [("daily",)], consumer


def test_counterexample_coordinator_cancellation_beats_a_refusal(tmp_path):
    """1801-3: the coordinator reported the daily refusal for a cancelled run."""
    case = _case([_row("r1", rc.REPORT, code=rc.DAILY)], {"run": 0, "fail": None, "cancel": True})
    seen = _run(tmp_path, case)
    for consumer, actual in seen.items():
        assert actual == rc.expect(case, consumer) == [("cancelled",)], consumer


def test_counterexample_cancelled_session_with_an_ambiguous_reply_stays_cancelled(tmp_path):
    """1801-270: project sessions raised room_send_uncertain where the delegation manager said cancelled."""
    case = _case([_row(None, "no identifier")], {"run": 0, "fail": None, "cancel": True})
    seen = _run(tmp_path, case, ("delegate", "project", "messages", "responses", "project-http"))
    for consumer, actual in seen.items():
        assert actual == rc.expect(case, consumer) == [("cancelled",)], consumer


@pytest.mark.parametrize("status", [502, 504])
def test_found_by_the_oracle_a_pushed_refusal_survives_any_failed_read(tmp_path, status):
    """A 502 decided before the watcher's pushes were added, so a pushed refusal was lost; a 504 kept it."""
    run = {"run": 0, "fail": [0, status], "cancel": False}
    case = _case([_row("r1")], run, {"run": 0, "fail": None, "cancel": False}, frames=_daily_push(), keyed=True)
    seen = _run(tmp_path, case, ("delegate", "project", "messages", "responses", "project-http"))
    for consumer, actual in seen.items():
        assert actual == rc.expect(case, consumer) == [("daily",), ("daily",)], consumer


def test_found_by_the_oracle_a_cancelled_turn_saves_its_verified_refusal(tmp_path):
    """A refusal verified in a cancelled run was not saved, so a retry after the notice vanished completed."""
    rows = [_row("r1", "answer", code=rc.DAILY)]
    steps = [
        {"run": 0, "fail": None, "cancel": True},
        {"mutate": [["code", 0, None, True]]},
        {"run": 1, "fail": None, "cancel": False},
    ]
    case = _case(rows, *steps, keyed=True)
    seen = _run(tmp_path, case, ("delegate", "project", "messages", "responses", "project-http"))
    for consumer, actual in seen.items():
        assert actual == rc.expect(case, consumer) == [("cancelled",), ("daily",)], consumer


def test_found_by_a_new_consumer_project_responses_keeps_the_uncertain_code(tmp_path):
    """Project Responses mapped a contradiction to bridge_error; the route without a project kept the code."""
    a = _row("r1", "answer", code=rc.DAILY)
    b = copy.deepcopy(a)
    b["message_metadata"]["server_notice"] = rc.THRU
    case = _case([a, b])
    seen = _run(tmp_path, case, ("responses", "project-http"))
    assert seen == {"responses": [("uncertain",)], "project-http": [("uncertain",)]}


def _system(rid, code, slot, **extra):
    row = {"id": rid, "created_at": rc._stamp(1, slot), "role": "system", "message_metadata": {}, **extra}
    row["content"] = {"type": "notice", "text": rc.SYSTEM_TEXT}
    if code:
        row["message_metadata"]["server_notice"] = code
    return row


@pytest.mark.parametrize("variant", ["plain", "dot-account", "raw-messages"])
def test_found_by_the_release_comparison_a_window_system_notice_refuses(tmp_path, variant):
    """1801-3581 and 1801-4241: an unreferenced typed system row inside the reply window was ignored, because
    system rows never supply text and counted only when linked; 0.1.16 refused. It is this turn's evidence,
    as an unreferenced reply or push is, and its text is still never published."""
    extra = {"dot-account": {"account_user_id": "u-dot"}, "raw-messages": {"raw_messages": []}}.get(variant, {})
    case = _case([_row("r1", rc.REPORT), _system("r2", rc.DAILY, 2, reply_to_message_id=None, **extra)])
    seen = _run(tmp_path, case)
    for consumer, actual in seen.items():
        assert actual == rc.expect(case, consumer) == [("daily",)], consumer


def test_a_system_notice_after_the_reply_window_stays_outside(tmp_path):
    """The control: after a user message the same unreferenced system row is not this turn's."""
    user = {**_row("u1", "a user message", parent=None, slot=2), "account_user_id": "u-me"}
    case = _case([_row("r1", rc.REPORT), user, _system("r3", rc.DAILY, 3)])
    seen = _run(tmp_path, case, ("delegate", "project", "messages", "responses", "project-http"))
    for consumer, actual in seen.items():
        assert actual == rc.expect(case, consumer) == [("completed", "report")], consumer


@pytest.mark.parametrize("shape", ["system-parent", "turn-root", "rootless-in-our-thread", "window-system-parent"])
def test_found_by_the_release_comparison_a_daily_linked_into_this_turn_refuses(tmp_path, shape):
    """1801-77, 1801-1502, 1801-2309 and 1801-1750: 0.1.16's coordinator took any reply to its read position. A daily
    that replies to a system row answering our post (with our post as root), replies to our reply with
    another of our replies as root, names our reply as root without a parent, or replies to a system row
    inside the reply window, links explicitly into this turn: every path refuses."""
    if shape == "system-parent":
        rows = [_row("r1", rc.REPORT), _system("s1", None, 2, reply_to_message_id=rc.POST)]
        rows.append(_row("r3", "daily", parent="s1", code=rc.DAILY, slot=3, reply_root_message_id=rc.POST))
    elif shape == "window-system-parent":
        # 1801-1750: a daily replying to an unreferenced system row inside the reply window.
        rows = [_row("r1", rc.REPORT), _system("s1", None, 2, reply_to_message_id="")]
        rows.append(_row("r3", "daily", parent="s1", code=rc.DAILY, slot=3))
    elif shape == "rootless-in-our-thread":
        rows = [_row("r1", "progress"), _row("r2", rc.REPORT, parent=None, code=rc.DAILY, reply_root_message_id="r1")]
    else:
        rows = [
            _row("r1", "progress", parent=None, root_message_id=rc.POST),
            _row("r2", rc.REPORT, parent=None, slot=2),
        ]
        rows.append(_row("r3", "daily", parent="r1", code=rc.DAILY, slot=3, reply_root_message_id="r2"))
    case = _case(rows)
    seen = _run(tmp_path, case)
    for consumer, actual in seen.items():
        assert actual == rc.expect(case, consumer) == [("daily",)], consumer


def test_found_by_the_release_comparison_the_cursor_rule_survives_a_repeated_cursor_row(tmp_path):
    """1804-181: an overlapping read delivered the coordinator's read position again, which dropped the rule
    that takes a direct reply to it; the unreferenced daily after that reply was then never read."""
    rows = [_row("r1", "text 1"), _row("r1", "text 1"), _row("r2", "text 2", parent=None, slot=2)]
    rows[2]["reply_to"] = {"message_id": "r1"}
    rows.append(_row("r3", "daily", parent=None, code=rc.DAILY, slot=3))
    case = _case(rows)
    assert _run(tmp_path, case, ("dots",)) == {"dots": [("daily",)]} and rc.expect(case, "dots") == [("daily",)]
