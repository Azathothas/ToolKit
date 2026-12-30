# SPDX-License-Identifier: 0BSD
"""Response contracts for offline agent clients."""

import json
import time
from contextvars import Context
from unittest.mock import Mock

import pytest
from test_fix_f import finish_batch, long_waits, tool, wait_ready
from test_qa_blind_fixes import write_catalog
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import capability_cache
from dot_bridge.agents import wait_delivery
from dot_bridge.errors import BridgeError
from dot_bridge.result_files import extract_files

BODY = "=== FILE: hello.txt ===\nhello\n=== END FILE ==="
PAIR = [{"name": "left", "prompt": "L", "effort": "high"}, {"name": "right", "prompt": "R"}]


def call(d, action, **kw):
    reply = tool(d, action, **kw)
    assert not reply["isError"], reply["structuredContent"].get("error")
    return reply["structuredContent"]


def start(dispatcher, batch=False, body=BODY):
    d, b = dispatcher
    b.asb.script = respond(body)
    call(d, "spawn", name="team", prompt="work", **({"assignments": PAIR} if batch else {}))
    return d


@pytest.mark.parametrize(
    "shape, budget",
    [
        ("wait", 2200),
        ("batch", 3500),
        ("save", 2100),
        ("extract", 2100),
        ("export", 2600),
        ("read", 3300),
        ("replay", 950),
    ],
)
def test_default_receipt_budget(dispatcher, shape, budget):
    d = start(dispatcher, batch=shape == "batch")
    # Two seconds were too few on a busy machine: one assignment still ran, and a running team has no latency yet.
    with long_waits(d):
        inbox = call(d, "wait", names=["team"], all=True, timeout=30, include_text=False)
    assert [row["name"] for row in inbox["ready"]] == ["team"]
    result = inbox
    if shape in ("save", "extract", "export", "read"):
        if shape == "export":
            with d.team.lock:
                row = d.team._load(d.team._path("team"))
                info = row["turns"][0]["settings"]["confirmed"]["team"]
                info["artifacts"] = d.team.artifacts.collect(row, "team", [], [("ok", b"ok")])
                d.team._save(row)
        options = {
            "read": {},
            "save": {"save_to": "result"},
            "extract": {"extract_files": True},
            "export": {"export_artifacts": True},
        }[shape]
        result = call(d, "result", name="team", **options)
    elif shape == "replay":
        args = dict(name="team", message="again", request_key="repeat")
        call(d, "send", **args)
        wait_ready(d, ["team"])
        result = call(d, "send", **args)
    encoded = json.dumps(result).encode()
    assert len(encoded) <= budget, (shape, len(encoded), list(result))
    for key in ("helper_diagnostics", "latency", "timing_scope"):
        assert f'"{key}"'.encode() not in encoded
    verbose = call(d, "result", name="team", verbose=True)
    assert "latency" in verbose and "timing_scope" in verbose
    if shape == "batch":
        assert len(verbose["helper_diagnostics"]) == 2


def test_capability_hints(dispatcher, tmp_path):
    d, _ = dispatcher
    write_catalog(
        tmp_path / "home",
        [dict(slug="gpt-6.2-astra", default_reasoning_level="low", supported_reasoning_levels=["low", "high"])],
    )
    cap = call(d, "capabilities")
    assert cap["models"][0]["catalog_effort_hint"] == "low"
    assert "catalog_default_effort" not in json.dumps(cap)
    cap = call(d, "capabilities", refresh=True)
    examples = " ".join(cap["return_formats"]["base64"])
    assert "=== FILE:" in examples and "(base64)" in examples
    assert '```base64 filename="' in examples and "path=" in examples and "file=" in examples
    for example in cap["return_formats"]["base64"]:
        assert extract_files(example) == [("hello.txt", b"Hi")]


def test_strict_artifacts(dispatcher, tmp_path):
    d = start(dispatcher)
    wait_ready(d, ["team"])
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        info = row["turns"][0]["settings"]["confirmed"]["team"]
        info["artifacts"] = d.team.artifacts.collect(row, "team", [], [("out/good", b"new"), ("out/zero", b"")])
        info["missing_outputs"] = ["out/missing"]
        d.team._save(row)
    args = dict(name="team", export_artifacts=True, strip_prefix="out", overwrite=True, dest="strict")
    target = tmp_path / "strict/good"
    target.parent.mkdir()
    target.write_bytes(b"old")
    for expected in (["good", "zero", "missing"], ["good"], ["good", "zero"], ["zero", "zero"]):
        refused = tool(d, "result", expected_files=expected, **args)
        assert refused["isError"] and "expected_files" in refused["structuredContent"]["error"]
        assert target.read_bytes() == b"old" and not (target.parent / "zero").exists()
    with d.team.lock:
        row["turns"][0]["settings"]["confirmed"]["team"].pop("missing_outputs")
        d.team._save(row)
    out = call(d, "result", expected_files=["zero", "good"], **args)
    assert len(out["written"]) == 2 and target.read_bytes() == b"new"


