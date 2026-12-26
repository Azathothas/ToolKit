# SPDX-License-Identifier: 0BSD
"""Offline dispatcher regressions for worker QA16 and QA17."""

import hashlib
import json
import threading
from concurrent.futures import CancelledError

import pytest
from test_fix20_g2b import BODY, call
from test_fix21_k3 import until
from test_fix_f import finish_batch, server, tool, wait_ready
from test_fork_batch_isolation import LostReplyAsb
from test_fork_batch_isolation import settle_now as settle_now
from test_qa_blind_fixes import make_bundle, write_catalog
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond

from dot_bridge import capability_cache, worker_plane

SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.2-astra"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def answer(dispatcher, response, **kwargs):
    d, b = dispatcher
    b.asb.script = respond(response)
    call(d, "spawn", name="w", prompt="work", **kwargs)
    finish_batch(d, "w")
    return d


def test_exact_copy(dispatcher, tmp_path):
    data = {"edge": "\u03c0\r\n\r\nend".encode(), "empty": b""}
    (tmp_path / "in").mkdir()
    response = ""
    for name, raw in data.items():
        (tmp_path / "in" / name).write_bytes(raw)
        response += f"=== FILE: {name} ===\n@input in/{name}\n=== END FILE ===\n"
    d = answer(dispatcher, response, files=["in/edge", "in/empty"])
    assert call(d, "result", name="w", verbose=True)["request_kind"] == "spawn"
    (tmp_path / "in/edge").write_text("changed")
    call(d, "result", name="w", extract_files=True, dest="copy")
    assert {n: (tmp_path / "copy" / n).read_bytes() for n in data} == data
    r = call(
        d,
        "result",
        name="w",
        extract_files=True,
        dest="verified",
        expected_files=list(data),
        expected_sha256={n: sha(raw) for n, raw in data.items()},
    )
    assert r["manifest_checked"] and r["artifact_validation"] == "digest_verified"


def test_wrong_digest_is_atomic(dispatcher, tmp_path):
    d = answer(dispatcher, BODY + "\n=== FILE: empty ===\n\n=== END FILE ===")
    (tmp_path / "hello.txt").write_text("keep")
    args = dict(
        name="w", extract_files=True, overwrite=True, save_to="answer", ack=True, expected_files=["hello.txt", "empty"]
    )
    r = tool(d, "result", **args, expected_sha256={"empty": sha(b"")})
    assert r["isError"] and r["structuredContent"]["error_code"] == "file_digest_mismatch", r
    assert (tmp_path / "hello.txt").read_text() == "keep"
    assert not (tmp_path / "empty").exists() and not (tmp_path / "answer").exists()
    assert call(d, "list")["agents"][0]["unread"]
    out = call(d, "result", **args, expected_sha256={"empty": sha(b"\n")})
    assert out["sha256_checked"] == ["empty"] and out["artifact_validation"] == "block_format"


def test_scope(dispatcher):
    d = answer(dispatcher, BODY)
    r = call(d, "result", name="w", extract_files=True, expected_files=["hello.txt"])
    assert r["manifest_checked"] and r["artifact_validation"] == "block_format"


def test_wrong_path(dispatcher):
    d = answer(dispatcher, "=== FILE: x ===\n@input x\n=== END FILE ===", files=[dict(path="in/x", content="hi")])
    assert tool(d, "result", name="w", extract_files=True)["isError"]


def catalog(tmp_path):
    write_catalog(
        tmp_path / "home",
        [
            dict(
                slug=m,
                supported_reasoning_levels=["low", "medium"],
                context_window=272000,
                max_context_window=872000 if m != "small" else 300000,
            )
            for m in (ASTRA, SOL, "small", *(f"m{i}" for i in range(8)))
        ],
    )


