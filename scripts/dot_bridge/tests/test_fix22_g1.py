# SPDX-License-Identifier: 0BSD
"""Offline G1 regressions for member selection, receipts and accounting."""

import base64
import sys
from itertools import product

import pytest
from test_fix20_g2b import PAIR, call
from test_fix_f import finish_batch, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge.result_files import ResultFileError, extract_files


def block(name, value):
    return f"=== FILE: src/{name}.txt ===\n{value}\n=== END FILE ==="


def batch(dispatcher, updates=("left", "right")):
    d, b = dispatcher
    b.asb.script = lambda thread, turn, text: respond(block("left" if text.endswith("L") else "right", 1))(
        thread, turn, text
    )
    call(d, "spawn", name="team", assignments=PAIR)
    wait_ready(d, ["team"], all=True)
    finish_batch(d, "team")
    turns = dict(left=1, right=1)
    for number, member in enumerate(updates, 2):
        b.asb.script = respond(block(member, number))
        sent = call(d, "send", name=member, message="again")
        assert sent["turn"] == number
        ready = wait_ready(d, [member])
        while ready[-1]["turn"] < number:
            ready = wait_ready(d, [member])
        assert ready[-1]["turn"] == number and ready[-1]["status"] == "completed"
        turns[member] = number
    return d, turns


@pytest.mark.parametrize("updates", [(), ("left",), ("right",), ("left", "right"), ("right", "left", "right")])
@pytest.mark.parametrize("selector", [{}, {"last_completed": True}, {"last_successful": True}])
def test_batch_matrix(dispatcher, monkeypatch, updates, selector):
    from dot_bridge.result_files import ResultWriter, _metadata

    # Capture the final bytes after validation. Separate integration tests publish to disk.
    writes = {}

    def record(self, rel, data, *, base=None, overwrite=False):
        name, _ = self.target(rel, base, overwrite=overwrite)
        assert name not in writes
        writes[name] = data
        return _metadata(name, data)

    monkeypatch.setattr(ResultWriter, "write", record)
    d, turns = batch(dispatcher, updates)
    options = dict(name="team", **selector)
    full = call(d, "result", **options)
    assert full["status"] == "completed"
    assert {a["name"]: a["turn"] for a in full["assignments"]} == turns
    for member, n in turns.items():
        assert block(member, n) in full["text"]
    for expected, dest, strip, all_members, ack, save, paging in product((False, True), repeat=7):
        writes.clear()
        args = dict(options, extract_files=True, all=all_members, ack=ack)
        prefix = "" if strip else "src/"
        if strip:
            args["strip_prefix"] = "src/"
        if expected:
            args["expected_files"] = [f"{prefix}{m}.txt" for m in turns]
        if dest:
            args["dest"] = "folder"
        if save:
            args["save_to"] = "receipt.txt"
        if paging:
            args.update(offset=3, limit=17)
        page = call(d, "result", **args)
        assert page["status"] == "completed" and page["artifact_validation"] == "block_format"
        assert bool(page.get("acknowledged")) == ack
        paths = {x["path"]: x["source_span"] for x in page["written"]}
        for member, n in turns.items():
            path = ("folder/" if dest else "") + prefix + member + ".txt"
            assert paths[path]["turn"] == n
            assert writes[path] == f"{n}\n".encode()
        if save:
            assert writes["receipt.txt"].decode() == (full["text"][3:20] if paging else full["text"])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory sharing modes")
@pytest.mark.parametrize("error,failures,attempts", [(32, 1, 2), (32, 3, 3), (5, 1, 1)])
def test_directory_pin_contention(tmp_path, monkeypatch, error, failures, attempts):
    import ctypes

    from dot_bridge import result_files

    original = result_files._windows_open
    writer = result_files.ResultWriter(tmp_path)
    opens = 0

    def busy(path, **options):
        nonlocal opens
        if path == writer.root and options.get("directory"):
            opens += 1
            if opens <= failures:
                raise ctypes.WinError(error)
        return original(path, **options)

    monkeypatch.setattr(result_files, "_windows_open", busy)
    files = [("a", b"one"), ("b", b"two")]
    if attempts > failures:
        writer.write_many(files)
        assert [(tmp_path / path).read_bytes() for path, _ in files] == [b"one", b"two"]
    else:
        with pytest.raises(ResultFileError) as refused:
            writer.write_many(files)
        assert refused.value.__cause__.winerror == error
        assert not list(tmp_path.iterdir())
    assert opens == attempts


def test_pinned_sibling(dispatcher):
    d, _ = batch(dispatcher)
    page = call(d, "result", name="team", turn=2)
    assert page["status"] == "partial_failure"
    missing = page["assignments"][1]
    assert missing["status"] == "not_in_this_turn" and missing["turn"] == 3
    assert "completion_id" not in missing
    miss = tool(d, "result", name="right", turn=2)
    assert miss["isError"] and "[1, 3]" in miss["content"][0]["text"]
    assert miss["structuredContent"]["available_turns"] == [1, 3]