def test_wait_typo_and_ack(dispatcher):
    d = start(dispatcher, True)
    bad = tool(d, "wait", names=["left", "right", "typo"], timeout=0)
    assert bad["isError"]
    assert bad["structuredContent"]["valid_names"] == ["left", "right"]
    assert all(n in bad["structuredContent"]["error"] for n in ("left", "right", "typo"))
    deadline = time.monotonic() + 5
    while d.team.jobs and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not d.team.jobs
    call(d, "result", name="left")
    assert call(d, "list", compact=True)["agents"][0]["undelivered"]
    with wait_delivery():  # Failed transport flush must leave the result available.
        assert call(d, "result", name="left", ack=True)["acknowledged"]
    assert call(d, "result", name="left", ack=True)["acknowledged"]
    with long_waits(d):
        inbox = call(d, "wait", names=["team"], include_text=False, timeout=30)
    assert [p["name"] for p in inbox["ready"]] == ["right"]
    assert inbox["delivery"] == "collected"
    assert call(d, "list")["agents"][0]["undelivered"]
    blocked = call(d, "close", name="team")
    assert blocked["status"] == "unread_results" and blocked["next_call"] == inbox["ready"][0]["next_call"]
    assert blocked["next_call"]["arguments"]["name"] == "right"
    assert call(d, "result", **blocked["next_call"]["arguments"])["acknowledged"]
    assert call(d, "close", name="team")["status"] == "closed"


def test_batch_shapes(dispatcher):
    d = start(dispatcher, True)
    # A single member has a worker field. Check the aggregate after both finish.
    finish_batch(d, "team")
    preview = wait_ready(d, ["team"], all=True, include_text=False, verbose=True)[0]
    assert preview["first_line"] and "worker" not in preview
    assert {part["name"] for part in preview["assignments"]} == {"left", "right"}
    assert all(p["total_chars"] == len(BODY) and "chars" not in p for p in preview["assignments"])
    assert "(mixed)" not in call(d, "result", name="right")["requested"]
    sent = call(d, "send", name="right", message="new")
    assert sent["helpers"] == ["right"] and "left" not in json.dumps(sent)
    assert sent.get("effort_source") != "mixed"
    wait_ready(d, ["right"])


def test_last_successful_per_member(dispatcher):
    d = start(dispatcher, True)
    wait_ready(d, ["team"], all=True)
    dispatcher[1].asb.script = respond("updated")
    call(d, "send", name="left", message="again")
    wait_ready(d, ["left"])
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row["turns"].append(dict(turn=3, helpers=["right"], status="failed", text="draft", error_code="turn_timeout"))
        d.team._save(row)
    result = call(d, "result", name="team", last_successful=True)
    assert [(p["name"], p["turn"], p["text"]) for p in result["assignments"]] == [
        ("left", 2, "updated"),
        ("right", 1, BODY),
    ]
    assert tool(d, "result", name="team", last_successful=True, turn=2)["isError"]
    d.team.max_chars = 16
    limited = call(d, "result", name="team", last_successful=True)["assignments"]
    assert sum(len(p["text"]) for p in limited) == 16
    member = limited[-1]
    more = call(d, "result", name=member["name"], turn=member["turn"], offset=member["next_offset"])
    assert BODY.startswith(member["text"] + more["text"])


@pytest.mark.parametrize("options", [dict(offset=1), dict(limit=9999)])
def test_page_scope(dispatcher, options):
    d = start(dispatcher, body="a" * 4000)
    wait_ready(d, ["team"])
    page = call(d, "result", name="team", save_to="page", **options)
    assert page["save_scope"] == "page_only" and page["capped_at"] == 3000
    assert page["written"][0]["bytes"] == 3000
    assert call(d, "result", name="team", **options)["capped_at"] == 3000
    full = call(d, "result", name="team", save_to="full")
    assert full["save_scope"] == "full_answer" and "capped_at" not in full
    assert full["written"][0]["bytes"] == 4000


def test_cloud_age(dispatcher, monkeypatch):
    d, _ = dispatcher
    now = [100.0]
    monkeypatch.setattr(capability_cache, "time", Mock(monotonic=lambda: now[0]))
    probe = Mock(return_value=dict(quota=None, fork_sources=1, cloud_configs=dict(managed=False, offline=True)))
    monkeypatch.setattr(capability_cache, "_probe", probe)
    call(d, "capabilities", refresh=True)
    now[0] += 140
    probe.side_effect = RuntimeError()
    out = call(d, "capabilities", refresh=True)
    assert out["cloud_config_last_known"] == {
        "managed": {"state": "unavailable", "age_s": 140},
        "offline": {"state": "ready", "age_s": 140},
    }
    assert out["cloud_config_state"]["managed"] == "unknown"


