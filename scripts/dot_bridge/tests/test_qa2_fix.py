# SPDX-License-Identifier: 0BSD
"""Round two blind QA, with scripted transports and no live credits."""

import logging
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor

import pytest
from test_agent_tools import long_waits
from test_cloud_review import FILES, spawn, wait
from test_cloud_review import client as client
from test_fix_f import finish_batch, tool, wait_ready
from test_round3_core import dispatcher as dispatcher
from test_round12_integrity import respond
from test_worker_plane import notif
from test_zero_setup import managed as managed

from dot_bridge import agents
from dot_bridge.agent_spec import worker_tool
from dot_bridge.errors import BridgeError

GOOD = "=== FILE: ok.txt ===\nfirst\n=== END FILE ===\n"


def call(d, action, name="pair", **kwargs):
    return tool(d, action, name=name, **kwargs)["structuredContent"]


@pytest.mark.parametrize("member_first", [True, False])
def test_mixed_batch(dispatcher, tmp_path, member_first):
    d, bundle = dispatcher

    def answer(thread, turn, text):
        if text == "slow":
            return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft")]
        return respond(GOOD)(thread, turn, text)

    bundle.asb.script = answer
    args = dict(assignments=[dict(name=n, prompt=n) for n in ("ok", "slow")], request_key="once", timeout_s=1)
    generation = call(d, "spawn", **args)["generation_id"]
    if member_first:
        assert wait_ready(d, ["ok"])[0]["status"] == "completed"
    # The poll deadline includes fork acquisition, unlike the one-second turn limit.
    finish_batch(d, "pair")
    result = tool(d, "wait", names=["pair"], all=True, timeout=d.team.max_wait)["structuredContent"]
    batch = result["ready"][0]
    if member_first:
        assert batch["name"] == "slow"
        batch = batch["batch_outcome"]
    assert not tool(d, "wait", timeout=0)["structuredContent"]["ready"]
    replay = call(d, "spawn", **args)
    assert replay["replayed"]
    refused = call(d, "result", save_to="blocked")
    assert not (tmp_path / "blocked").exists()
    assert call(d, "result", extract_files=True)["error_code"] == "partial_failure"
    assert not (tmp_path / "ok.txt").exists()
    saved = call(d, "result", save_to="report", allow_partial=True)
    files = call(d, "result", extract_files=True, allow_partial=True, expected_files=["ok.txt"])
    for view in (
        batch,
        call(d, "result", all=True),
        replay,
        saved,
        refused,
        files,
        tool(d, "list", compact=True)["structuredContent"]["agents"][0],
    ):
        assert view["status"] == view["error_code"] == "partial_failure" and view["error"]
        (failure,) = view["failed_members"]
        assert failure["name"] == "slow" and failure["error_code"] == "turn_timeout"
        assert failure["partial"] and failure["completion_id"] == f"{generation}:1:slow"
    assert "draft" in (tmp_path / "report").read_text()
    assert (tmp_path / "ok.txt").read_bytes() == b"first\n"
    follow = dict(message="slow", request_key="second", timeout_s=1)
    call(d, "send", **follow)
    finish_batch(d, "pair", turn=2)
    reply = tool(d, "wait", names=["pair"], timeout=2, all=True)["structuredContent"]
    assert not reply["pending"]
    # Every member of that follow-up timed out: the batch turn failed, with their shared code.
    replayed = call(d, "send", **follow)
    assert replayed["status"] == "failed" and replayed["error_code"] == "turn_timeout"


@pytest.mark.parametrize(
    "tail", ["=== FILE broken.txt ===\nsecond", "== file: b ===", "=== END  FILE ===", "=== FILE ==="]
)
def test_suspicious_tail(dispatcher, tmp_path, tail):
    d, b = dispatcher
    b.asb.script = respond(GOOD + tail)
    call(d, "spawn", prompt="go")
    wait_ready(d, ["pair"])
    assert call(d, "result", extract_files=True)["error_code"] == "result_file_refused"
    assert not (tmp_path / "ok.txt").exists()