def test_history_pages(dispatcher, tmp_path):
    d, _ = batch(dispatcher)
    args = dict(name="team", last_successful=True)
    full = call(d, "result", **args)
    parts = []
    while True:
        page = call(d, "result", **args, offset=sum(map(len, parts)), limit=11)
        parts.append(page["text"])
        if page["eof"]:
            break
    assert "".join(parts) == full["text"]
    call(d, "result", **args, save_to="all.txt")
    assert (tmp_path / "all.txt").read_text() == full["text"]


def test_marker():
    assert extract_files("=== FILE (base64): x ===\nYQ==\n=== END FILE ===") == [("x", b"a")]
    with pytest.raises(ResultFileError):
        extract_files("=== FILE (base64): x ===\n!\n=== END FILE ===")


@pytest.mark.parametrize("code", ["turn_timeout", "stream_lost"])
@pytest.mark.parametrize("include", [False, True])
def test_draft_advice(dispatcher, tmp_path, code, include):
    from test_fix20_g2a import _failure

    d = _failure(dispatcher, code, "admitted", "draft")
    d.team.seen.clear()
    page = call(d, "wait", names=["team"], timeout=0, include_text=include, verbose=not include)["ready"][0]
    args = dict(name="team", turn=1, expected_generation_id=page["generation_id"], ack=True, allow_partial=True)
    for out in [page, call(d, "result", name="team", verbose=True)]:
        assert not out["retry_safe"] and not out["retryable"]
        if include:
            assert out["text"] == "draft" and out["next_call"] is None
        else:
            assert out["next_call"] == dict(tool="worker_result", arguments=args)
    part = call(d, "result", **args, limit=2)
    assert part["text"] == "dr"
    if not include:
        assert part["next_call"]["arguments"]["offset"] == 2
        last = call(d, "result", **part["next_call"]["arguments"])
        assert last["text"] == "af" and last["next_call"]["arguments"]["limit"] == 2
        tail = call(d, "result", **last["next_call"]["arguments"])
        assert tail["text"] == "t" and tail["next_call"] is None
    saved = call(d, "result", **args, save_to="draft.txt")
    assert saved["next_call"] is None and "save_to" not in saved["error"]
    assert (tmp_path / "draft.txt").read_bytes() == b"draft"


def test_closed_unkeyed(dispatcher):
    d, _ = dispatcher
    call(d, "spawn", name="solo", prompt="work")
    wait_ready(d, ["solo"])
    call(d, "close", name="solo")
    out = tool(d, "result", name="solo")["structuredContent"]
    assert "request_key" not in out["error"] and "ended" in out["error"]
    assert out["code"] == "closed_generation" and out["next_call"] is None and not out["retry_safe"]


def test_wait_counts():
    from dot_bridge.mcp_stdio import _reports_failure

    data = dict(ready=[dict(status=s) for s in ("completed", "failed", "cancelled")])
    assert not _reports_failure("worker_wait", data)
    assert data["outcome"] == "mixed" and data["counts"] == dict(completed=1, failed=1, cancelled=1)


def test_signature_scope(dispatcher):
    from test_fix20_g2b import start

    png = base64.b64encode(b"\x89PNG\r\n\x1a\nIDATinvalid").decode()
    d = start(dispatcher, body=f"=== FILE: x.png (base64) ===\n{png}\n=== END FILE ===")
    wait_ready(d, ["team"])
    page = call(d, "result", name="team", last_successful=True)
    assert page["assignments"][0]["artifact_validation"] == "signatures_only"
    assert call(d, "result", name="team", extract_files=True)["artifact_validation"] == "signatures_only"


def test_redacted_detail():
    from dot_bridge.analytics import _ledger_diagnostic
    from dot_bridge.dots_workers import result_diagnostics

    info = dict(error_detail="<redacted>", prior_attempts=[dict(error_detail="<redacted>")])
    for data in [_ledger_diagnostic(info), result_diagnostics(dict(diagnostics=info), verbose=True)]:
        assert "error_detail" not in data
        assert "error_detail" not in data["prior_attempts"][0]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, None),
        ({"reasoningOutputTokens": 0}, 0),
        ({"reasoning_tokens": 12}, 12),
        ({"reasoning_output_tokens": 7}, 7),
    ],
)
def test_reasoning(values, expected, tmp_path):
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.asb import _extract_usage
    from dot_bridge.provider_bridge import responses_usage

    usage = _extract_usage(dict(inputTokens=10, outputTokens=15, **values))
    assert usage.get("reasoning_tokens") == expected
    response = responses_usage(usage)
    assert response.get("output_tokens_details", {}).get("reasoning_tokens") == expected
    ledger = AnalyticsLedger(tmp_path)
    row = ledger.record_turn(profile="test", plane="dot_worker", status="completed", usage=usage)
    assert row["reasoning_tokens"] == expected
    totals = ledger.summarize()["totals"]
    assert totals["reasoning_tokens"] == expected
    assert totals["unknown_reasoning_rows"] == int(expected is None)