def test_worker_counts(dispatcher):
    d = start(dispatcher, True)
    wait_ready(d, ["team"], all=True)
    with d.team.lock:
        row = d.team._load(d.team._path("team"))
        row.update(
            status="running",
            inflight={"2": ["left", "right", "third"]},
            helpers=["left", "right", "third"],
            helper_progress={"left": {"stage": "run"}, "right": {"stage": "fork"}, "third": {"stage": "queue"}},
        )
        d.team._save(row)
        d.team.job_workers[("team", 2)] = 3
    try:
        limits = call(d, "capabilities")["limits"]
        assert [limits[k] for k in ("running_now", "acquiring_now", "queued_now")] == [1, 1, 1]
        state = call(d, "list")["agents"][0]["assignment_status"]["third"]
        assert state["queue_estimate_s"] >= 0
        with pytest.raises(BridgeError, match="1 running, 1 acquiring, 1 queued"):
            d.team._room_for(6)
    finally:
        with d.team.lock:
            d.team.job_workers.clear()
            row.update(status="completed", inflight={})
            d.team._save(row)


def test_default_tool_budgets(dispatcher):
    """Bound complete MCP results, including serialized content and structured data."""
    d, b = dispatcher
    b.asb.script = respond("ok")

    def check(action, budget, **options):
        result = tool(d, action, **options)
        assert not result["isError"]
        size = len(json.dumps(result).encode())
        assert size <= budget, (action, size)
        return result["structuredContent"]

    # The field-path and effective-default additions are serialized in both MCP representations.
    # Section freshness and retry advice appear in both reply representations.
    verbose_path = len(', "verbose_requested": "ready[].settings.requested"')
    check("capabilities", 14000 + 2 * 650 + 1100 + 2 * verbose_path, refresh=True)
    check("spawn", 3000, name="team", prompt="hello")
    with long_waits(d):
        check("wait", 3200 + 3 * len(', "queued_ms": 0'), timeout=30)
    roster = check("list", 3200)["agents"][0]
    assert "preview" not in roster and roster["last_message_preview"] == "hello"
    check("list", 1700, compact=True)
    check("adopt", 2700, name="team")
    check("send", 2100, name="team", message="next")
    with long_waits(d):
        receipt = check("wait", 3400, timeout=30, include_text=False)
    assert receipt["delivery"] == "collected" and not receipt["pending"]
    item = receipt["ready"][0]
    assert item["completion_id"] and item["generation_id"] == roster["generation_id"]
    # A save now retains the projected delivery state and the applicable modes.
    # Keep the previous 2400-byte allowance for the rest of this MCP reply.
    delivery_state = dict(
        unread=True,
        undelivered=True,
        unread_turns=[2],
        unread_turn_count=1,
        first_read=dict(name="team", turn=2, offset=0),
        delivery_modes=[],
    )
    added = len(json.dumps(delivery_state)) + len(" delivery_modes=[]")
    saved = check("result", 2400 + added, name="team", save_to="text")
    assert {key: saved[key] for key in delivery_state} == delivery_state
    assert saved["written"] and saved["next_call"] == item["next_call"]
    assert check("result", 2400, **item["next_call"]["arguments"])["acknowledged"]
    assert check("close", 800, name="team")["status"] == "closed"


def test_failed_ack_does_not_collect(dispatcher):
    d = start(dispatcher)
    deadline = time.monotonic() + 5
    while d.team.jobs and time.monotonic() < deadline:
        time.sleep(0.01)
    with wait_delivery():
        assert call(d, "result", name="team", ack=True)["acknowledged"]
    assert call(d, "close", name="team")["undelivered"]
    assert call(d, "wait", names=["team"], timeout=0)["ready"][0]["text"] == BODY


def test_extract_and_page_scopes(dispatcher):
    d = start(dispatcher)
    wait_ready(d, ["team"])
    result = call(d, "result", name="team", extract_files=True, limit=1, save_to="head")
    assert (result["save_scope"], result["extract_scope"]) == ("page_only", "full_answer")
    assert [item["bytes"] for item in result["written"]] == [6, 1]
    refused = tool(d, "result", name="team", export_artifacts=True, offset=1)["structuredContent"]
    assert "offset" in refused["error"] and "worker_result" in refused["error"]


def test_ack_cannot_release_another_wait(dispatcher):
    d = start(dispatcher)

    def failed_ack():
        with wait_delivery():
            assert call(d, "result", name="team", ack=True)["acknowledged"]

    with wait_delivery() as flushed:
        assert wait_ready(d, ["team"])[0]["text"] == BODY
        Context().run(failed_ack)
        assert not call(d, "wait", names=["team"], timeout=0)["ready"]
        assert call(d, "list")["agents"][0]["undelivered"]
        flushed()
    assert not call(d, "list")["agents"][0]["undelivered"]
