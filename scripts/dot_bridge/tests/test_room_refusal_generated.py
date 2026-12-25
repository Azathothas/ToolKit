# SPDX-License-Identifier: 0BSD
"""Generated room turns through every consumer, against the oracle in `room_cases`.

`room_drivers` runs the real delegation manager, project sessions, HTTP Messages and Responses on both, and the
room coordinator. Set `DOT_BRIDGE_ROOM_CASES` and `DOT_BRIDGE_ROOM_SEED` for a longer run on a fresh seed.
"""

from __future__ import annotations

import json
import os

import pytest
import room_cases as rc
import room_drivers

SEED = int(os.environ.get("DOT_BRIDGE_ROOM_SEED", "1801"))
CASES = int(os.environ.get("DOT_BRIDGE_ROOM_CASES", "300"))
GROUPS = {"managers": ("delegate", "project", "dots"), "http": ("messages", "responses", "project-http")}


@pytest.mark.parametrize("group", sorted(GROUPS))
def test_generated_turns_match_the_oracle(tmp_path, group):
    cases = rc.generate(SEED, CASES)
    if group == "http":
        # An HTTP request is cancelled by its client, which then reads no outcome.
        cases = [case for case in cases if not case["steps"][0]["cancel"]]
    failures = [
        f"{consumer} {case['id']}: actual {actual} expected {rc.expect(case, consumer)}\n{json.dumps(case)}"
        for case, seen in room_drivers.run_many(cases, GROUPS[group], tmp_path)
        for consumer, actual in seen.items()
        if actual != rc.expect(case, consumer)
    ]
    assert not failures, f"{len(failures)} mismatches\n\n" + "\n\n".join(failures[:10])


def test_generator_is_deterministic_and_covers_every_shape():
    assert rc.generate(7, 50) == rc.generate(7, 50) != rc.generate(8, 50)
    coverage = rc.coverage(rc.generate(1801, 2000))
    assert not {name: hits for name, hits in coverage.items() if hits < 40}