def test_mixed_groups(dispatcher, tmp_path):
    from test_worker_plane import notif

    from dot_bridge.analytics import AnalyticsLedger

    d, b = dispatcher
    ledger = b.ledger = AnalyticsLedger(tmp_path / "usage")

    def script(thread, turn, text):
        count = 10 if text.endswith("L") else 30
        usage = dict(inputTokens=count, outputTokens=5)
        if count == 10:
            usage["reasoningOutputTokens"] = 0
        return [
            notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage={"last": usage}),
            *respond("done")(thread, turn, text),
        ]

    b.asb.script = script
    assignments = [dict(PAIR[0], model="gpt-6.3-astra"), dict(PAIR[1], model="gpt-6.2-sol", effort="low")]
    call(d, "spawn", name="team", assignments=assignments)
    wait_ready(d, ["team"], all=True)
    for axis, keys in [("model", ["gpt-6.3-astra", "gpt-6.2-sol"]), ("effort", ["high", "low"])]:
        report = ledger.summarize(group_by=axis)
        assert report["totals"]["turns"] == 1
        assert report["totals"]["reasoning_tokens"] is None
        assert report["totals"]["total_tokens"] == 50
        assert set(report["groups"]) == set(keys)
        for key, amount in zip(keys, [15, 35], strict=True):
            group = report["groups"][key]
            assert group["turns"] == 1 and group["total_tokens"] == amount
            assert group["reasoning_tokens"] == (0 if amount == 15 else None)
    call(d, "send", name="right", message="again")
    wait_ready(d, ["right"])
    assert ledger.summarize(group_by="effort")["groups"]["low"]["total_tokens"] == 70


