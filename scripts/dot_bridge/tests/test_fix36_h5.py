# SPDX-License-Identifier: 0BSD
"""0.1.12: a batch close names the same member in first_read and next_call."""

from test_fix20_g2b import call
from test_fix_f import finish_batch
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

# Member order differs from alphabetical order on purpose.
ORDERED = [{"name": "zeta", "prompt": "Z"}, {"name": "alpha", "prompt": "A"}]


def test_batch_close_names_one_member(dispatcher):
    d, bundle = dispatcher
    bundle.asb.script = respond("done")
    call(d, "spawn", name="team", prompt="go", assignments=ORDERED)
    finish_batch(d, "team")
    page = call(d, "close", name="team")
    assert page["status"] == "unread_results"
    first = page["first_read"]["name"]
    assert page["next_call"]["tool"] == "worker_result"
    assert page["next_call"]["arguments"]["name"] == first
    assert repr(first) in page["suggested_action"]
    listed = call(d, "list", name="team")["agents"][0]
    assert listed["first_read"]["name"] == first


def test_expected_files_mismatch_suggests_strip_prefix(dispatcher):
    from test_export_labels import call as named
    from test_fix_f import wait_ready

    d, bundle = dispatcher
    bundle.asb.script = respond(
        "=== FILE: fixtures/ok.txt ===\nfirst\n=== END FILE ===\n=== FILE: fixtures/b.txt ===\nb\n=== END FILE ===\n"
    )
    named(d, "spawn", name="pre", prompt="go")
    wait_ready(d, ["pre"])
    refused = named(d, "result", name="pre", extract_files=True, expected_files=["ok.txt", "b.txt"])
    assert refused["error_code"] == "result_file_refused"
    assert 'strip_prefix="fixtures"' in refused["error"], refused
    unrelated = named(d, "result", name="pre", extract_files=True, expected_files=["ok.txt", "other.txt"])
    assert "strip_prefix" not in unrelated["error"]


def test_strip_hint_only_when_exact():
    from dot_bridge.agents import _strip_hint

    assert _strip_hint({"a/b/x.txt", "a/b/y.txt"}, ["x.txt", "y.txt"]) == "a/b"
    assert _strip_hint({"a/b/x.txt", "a/b/y.txt"}, ["b/x.txt", "b/y.txt"]) == "a"
    assert _strip_hint({"a/x.txt", "c/y.txt"}, ["x.txt", "y.txt"]) is None
    assert _strip_hint({"x.txt"}, ["x.txt", "y.txt"]) is None