def test_expected_manifest(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = respond(GOOD)
    call(d, "spawn", prompt="go")
    wait_ready(d, ["pair"])
    for names in (["other"], ["ok.txt", "other"]):
        assert call(d, "result", extract_files=True, expected_files=names)["code"] == "result_file_refused"
        assert not (tmp_path / "ok.txt").exists()
    assert call(d, "result", extract_files=True, expected_files=["ok.txt"])["written"]


def test_pending_pins(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = respond(GOOD)
    call(d, "spawn", prompt="go")
    first = wait_ready(d, ["pair"])[0]
    gate = threading.Event()
    b.asb.script = lambda *a: (gate.wait(5), respond("new")(*a))[1]
    try:
        call(d, "send", message="new")
        call(d, "send", message="queued")
        for options in ({"save_to": "stale"}, {"extract_files": True}):
            pending = call(d, "result", **options)
            assert pending["pending_turns"] == [2, 3] and not pending["written"]
            assert pending["next_call"]["tool"] == "worker_wait"
        assert not (tmp_path / "stale").exists() and not (tmp_path / "ok.txt").exists()
        for i, pin in enumerate(
            [dict(turn=1), dict(last_completed=True), dict(expected_completion_id=first["completion_id"])]
        ):
            saved = call(d, "result", save_to=f"pin{i}", **pin)
            assert saved["turn"] == 1 and saved["completion_id"] == first["completion_id"]
    finally:
        gate.set()
    wait_ready(d, ["pair"], n=2, all=True)
    assert call(d, "result", expected_completion_id=first["completion_id"])["turn"] == 1
    for action, kwargs in [("result", {}), ("send", dict(message="no")), ("close", {})]:
        assert call(d, action, expected_generation_id="wrong", **kwargs)["code"] == "generation_mismatch"
    assert call(d, "result", turn=2, expected_completion_id=first["completion_id"])["code"] == "completion_mismatch"


def test_zero_offset(dispatcher, tmp_path):
    d, b = dispatcher
    b.asb.script = respond("x" * 4200)
    call(d, "spawn", prompt="go")
    wait_ready(d, ["pair"])
    call(d, "result", save_to="full", offset=0)
    assert (tmp_path / "full").stat().st_size == 4200


@pytest.mark.parametrize("close_first", [True, False])
def test_close_race(dispatcher, monkeypatch, close_first):
    d, _ = dispatcher
    entered, release = threading.Event(), threading.Event()
    ran = []

    def hold(bundle, row, prompt, *args):
        ran.append(prompt)
        entered.set()
        release.wait(5)
        raise CancelledError

    monkeypatch.setattr(d.team, "_run_dots", hold)
    call(d, "spawn", prompt="initial")
    try:
        assert entered.wait(2)
        with ThreadPoolExecutor(2) as pool:
            first, second = ("close", "send") if close_first else ("send", "close")

            # Reserve both requests in the specified wire order, then run the clients concurrently.
            ready = threading.Barrier(2)

            def submit(request_id, action):
                arguments = {"name": "pair"}
                if action == "send":
                    arguments["message"] = "next"
                params = {"name": worker_tool(action), "arguments": arguments}
                message = {"id": request_id, "method": "tools/call", "params": params}
                admission = d.admit_tool(request_id, params, "")

                def run():
                    ready.wait(timeout=3)
                    return d.handle_message(message, admitted=admission)["result"]["structuredContent"]

                return pool.submit(run)

            a = submit(1, first)
            b = submit(2, second)
            one, two = a.result(), b.result()
        if close_first:
            assert two["code"] == "worker_closing"
        else:
            assert two["dropped_turns"] == [one["turn"]]
        assert call(d, "send", message="post-close")["code"] == "worker_closing"
    finally:
        release.set()
    wait_ready(d, ["pair"], all=True)
    assert ran == ["initial"]


def test_unread_and_receipts(client, managed):
    spawn(client)
    for _, thread, _ in list(client.team.jobs.values()):
        if thread.ident:
            thread.join(2)
    for _ in range(100):
        if tool(client, "list")["structuredContent"]["agents"][0]["unread"]:
            break
        threading.Event().wait(0.03)
    close = call(client, "close", "ci")
    assert close["status"] == "unread_results"
    assert call(client, "send", "ci", message="no")["code"] == "worker_closing"
    assert wait(client)["text"]
    receipt = call(client, "close", "ci")
    assert receipt["status"] == "closed" and receipt["container"] == "stopped"
    assert call(client, "close", "ci") == receipt


def test_unknown_close(dispatcher):
    # A name that never existed is refused like worker_send's unknown name, never success-shaped.
    refused = tool(dispatcher[0], "close", name="never-existed")
    assert refused["isError"] and refused["structuredContent"]["code"] == "unknown_id"
    assert "Check worker_list" in refused["structuredContent"]["error"]


def test_interrupt_guidance(dispatcher, monkeypatch):
    d, _ = dispatcher
    entered, release = threading.Event(), threading.Event()

    def run(bundle, row, prompt, assignments, stop, *args):
        if prompt == "first":
            entered.set()
            stop.wait(4)
            row["_diagnostics"] = {"pair": dict(next_call=dict(tool="worker_close"), retry_safe=True)}
            raise CancelledError
        release.wait(5)
        return "done", None, {}, None, None

    call(d, "spawn", prompt="establish history")
    wait_ready(d, ["pair"])
    monkeypatch.setattr(d.team, "_run_dots", run)
    call(d, "send", message="first")
    try:
        assert entered.wait(2)
        call(d, "send", message="replace", interrupt=True)
        page = wait_ready(d, ["pair"])[0]
        assert page["next_call"] == dict(
            tool="worker_wait", arguments=dict(names=["pair"], expected_generation_id=page["generation_id"])
        )
        assert not page["retry_safe"] and page["later_turns"] == [3]
    finally:
        release.set()


def test_transport_probe(client, managed, monkeypatch):
    rpc = managed.asb.unary
    probes = []
    writes = []

    def slow(method, *args, **kwargs):
        if method.endswith("ReadDirectory"):
            probes.append(method)
            if len(probes) < 2:
                raise BridgeError("not ready", code="cloud_env_offline")
        if method.endswith("WriteFile"):
            writes.append(len(probes))
        return rpc(method, *args, **kwargs)

    monkeypatch.setattr(managed.asb, "unary", slow)
    spawn(client, files=FILES)
    assert wait(client)["status"] == "completed"
    assert writes == [2, 2]


def test_effort(dispatcher):
    d, _ = dispatcher
    d.team.default_effort = "high"
    args = [dict(name=k, prompt=k, effort=e) for k, e in (("a", "low"), ("b", "medium"))]
    assert call(d, "spawn", assignments=args)["effort_source"] == "requested"
    assert "mixed" in wait_ready(d, ["pair"], all=True)[0]["requested"]
    call(d, "send", "b", message="more")
    assert "/medium (requested)" in wait_ready(d, ["pair"])[0]["requested"]


@pytest.mark.parametrize(("args", "bounds"), [({"timeout_s": 0}, "1 to 1800"), ({"assignments": []}, "1 to 4")])
def test_ranges(dispatcher, args, bounds):
    assert bounds in call(dispatcher[0], "spawn", prompt="go", **args)["error"]


def test_refusal_log(dispatcher, caplog):
    caplog.set_level(logging.DEBUG, logger="dot_bridge.analytics")
    call(dispatcher[0], "spawn", prompt=" ")
    assert "worker failure" not in caplog.text
    assert any("refus" in r.message and r.levelno == logging.DEBUG for r in caplog.records)


def test_retry_hint():
    fields = {name: fields for name, _, fields, *_ in agents.specs(lambda *args: args, None)}
    assert (
        "request_key" in fields["worker_send"] and "lost reply" in fields["worker_spawn"]["request_key"]["description"]
    )


def test_close_during_send_admission(dispatcher, monkeypatch):
    from dot_bridge.mcp_stdio import CallContext

    d, _ = dispatcher
    call(d, "spawn", prompt="start")
    wait_ready(d, ["pair"])
    entered, release = threading.Event(), threading.Event()
    original = d.team._request_hash

    def pause(*args):
        entered.set()
        release.wait(5)
        return original(*args)

    monkeypatch.setattr(d.team, "_request_hash", pause)
    ctx = CallContext("2", None, threading.Event(), lambda *args: None, d.profile_ctx)
    with ThreadPoolExecutor(2) as pool:
        sending = pool.submit(d.team.call, "send", dict(name="pair", message="stale", request_key="key"), ctx)
        try:
            assert entered.wait(2)
            assert pool.submit(d.team.call, "close", dict(name="pair"), ctx).result(2)["status"] == "closed"
        finally:
            release.set()
        with pytest.raises(BridgeError) as exc:
            sending.result()
    assert exc.value.code == "closed_generation" and exc.value.details["next_call"] is None


def test_old_partial_batch_is_not_replayed_as_success(dispatcher, tmp_path):
    d, _ = dispatcher
    args = dict(assignments=[dict(name=n, prompt=n) for n in ("one", "two")], request_key="once")
    call(d, "spawn", **args)
    wait_ready(d, ["pair"], all=True)
    with d.team.lock:
        row = d.team._load(d.team._path("pair"))
        t = row["turns"][0]
        t["settings"]["confirmed"]["one"].update(status="completed", text_complete=False, partial=True)
        t["parts"]["one"] = "draft"
        t["text"] = "old failure label"
        d.team._save(row)
    assert call(d, "spawn", **args)["status"] == "partial_failure"
    page = call(d, "result")
    assert page["error_code"] == "partial_failure"
    assert call(d, "result", "one")["error_code"] == "stream_lost"
    call(d, "result", save_to="partial", allow_partial=True)
    assert "draft" in (tmp_path / "partial").read_text()


def test_wait_delivery_before_close(dispatcher):
    from dot_bridge.agents import wait_delivery

    d, _ = dispatcher
    call(d, "spawn", prompt="go")
    with wait_delivery():
        wait_ready(d, ["pair"])
        assert call(d, "close")["status"] == "unread_results"
    assert call(d, "close")["status"] == "unread_results"
    assert call(d, "close", discard_unread=True)["status"] == "closed"


def test_single_assignment_timeout(dispatcher):
    d, b = dispatcher
    b.asb.script = lambda thread, turn, prompt: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="draft")
    ]
    call(d, "spawn", assignments=[dict(name="slow", prompt="slow")], timeout_s=1)
    # The turn timer starts after acquisition. Wait for its terminal receipt.
    finish_batch(d, "pair")
    with long_waits(d):
        aggregate = tool(d, "wait", names=["pair"], timeout=30, all=True)["structuredContent"]["ready"][0]
    assert aggregate["status"] == "failed" and aggregate["error_code"] == "turn_timeout"
    own = call(d, "result", "slow", expected_completion_id=aggregate["failed_members"][0]["completion_id"])
    assert own["error_code"] == "turn_timeout" and own["text"] == "draft"
    assert aggregate["completion_id"] != own["completion_id"]


def test_transport_deadline(client, managed, monkeypatch):
    import time
    from types import SimpleNamespace

    from dot_bridge import input_staging

    # Consume the connection budget only after the verified container answers.
    probed = threading.Event()
    start = time.monotonic()
    clock = SimpleNamespace(time=time.time, monotonic=lambda: start + int(probed.is_set()))
    monkeypatch.setattr(input_staging, "time", clock)
    monkeypatch.setattr(input_staging, "CONNECT_S", 0.2)
    original = managed.asb.unary
    writes = []

    def unavailable(method, *args, **kwargs):
        if method.endswith("ReadDirectory"):
            probed.set()
            raise BridgeError("offline", code="cloud_env_offline")
        if method.endswith("WriteFile"):
            writes.append(method)
        return original(method, *args, **kwargs)

    monkeypatch.setattr(managed.asb, "unary", unavailable)
    spawn(client, files=FILES)
    page = wait(client)
    assert probed.is_set()
    assert not writes and page["error_code"] == "input_upload_failed"
    assert "workspace transport" in page["error"]