def test_disk_export(dispatcher, tmp_path):
    d, turns = batch(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        for h, n in turns.items():
            turn = next(t for t in row["turns"] if t["turn"] == n)
            info = turn["settings"]["confirmed"][h]
            info["artifacts"] = d.team.artifacts.collect(dict(row, turn=n), h, [], [("out/x.bin", h.encode())])
        d.team._save(row)
    args = dict(name="team", export_artifacts=True, strip_prefix="out", expected_files=["left/x.bin", "right/x.bin"])
    result = tool(d, "result", **args, inline_artifacts=False)
    assert not result["isError"], result["structuredContent"].get("error")
    assert len(result["structuredContent"]["written"]) == 2
    assert all(item["type"] == "text" for item in result["content"])
    assert all((tmp_path / h / "x.bin").read_bytes() == h.encode() for h in turns)
    replay = call(d, "result", **args, inline_artifacts=False)
    assert replay["written"] == [] and replay["already_published"] == result["structuredContent"]["written"]
    inline = tool(d, "result", **args, overwrite=True, inline_artifacts=True)
    assert sum(item["type"] == "resource" for item in inline["content"]) == 2


def test_missing_member_file(dispatcher, tmp_path):
    d, _ = batch(dispatcher)
    dispatcher[1].asb.script = respond("no files")
    call(d, "send", name="left", message="again")
    wait_ready(d, ["left"])
    refused = tool(d, "result", name="team", extract_files=True, last_successful=True)
    assert refused["isError"] and "left" in refused["structuredContent"]["error"]
    assert not (tmp_path / "src").exists()


def test_ack_sources(dispatcher):
    d, turns = batch(dispatcher)
    d.team.seen.clear()
    page = call(d, "result", name="team", last_successful=True, ack=True)
    assert page["acknowledged"] and "completion_id" not in page
    assert {m["name"]: m["turn"] for m in page["assignments"]} == turns
    ready = call(d, "wait", names=["team"], all=True, timeout=0)["ready"]
    assert {r["turn"] for r in ready} == {1}


def test_missing_reasoning_in_batch():
    from dot_bridge.agents import _batch_usage

    sample = dict(input_tokens=10, output_tokens=2)
    measured = dict(sample, reasoning_tokens=0)
    assert _batch_usage([sample, measured]).get("reasoning_tokens") is None
    assert _batch_usage([measured, measured])["reasoning_tokens"] == 0


def test_latest_files_not_last_batch_turn(dispatcher, tmp_path):
    d, _ = batch(dispatcher)
    page = call(d, "result", name="team", last_successful=True, extract_files=True)
    assert {x["path"] for x in page["written"]} == {"src/left.txt", "src/right.txt"}
    assert (tmp_path / "src/left.txt").read_text() == "2\n"
    assert (tmp_path / "src/right.txt").read_text() == "3\n"


def test_member_failure_visible_in_roster(dispatcher):
    d, _ = batch(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        left = next(t for t in row["turns"] if t["turn"] == 2)
        left["settings"]["confirmed"]["left"].update(status="failed", error_code="turn_timeout")
        left.update(status="failed", error_code="turn_timeout")
        d.team._save(row)
    for page in (call(d, "result", name="team"), call(d, "list")["agents"][0]):
        assert page["status"] == "partial_failure"
        assert page["failed_members"][0]["name"] == "left"
    successful = call(d, "result", name="team", last_successful=True)
    assert successful["member_turns"] == dict(left=1, right=3)
    assert successful["status"] == "historical"
    assert successful["skipped_turns"] == [dict(name="left", turn=2, reason="failed")]


def test_draft_without_root(dispatcher):
    from test_fix20_g2a import _failure

    d = _failure(dispatcher, "turn_timeout", "admitted", "draft")
    d.team.result_root = None
    d.team.client_roots = None
    page = call(d, "result", name="team", limit=2, ack=True)
    assert page["text"] == "dr" and page["acknowledged"]
    assert page["next_call"]["arguments"]["offset"] == 2 and "save_to" not in page["error"]
    last = call(d, "result", **page["next_call"]["arguments"])
    assert last["text"] == "af" and last["next_call"]["arguments"]["limit"] == 2
    tail = call(d, "result", **last["next_call"]["arguments"])
    assert tail["text"] == "t" and tail["next_call"] is None


def test_partial_batch_save(dispatcher, tmp_path):
    d, _ = batch(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        right = next(t for t in row["turns"] if t["turn"] == 3)
        right["settings"]["confirmed"]["right"].update(status="failed", error_code="stream_lost")
        right.update(status="failed", error_code="stream_lost")
        d.team._save(row)
    page = call(d, "result", name="team")
    assert page["next_call"] is None and not page.get("retry_safe")
    assert block("right", 3) in page["text"]
    assert tool(d, "result", name="team", save_to="partial.txt")["isError"]
    saved = call(d, "result", name="team", save_to="partial.txt", allow_partial=True)
    assert (tmp_path / "partial.txt").exists() and saved["status"] == "partial_failure"
    assert saved["next_call"] is None


def test_ledger_coverage_and_replay(tmp_path):
    from dot_bridge.analytics import AnalyticsLedger
    from dot_bridge.usage_sources import read_bridge

    ledger = AnalyticsLedger(tmp_path)
    args = dict(
        profile="test",
        plane="dot_worker",
        submission_id="original",
        status="partial_failure",
        usage=dict(input_tokens=20, usage_partial=True),
        member_usage=[
            dict(
                model="alpha",
                effort="high",
                model_source="confirmed",
                wall_ms=19,
                status="completed",
                usage=dict(input_tokens=20, reasoning_tokens=0),
            ),
            dict(model="beta", effort="low", wall_ms=23, status="failed", usage={}),
        ],
    )
    for _ in range(2):
        ledger.record_turn(**args)
    report = ledger.summarize(group_by="model")
    assert report["totals"]["input_tokens"] == 20
    first, second = report["groups"]["alpha"], report["groups"]["beta"]
    assert first["latency"]["turn"]["p50_ms"] == 19 and second["latency"]["turn"]["p50_ms"] == 23
    assert second["unknown_usage_rows"] == 1 and second["reasoning_tokens"] is None
    assert first["reasoning_tokens"] == 0 and second["failed"] == 1
    assert read_bridge(tmp_path, "test")[0][0].reasoning is None


def test_saved_page_text_receipt(dispatcher):
    from test_fix20_g2b import start

    d = start(dispatcher)
    wait_ready(d, ["team"])
    result = tool(d, "result", name="team", limit=3, save_to="slice")
    text = result["content"][0]["text"]
    assert "save_scope=page_only" in text and "eof=False" in text and "next_offset=3" in text


def test_incomplete_success_history(dispatcher, tmp_path):
    d, _ = batch(dispatcher, ())
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        first = row["turns"][0]
        first["settings"]["confirmed"]["left"].update(status="failed", error_code="turn_timeout")
        first.update(status="partial_failure", error_code="partial_failure")
        d.team._save(row)
    args = dict(name="team", last_successful=True)
    assert call(d, "result", **args)["status"] == "partial_failure"
    denied = tool(d, "result", **args, extract_files=True)
    assert denied["isError"] and "allow_partial" in denied["structuredContent"]["error"]
    assert not (tmp_path / "src").exists()
    saved = call(d, "result", **args, extract_files=True, allow_partial=True, expected_files=["src/right.txt"])
    assert saved["status"] == "partial_failure"
    assert (tmp_path / "src/right.txt").read_text() == "1\n"
    assert not (tmp_path / "src/left.txt").exists()


def test_disk_batch_page(dispatcher, tmp_path):
    d, _ = batch(dispatcher)
    page = call(
        d,
        "result",
        name="team",
        last_successful=True,
        all=True,
        ack=True,
        extract_files=True,
        strip_prefix="src",
        dest="staged",
        save_to="slice.txt",
        offset=1,
        limit=4,
        expected_files=["left.txt", "right.txt"],
    )
    assert page["save_scope"] == "page_only" and page["next_offset"] == 5
    assert (tmp_path / "slice.txt").read_text() == "== l"
    assert (tmp_path / "staged/left.txt").read_text() == "2\n"
    assert (tmp_path / "staged/right.txt").read_text() == "3\n"


def test_success_pending(dispatcher):
    import threading

    d, b = dispatcher
    gate = threading.Event()

    def hold(*args):
        gate.wait(20)
        return respond("ready")(*args)

    b.asb.script = hold
    call(d, "spawn", name="solo", prompt="work")
    try:
        page = call(d, "result", name="solo", last_successful=True)
        assert page["status"] in ("running", "queued")
        assert page["next_call"]["tool"] == "worker_wait"
    finally:
        gate.set()
        wait_ready(d, ["solo"])


# The call numbers refer to the zero-based Polaris QA7 trace.
def polaris_batch(dispatcher):
    d, b = dispatcher
    members = ["verifylib", "verifycli", "verifytests"]
    b.asb.script = lambda thread, turn, text: respond(block(text.splitlines()[-1], 1))(thread, turn, text)
    call(d, "spawn", name="verify", assignments=[dict(name=m, prompt=m) for m in members])
    wait_ready(d, ["verify"], all=True)
    finish_batch(d, "verify")
    return d, b


def test_polaris_bad_files(dispatcher, tmp_path):
    """[101-121,126] Selecting a deliverable can skip a malformed latest turn."""
    d, b = polaris_batch(dispatcher)
    for member, body in [
        ("verifycli", block("cli", 2)),
        ("verifylib", "=== FILE: good.txt ===\nGood\n=== END FILE ===\n=== FILE: broken.txt ===\noops"),
        ("verifytests", "=== FILE: bad.bin (base64) ===\n@@@\n=== END FILE ==="),
    ]:
        b.asb.script = respond(body)
        sent = call(d, "send", name=member, message="next")
        assert wait_ready(d, [member])[-1]["turn"] == sent["turn"]
        # A member receipt can precede the aggregate commit. Inspect settled history.
        finish_batch(d, "verify", sent["turn"])
    for member, number in [("verifylib", 3), ("verifytests", 4)]:
        options = dict(name=member, last_successful=True)
        raw = call(d, "result", **options)
        assert raw["name"] == member and raw["batch"] == "verify" and "assignments" not in raw
        assert raw["status"] == ("outputs_incomplete" if member == "verifylib" else "invalid_files")
        assert raw["artifact_validation"] == "invalid"
        assert raw["selected_turn"] == number and not raw["skipped_turns"]
        assert not raw["retry_safe"] and "worker_wait" not in raw["error"]
        extracted = tool(d, "result", name=member, turn=number, extract_files=True, save_to=member, allow_partial=True)
        if member == "verifylib":
            assert extracted["structuredContent"]["files_incomplete"] == ["broken.txt"]
            assert (tmp_path / "good.txt").read_bytes() == b"Good\n"
        else:
            assert extracted["isError"] and not (tmp_path / member).exists()
        reply = tool(d, "result", **options, extract_files=True, dest="previous", ack=True)
        saved = reply["structuredContent"]
        assert saved["status"] == "historical" and saved["selected_turn"] == 1
        assert saved["skipped_turns"] == [dict(turn=number, reason="invalid_files")]
        assert saved["acknowledged"] and saved["next_call"] is None
        assert "selected_turn=1" in reply["content"][0]["text"] and "invalid_files" in reply["content"][0]["text"]
        assert (tmp_path / "previous/src" / f"{member}.txt").read_bytes() == b"1\n"
        assert call(d, "result", **options)["selected_turn"] == number


def polaris_managed(dispatcher):
    from test_fix20_g2b import start

    d = start(dispatcher)
    wait_ready(d, ["team"])
    paths = [f"probe{i}.bin" for i in range(3)]
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        first = row["turns"][0]
        row["turns"] = []
        for n in (4, 5):
            entries = (
                d.team.artifacts.collect(dict(row, turn=n), "team", [], [(p, b"four") for p in paths]) if n == 4 else []
            )
            own = dict(status="completed", artifacts=entries)
            row["turns"].append(
                dict(first, turn=n, text="hashes", settings=dict(confirmed=dict(team=own)), recovered=n == 5)
            )
        row["turn"] = 5
        row["captures"] = {"5": {"team": dict(paths=paths, items={})}}
        d.team._save(row)
    return d, paths


def test_polaris_last_exportable(dispatcher, tmp_path):
    """[513,564-565,568-569] The recovered fifth turn has hashes but no files."""
    d, paths = polaris_managed(dispatcher)
    args = dict(name="team", last_successful=True)
    page = call(
        d, "result", **args, export_artifacts=True, expected_files=paths, dest="last-output", inline_artifacts=False
    )
    assert page["artifact_validation"] == "digest_verified"
    assert page["status"] == "historical" and page["selected_turn"] == 4
    assert page["skipped_turns"] == [dict(turn=5, reason="outputs_incomplete")]
    assert all((tmp_path / "last-output" / p).read_bytes() == b"four" for p in paths)
    for turn in (4, 5):
        step = page["next_call"]
        assert step["arguments"]["ack"] and step["arguments"]["turn"] == turn and not page["retryable"]
        page = call(d, "result", **step["arguments"])
        assert page["text"] == "hashes"
    assert page["outputs_incomplete"] and page["missing_outputs"] == paths
    assert page["status"] == "failed" and not page["retryable"]
    assert not (page.get("next_call") or {}).get("arguments", {}).get("unpublished_only")
    history = call(d, "result", **args)
    assert history["selected_turn"] == 4 and history["status"] == "historical"


def test_polaris_no_available_copy(dispatcher, tmp_path):
    d, paths = polaris_managed(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        item = row["turns"][0]["settings"]["confirmed"]["team"]["artifacts"][0]
        item["sha256"] = "0" * 64
        d.team._save(row)
    args = dict(name="team", last_successful=True, export_artifacts=True, expected_files=paths, dest="empty", ack=True)
    reply = tool(d, "result", **args)
    assert reply["isError"] and not (tmp_path / "empty").exists()
    error = reply["structuredContent"]
    assert error["selected_turn"] is None and not error.get("acknowledged")
    assert [x["reason"] for x in error["skipped_turns"]] == ["outputs_incomplete", "artifact_unavailable"]
    assert error["next_call"]["tool"] == "worker_result"
    assert "export_artifacts" not in error["next_call"]["arguments"]
    inspected = call(d, "result", **error["next_call"]["arguments"])
    assert inspected["status"] != "completed"


def test_polaris_member_timing(dispatcher):
    """[6,35,37,61-64] Release a subsequent helper only after the previous wait."""
    import threading

    d, b = dispatcher
    members = ["verifycli", "verifylib", "verifytests"]
    gates = {m: threading.Event() for m in members}

    def script(thread, turn, text):
        m = text.splitlines()[-1]
        gates[m].wait(15)
        return respond(block(m, 1))(thread, turn, text)

    b.asb.script = script
    call(d, "spawn", name="verify", assignments=[dict(name=m, prompt=m) for m in members])
    try:
        ready = {}
        for m in members:
            gates[m].set()
            page = wait_ready(d, [m if m == members[0] else "verify"], include_text=False, verbose=True)[0]
            assert page["name"] == m
            ready[m] = page["member_ready_ms"]
            if m == members[0]:
                assert page.get("batch_collection_ms") is None
    finally:
        for gate in gates.values():
            gate.set()
    assert not call(d, "wait", names=["verify"], timeout=0)["ready"]
    finish_batch(d, "verify")
    result = call(d, "result", name="verify", all=True, verbose=True)
    for member in result["assignments"]:
        own = call(d, "result", name=member["name"], turn=1)
        assert member["member_ready_ms"] == ready[own["name"]] == own["member_ready_ms"]
        assert result["batch_collection_ms"] == member["batch_collection_ms"] == own["batch_collection_ms"]
    assert ready["verifycli"] < ready["verifytests"] <= result["batch_collection_ms"]


def test_destination_conflict_must_not_select_stale_turn(dispatcher, tmp_path):
    from test_fix20_g2b import start

    d = start(dispatcher, body=block("old", 1))
    wait_ready(d, ["team"])
    dispatcher[1].asb.script = respond(block("new", 2))
    call(d, "send", name="team", message="next")
    wait_ready(d, ["team"])
    reply = tool(d, "result", name="team", last_successful=True, extract_files=True, save_to="src/new.txt", ack=True)
    assert reply["isError"] and "separate save_to path" in reply["structuredContent"]["error"]
    assert reply["structuredContent"]["selected_turn"] == 2
    assert reply["structuredContent"]["skipped_turns"] == []
    assert not (tmp_path / "src").exists()
    fixed = call(d, "result", name="team", last_successful=True, extract_files=True, save_to="raw.txt", ack=True)
    assert fixed["selected_turn"] == 2 and fixed["skipped_turns"] == []
    assert (tmp_path / "src/new.txt").read_text() == "2\n"


def test_newer_pending_follow_next_call(dispatcher):
    import threading

    from test_fix20_g2b import start

    d = start(dispatcher)
    wait_ready(d, ["team"])
    gate = threading.Event()
    dispatcher[1].asb.script = lambda *args: (gate.wait(20), respond("second")(*args))[1]
    call(d, "send", name="team", message="more")
    try:
        raw = call(d, "result", name="team")
        history = call(d, "result", name="team", last_successful=True)
        completed = call(d, "result", name="team", last_completed=True)
        assert raw["status"] in ("queued", "running")
        assert history["status"] == completed["status"] == "historical"
        assert history["skipped_turns"][0]["turn"] == 2
        for page in [raw, completed, history]:
            assert page["next_call"]["tool"] == "worker_wait"
    finally:
        gate.set()
    ready = call(d, "wait", **history["next_call"]["arguments"])
    assert ready["ready"][0]["turn"] == 2
    latest = call(d, "result", name="team", last_successful=True)
    assert latest["status"] == "completed" and latest["selected_turn"] == 2
    assert not latest["skipped_turns"] and not latest.get("next_call")


def test_managed_manifest_history(dispatcher, tmp_path):
    d, paths = polaris_managed(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row.pop("captures")
        current = row["turns"][-1]
        current["settings"]["confirmed"]["team"]["artifacts"] = d.team.artifacts.collect(
            dict(row, turn=5), "team", [], [("different.bin", b"five")]
        )
        d.team._save(row)
    page = call(
        d, "result", name="team", last_successful=True, export_artifacts=True, expected_files=paths, dest="match"
    )
    assert page["artifact_validation"] == "digest_verified"
    assert page["status"] == "historical" and page["selected_turn"] == 4
    assert page["skipped_turns"] == [dict(turn=5, reason="manifest_mismatch")]
    assert {p.name for p in (tmp_path / "match").iterdir()} == set(paths)


def test_mixed_managed_files_by_member(dispatcher, tmp_path):
    d, turns = batch(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        for turn in row["turns"]:
            for member, info in turn["settings"]["confirmed"].items():
                number = turn["turn"]
                path = "sub/out" if member == "left" else "out"
                info["artifacts"] = d.team.artifacts.collect(
                    dict(row, turn=number), member, [], [(path, str(number).encode())]
                )
                if number == 3:
                    info["missing_outputs"] = ["another"]
        d.team._save(row)
    receipt = call(
        d,
        "result",
        name="team",
        last_successful=True,
        export_artifacts=True,
        strip_prefix="sub",
        expected_files=["left/out", "right/out"],
        inline_artifacts=False,
    )
    assert receipt["selected_turn"] == dict(left=turns["left"], right=1)
    assert receipt["status"] == "historical"
    assert receipt["skipped_turns"] == [dict(name="right", turn=3, reason="outputs_incomplete")]
    assert (tmp_path / "left/out").read_bytes() == b"2"
    assert (tmp_path / "right/out").read_bytes() == b"1"


def test_unavailable_only_copy_inspection(dispatcher, tmp_path):
    d, paths = polaris_managed(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row["turns"].pop()
        row.pop("captures")
        row["turn"] = 4
        item = row["turns"][0]["settings"]["confirmed"]["team"]["artifacts"][0]
        item["sha256"] = "0" * 64
        d.team._save(row)
    reply = tool(d, "result", name="team", last_successful=True, export_artifacts=True, expected_files=paths, ack=True)
    assert reply["isError"]
    call_info = reply["structuredContent"]["next_call"]
    assert call_info["tool"] == "worker_result"
    inspected = call(d, "result", **call_info["arguments"])
    assert inspected["status"] == "outputs_incomplete" and inspected["available"] is False
    rescue = inspected["next_call"]
    assert rescue["arguments"]["unpublished_only"] and not inspected["retryable"]
    saved = call(d, "result", **rescue["arguments"])
    assert sorted(p["path"].split("/")[-1] for p in saved["written"]) == paths[1:]
    assert not saved["next_call"] and not saved["retryable"]
    assert "damaged" in saved["suggested_action"]
    assert not call(d, "result", name="team", turn=4)["next_call"]
    assert inspected["missing_outputs"] == [paths[0]]
    assert not any((tmp_path / p).exists() for p in paths)


def test_complete_early_parts_have_text(dispatcher):
    d, _ = batch(dispatcher, ())
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row["partial_batch"] = dict(row["turns"].pop(), partial=True, text="")
        d.team._save(row)
    page = call(d, "result", name="team", last_successful=True)
    assert page["status"] == "completed"
    assert all(block(m, 1) in page["text"] for m in ("left", "right"))
    assert page["selected_turn"] == 1


def test_follow_member_pin_and_save(dispatcher, tmp_path):
    d, turns = batch(dispatcher)
    partial = call(d, "result", name="team", turn=turns["right"])
    assert partial["status"] == "partial_failure"
    assert partial["next_call"] is None and not partial.get("retry_safe")
    left = next(m for m in partial["assignments"] if m["name"] == "left")
    assert left["status"] == "not_in_this_turn"
    selected = call(d, "result", name="left", turn=left["turn"], expected_generation_id=partial["generation_id"])
    assert selected["name"] == "left" and selected["turn"] == turns["left"]
    assert not selected.get("next_call")
    saved = call(d, "result", name="left", last_successful=True, save_to="left", ack=True)
    assert saved["selected_turn"] == turns["left"] and "assignments" not in saved
    assert saved["acknowledged"] and (tmp_path / "left").read_text() == selected["text"]


def test_partial_measurements_surface_in_summary(tmp_path):
    from dot_bridge.analytics import AnalyticsLedger

    ledger = AnalyticsLedger(tmp_path)
    report = ledger.summarize(group_by="effort")
    assert report["status"] == "empty"
    ledger.record_turn(
        profile="test",
        plane="dot_worker",
        status="partial_failure",
        usage=dict(input_tokens=20, output_tokens=3, usage_partial=True),
        member_usage=[
            dict(
                model="alpha",
                effort="high",
                effort_source="confirmed",
                status="completed",
                usage=dict(input_tokens=20, output_tokens=3, reasoning_tokens=0),
            ),
            dict(model="beta", effort="low", effort_source="requested", status="failed", usage=dict(model_calls=1)),
        ],
    )
    summary = ledger.summarize(group_by="effort")
    assert summary["status"] == "partial"
    assert summary["totals"]["turns"] == 1 and summary["totals"]["failed"] == 1
    assert summary["groups"]["high"]["reasoning_tokens"] == 0
    assert summary["groups"]["low"]["unknown_usage_rows"] == 1
    assert summary["groups"]["low"]["requested_setting_rows"] == 1
    assert "unknown_reasoning_rows" in summary["partial_reasons"]


def test_follow_mixed_draft_page(dispatcher, tmp_path):
    d, turns = batch(dispatcher)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        right = next(t for t in row["turns"] if t["turn"] == turns["right"])
        right["settings"]["confirmed"]["right"].update(status="failed", error_code="stream_lost")
        right.update(status="failed", error_code="stream_lost")
        d.team._save(row)
    full = call(d, "result", name="team")["text"]
    page = call(d, "result", name="team", allow_partial=True, save_to="first", limit=12)
    assert page["next_call"] is None and page["save_scope"] == "page_only"
    assert not page["eof"] and page["next_offset"] == 12
    rest = call(
        d,
        "result",
        name="team",
        expected_generation_id=page["generation_id"],
        allow_partial=True,
        offset=page["next_offset"],
        save_to="rest",
    )
    assert (tmp_path / "first").read_text() + (tmp_path / "rest").read_text() == full
    assert rest["member_turns"] == turns and rest["next_call"] is None


def test_published_before_batch_commit(dispatcher, tmp_path):
    d, _ = batch(dispatcher, ())
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row["partial_batch"] = dict(row["turns"].pop(), partial=True, text="")
        row["inflight"] = {"1": []}
        d.team._save(row)
    for selector in ({}, {"turn": 1}, {"last_successful": True}, {"last_completed": True}):
        page = call(d, "result", name="team", **selector)
        assert page["status"] == "completed" and not page.get("next_call")
        assert all(block(m, 1) in page["text"] for m in ("left", "right"))
    saved = call(d, "result", name="team", extract_files=True)
    assert saved["status"] == "completed"
    assert (tmp_path / "src/left.txt").read_text() == "1\n"


def test_inspect_malformed_only_turn(dispatcher):
    from test_fix20_g2b import start

    d = start(dispatcher, body="=== FILE: missing-end.txt ===\ncontent")
    wait_ready(d, ["team"])
    refused = tool(d, "result", name="team", last_successful=True, extract_files=True)
    assert refused["isError"]
    error = refused["structuredContent"]
    assert error["next_call"] is None and not error.get("retry_safe")
    inspection = call(d, "result", name="team", last_successful=True)
    # Nobody declared a file and no block is complete, so the marker is text.
    assert (
        inspection["selected_turn"] == 1
        and inspection["status"] == "completed"
        and "missing-end.txt" in inspection["marker_warning"]
        and inspection["artifact_validation"] == "no_files"
    )
    assert inspection["next_call"] is None and not inspection.get("retryable")


@pytest.mark.parametrize("cause", ["deferred", "unavailable"])
def test_partial_inline_delivery(dispatcher, tmp_path, monkeypatch, cause):
    from dot_bridge import agent_spec

    d, paths = polaris_managed(dispatcher)
    cache = d.team.artifacts
    read = cache.read

    def lose_copy_after_write(page, item):
        if page.get("written") and item["path"] == paths[0]:
            raise ResultFileError("Copy no longer available.")
        return read(page, item)

    if cause == "deferred":
        monkeypatch.setattr(agent_spec, "MAX_INPUT_TOTAL_BYTES", 4)
    else:
        monkeypatch.setattr(cache, "read", lose_copy_after_write)
    reply = tool(d, "result", name="team", turn=4, export_artifacts=True, inline_artifacts=True)
    page = reply["structuredContent"]
    assert not reply["isError"] and all((tmp_path / p).read_bytes() == b"four" for p in paths)
    assert any(item.get(cause) for item in page["artifacts"])
    assert page["status"] == "partial" and page["inline_incomplete"]
    assert page["next_call"] is None and not page["retryable"] and not page["retry_safe"]
    assert "result_root" in page["suggested_action"] and page["suggested_action"] in page["error"]
    assert "status=partial" in reply["content"][0]["text"]