def test_first_capabilities(dispatcher, tmp_path, monkeypatch):
    catalog(tmp_path)
    monkeypatch.setattr(
        capability_cache,
        "capability_snapshot",
        lambda *a, **kw: dict(quota=None, cloud_configs={}, cache={"refreshing": True}, fork_sources=None),
    )
    c = call(dispatcher[0], "capabilities")
    assert c["status"] == "ready" and not c.get("next_call") and c["unknown"]
    c = call(dispatcher[0], "capabilities", refresh=True)
    assert c["model_windows"][SOL] == [272000, 272000, 258400, 258400]
    assert c["model_windows"]["small"] == [272000, 300000, 285000, 258400]
    assert c["model_windows"][ASTRA] == [272000, 872000, 828400, 258400]
    assert "estimate" in c["defaults"]["context_window"]["effective"]


def test_model_clamp(dispatcher, tmp_path):
    catalog(tmp_path)
    d, _ = dispatcher
    r = call(
        d,
        "spawn",
        assignments=[
            dict(name="a", prompt="a", model=ASTRA),
            dict(name="s", prompt="b", model=SOL, context_window=872000),
        ],
    )
    assert r["windows"]["s"]["resolved"] == 272000
    assert r["windows"]["s"]["clamped_from"] == 872000
    assert r["windows"]["s"]["estimated_effective"] == 258400
    assert r["windows"]["a"]["resolved"] == 872000
    wait_ready(d, ["a-batch"], all=True)
    assert tool(d, "spawn", name="bad", prompt="work", model="small", context_window=300001)["isError"]


def test_descriptions(dispatcher):
    d, _ = dispatcher
    listing = d.handle_message({"id": 2, "method": "tools/list"})["result"]
    desc = {t["name"]: t["description"] for t in listing["tools"]}
    assert len(desc) == 8 and len(json.dumps(listing).encode()) < 8192
    assert "extract_files" not in desc["worker_spawn"]
    assert all(len(v.split()) >= 5 for v in desc.values()), desc
    assert "exact attached path" in call(d, "capabilities", refresh=True)["return_formats"]["image_copy"]


def test_silence(dispatcher):
    d, b = dispatcher
    b.asb.script = lambda *_: []
    call(d, "spawn", name="w", prompt="work", timeout_s=3)
    until(lambda: "w" in d.team._activity and "w" in d.team._activity["w"].last)
    stream = d.team._activity["w"]
    with stream.changes.condition:
        stream.last["w"] -= 61
    r = call(d, "list", compact=True)["agents"][0]
    assert r["status"] == "running" and r["stream_status"] == "no_events"
    stream.add("w", "event", "usage")
    assert "stream_status" not in call(d, "list")["agents"][0]
    call(d, "close", name="w", discard_unread=True)


def redirect(tmp_path, monkeypatch, asb, **kwargs):
    d = server(tmp_path, make_bundle(asb), allow_codex=False, result_root=tmp_path)
    original = worker_plane.WorkerPool.acquire
    entered = threading.Event()

    def queued(*a, **kw):
        if not entered.is_set():
            entered.set()
            assert worker_plane.worker_startup.get().stop.wait(6)
            raise CancelledError
        return original(*a, **kw)

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire", queued)
    call(d, "spawn", name="w", prompt="work", timeout_s=3)
    assert entered.wait(5)
    call(d, "send", name="w", message="instead", timeout_s=3, interrupt=True, **kwargs)
    return d


def test_cancelled_advice(tmp_path, monkeypatch):
    b = LostReplyAsb()
    b.script = lambda *_: []
    d = redirect(tmp_path, monkeypatch, b)
    try:
        until(lambda: b.added)
        page = call(d, "result", name="w", turn=1, ack=True)
        assert page["status"] == "cancelled" and "pending" not in page["suggested_action"]
    finally:
        d.close()


@pytest.mark.parametrize("key", ["once", None])
def test_retry_redirect(tmp_path, monkeypatch, settle_now, key):
    b = LostReplyAsb()
    b.commit_lost = 1
    d = redirect(tmp_path, monkeypatch, b, **({"request_key": key} if key else {}))
    try:
        wait_ready(d, ["w"], n=2)
        r = call(d, "result", name="w", turn=2, verbose=True, ack=True)
        assert r["error_stage"] == "fork" and not b.added
        assert r["retry_safe"] and r["retryable"] and r["retry_after_ms"] > 0, r
        args = r["next_call"]["arguments"]
        if key:
            assert r["request_key_reusable"]
            args["request_key"] = key
        assert args["request_key"]
        assert args["message"] == "instead"
        call(d, "send", **args)
        wait_ready(d, ["w"])
        assert len(b.added) == 1
    finally:
        d.close()


def test_cleanup_after_close(tmp_path, monkeypatch, settle_now):
    b = LostReplyAsb()
    b.commit_lost = 1
    d = server(tmp_path, make_bundle(b), allow_codex=False, result_root=tmp_path)
    try:
        call(d, "spawn", name="w", prompt="work", timeout_s=3)
        wait_ready(d, ["w"])
        closed = call(d, "close", name="w", discard_unread=True)
        assert closed["name_free"] and closed["remote_archive"] == "ambiguous"
        pending = call(d, "list")
        assert not pending["agents"] and pending["fork_cleanup"]
        pool = d.team._pool
        assert not pool.forks.unsettled() and not b.archived
        call(d, "spawn", name="w", prompt="new")
        wait_ready(d, ["w"])
        b.meta.pop(b.lost_ids[0])
        clock = pool.clock
        monkeypatch.setattr(pool, "clock", lambda: clock() + 120)
        pool.janitor_pass()
        assert not call(d, "list").get("fork_cleanup")
        assert not set(b.lost_ids) & set(b.archived)
    finally:
        d.close()


def test_catalog_standard_above_bridge_limit(dispatcher, tmp_path):
    write_catalog(tmp_path / "home", [dict(slug=SOL, context_window=500000, max_context_window=872000)])
    d, _ = dispatcher
    c = call(d, "capabilities")
    model = c["models"][0]
    assert model["context_window"] == 272000
    assert model["max_context_window"] == 272000
    assert model["estimated_effective_at_max"] == 258400
    for name, options, original in [("standard", dict(context_window="default"), 500000), ("maximum", {}, 872000)]:
        r = call(d, "spawn", name=name, model=SOL, prompt="work", **options)
        assert r["windows"][name]["resolved"] == 272000
        assert r["windows"][name]["clamped_from"] == original
        wait_ready(d, [name])


@pytest.mark.parametrize("action", ["clear", "expire", "receipt", "retries"])
def test_cleanup_lifetime(tmp_path, monkeypatch, settle_now, action):
    b = LostReplyAsb()
    b.commit_lost = 1
    d = server(tmp_path, make_bundle(b), allow_codex=False, result_root=tmp_path)
    try:
        call(d, "spawn", name="w", prompt="work", timeout_s=3)
        wait_ready(d, ["w"])
        closed = call(d, "close", name="w", discard_unread=True)
        pool = d.team._pool
        journal = pool.forks
        clock = pool.clock
        (ref,) = journal.due(clock() + 120)
        if action == "clear":
            for gen, count in [("wrong", 0), (closed["generation_id"], 1)]:
                r = call(d, "close", name="w", expected_generation_id=gen, clear_fork_cleanup=True)
                assert r["fork_lookups_cleared"] == count
        elif action == "receipt":
            journal.finish_dispatch(ref, made=b.lost_ids[0])
        for i in range(1, 7):
            now = clock() + (3700 if action == "expire" else i * 240)
            monkeypatch.setattr(pool, "clock", lambda now=now: now)
            monkeypatch.setattr(journal, "clock", lambda now=now: now)
            pool.janitor_pass()
        assert not call(d, "list").get("fork_cleanup")
        assert not journal.due(now)
        assert b.archived == (b.lost_ids if action == "receipt" else [])
        if action == "retries":
            assert journal.entry(ref)["reason"] == "lookup_exhausted"
    finally:
        d.close()
