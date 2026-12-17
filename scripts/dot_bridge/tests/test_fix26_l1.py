# SPDX-License-Identifier: 0BSD
"""Offline regressions for R25 and the 0.1.7 upgrade path."""

import io
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_cloud_review import client as client
from test_cloud_review import spawn
from test_cloud_worker_env import FakeAsb as Cloud
from test_cloud_worker_env import ready_config
from test_fix19_fd import binaries as binaries
from test_fix22_g7 import snapshot as snapshot
from test_fix25_history import THREAD, TURN, answer, entry, pages
from test_fix25_instructions import MODEL, OPTIONS, acquire, ask, scripted
from test_fix25_unsubmitted import CTX
from test_fix25_unsubmitted import team as team
from test_provider_bridge import harness as harness
from test_worker_plane import FakeAsb, FakeBackend, done, drain, make_pool, notif, tool_req
from test_zero_setup import managed as managed

from dot_bridge import agent_spec, cloud_env
from dot_bridge import cloud_worker_env as cloud
from dot_bridge import post_install as post
from dot_bridge import provider_bridge as pb
from dot_bridge.activity import Steering
from dot_bridge.asb import AsbClient, scoped_items
from dot_bridge.errors import BridgeError

PATH = "/v1/responses"
QUEUED = "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_QUEUED"


@pytest.mark.parametrize("shape", ["empty", "queued", "mismatch", "nested"])
def test_pin_before_stream(tmp_path, shape):
    a = FakeAsb()
    p = make_pool(tmp_path, FakeBackend(), a)

    def submit(t, text, **kw):
        for v in ("older", "mine"):
            a.feed(t).put(notif("itemAgentMessageDelta", threadId=t, turnId=v, delta=v))
            a.feed(t).put(done(t, v))
        a.listed_turns[t] = [
            dict(id="mine", status="in_progress", clientUserMessageId=kw.get("client_user_message_id"))
        ]
        rpc = Mock()
        rpc.unary.return_value = {
            "empty": {},
            "queued": dict(admissionOutcome=QUEUED, turn=dict(id="older")),
            "nested": dict(admissionOutcome=QUEUED, queuedSubmission=dict(clientUserMessageId="other")),
            "mismatch": dict(clientUserMessageId="other", turn=dict(id="older")),
        }[shape]
        return AsbClient.add_user_message(rpc, t, text, **kw)

    a.add_user_message = submit
    try:
        s = acquire(p, "ZEBRA")
        assert ask(s) == "mine"
        assert s.confirmed["instructions"] == "unverified"
        assert not a.interrupts
    finally:
        p.close()


@pytest.mark.parametrize("headers", [{"Idempotency-Key": "once"}, {"session-id": "s", "turn-id": "t"}])
def test_uncertain_repeat(harness, headers):
    a = harness.asb
    add = a.add_user_message

    def submit(t, text, **kw):
        add(t, text, **kw)
        return {}

    a.add_user_message = submit

    def request():
        return harness.post(PATH, dict(model=MODEL, input="job", instructions="ZEBRA"), headers)

    first = request()
    assert first.status_code >= 400 and "may have run" in first.text
    a.add_user_message = add
    row = a.added[0]
    a.listed_turns[row["thread"]] = [
        dict(
            id=row["turn"],
            status="completed",
            clientUserMessageId=row["client_user_message_id"],
            items=[{"agentMessage": {"text": "recovered"}}],
        )
    ]
    second = request()
    assert second.status_code == 200 and "recovered" in second.text and len(a.added) == 1


@pytest.mark.parametrize("view", ["STRING2_SUMMARY", "STRING_NOT_LOADED"])
def test_partial_view(view):
    a = object.__new__(AsbClient)
    head = answer("FIRST")
    tail = {"item": {"agentMessage": {"id": "last", "text": "TAIL"}}}
    a.list_turns = lambda *x, **k: {
        "turns": [
            dict(
                id=TURN,
                status="completed",
                itemsView={"string2": "TURN_ITEMS_VIEW_" + view},
                items={"values": [head["item"]]},
            )
        ]
    }
    a.list_items = pages([head, *map(entry, range(206)), tail], size=100).list_items
    assert a._try_recover_completed_turn(THREAD, TURN, propagate_error=True, verify_history=True)[1] == "FIRSTTAIL"
    assert a.list_items.call_count == 3
    a.list_items = pages([answer("CONFLICT")]).list_items
    with pytest.raises(BridgeError):
        a._try_recover_completed_turn(THREAD, TURN, propagate_error=True, verify_history=True)


@pytest.mark.parametrize(
    "page",
    [
        dict(items=[answer("A"), answer("B")]),
        dict(items=[answer("A")], nextCursor=0),
        dict(items=[answer("A")], nextCursor=False),
        dict(items=[dict(answer("X"), turnId="else")]),
        dict(items=[{"itemId": "c1", "item": {"text": "x"}}]),
    ],
)
def test_broken_history(page):
    with pytest.raises(BridgeError):
        scoped_items(Mock(list_items=Mock(side_effect=[dict(items=[entry(1)], nextCursor="a"), page])), THREAD, TURN)


def test_retained_wrong_receipt(tmp_path):
    a = FakeAsb()
    scripted(a)
    p = make_pool(tmp_path, FakeBackend(), a)
    try:
        s = acquire(p, "ZEBRA")
        assert ask(s) == "ZEBRA"
        add = a.add_user_message

        def wrapper(t, text, **kw):
            got = add(t, text, **kw)
            rpc = Mock()
            rpc.unary.return_value = dict(got, clientUserMessageId="wrong")
            return AsbClient.add_user_message(rpc, t, text, **kw)

        a.add_user_message = wrapper
        with pytest.raises(BridgeError):
            ask(s)
    finally:
        p.close()


def test_terminal_compaction(tmp_path):
    a = FakeAsb()
    held = scripted(a)
    p = make_pool(tmp_path, FakeBackend(), a)
    answer = a.script

    def snapshot(t, v, x):
        events = answer(t, v, x)
        events[-1]["result"]["notification"]["turnCompleted"]["params"]["turn"]["items"] = {
            "values": [{"contextCompaction": {"id": "c"}}]
        }
        held.clear()
        return events

    a.script = snapshot
    try:
        s = acquire(p, "ZEBRA")
        assert ask(s) == "ZEBRA"
        a.script = answer
        assert ask(s) == "ZEBRA"
        assert s.confirmed["instructions"] == "message"
    finally:
        p.close()


@pytest.fixture
def active_turn(tmp_path):
    asb = FakeAsb()
    asb.script = lambda *_: []
    pool = make_pool(tmp_path, FakeBackend(), asb)
    session = acquire(pool, "ZEBRA" + "x" * 60000)

    def start(override=None):
        handle = session.start_turn("work", developer_instructions=override, **OPTIONS)
        control = Steering()
        control.bind(handle)
        calls = []

        def steer(thread, text, **fields):
            calls.append(fields)
            return dict(
                turn=dict(id=handle.turn_id), admissionOutcome="ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STEERED"
            )

        asb.add_user_message = steer
        return handle, control, calls

    try:
        yield start
    finally:
        pool.close()


def test_lost_steer(active_turn):
    import time

    handle, control, calls = active_turn()
    asb = handle.session.pool.asb
    thread = handle.session.thread_id
    asb.listed_turns[thread] = [dict(id=handle.turn_id, status="in_progress")]
    asb.feed(thread).put(BridgeError("read failed", code="upstream_unavailable"))
    end = time.monotonic() + 2
    while not handle._driver._reader_lost and time.monotonic() < end:
        time.sleep(0.005)
    assert handle._driver._reader_lost
    assert control.send("extra") == "steered"
    assert "ZEBRA" in calls[0]["developer_instructions"]
    handle._driver._reattach()
    asb.feed(thread).put(done(thread, handle.turn_id))
    drain(handle)


def test_one_steer_per_compaction(active_turn):
    handle, control, calls = active_turn()
    handle._driver._on_compacted()
    for text in ("one", "two", "three"):
        assert control.send(text) == "steered"
    assert [bool(fields.get("developer_instructions")) for fields in calls] == [True, False, False]


def test_override(active_turn):
    handle, control, calls = active_turn("OTTER")
    pool = handle.session.pool
    expected = pool.effective_instructions("OTTER")
    assert pool.asb.added[-1]["developer_instructions"] == expected
    handle._driver._on_compacted()
    assert control.send("more") == "steered"
    assert calls[-1]["developer_instructions"] == expected


def test_no_usage(tmp_path):
    a = FakeAsb()
    scripted(a)
    p = make_pool(tmp_path, FakeBackend(), a)
    answer = a.script
    a.script = lambda t, v, x: [
        notif(
            "threadTokenUsageUpdated",
            threadId=t,
            turnId=v,
            tokenUsage={"last": {"inputTokens": 800, "outputTokens": 20}},
        ),
        notif("threadCompacted", threadId=t, turnId=v),
        *answer(t, v, x),
    ]
    try:
        s = acquire(p, "ZEBRA" + "x" * 60000)
        assert ask(s) == "ZEBRA"
        a.script = answer
        for _i in range(3):
            assert ask(s) == "ZEBRA"
        assert [bool(i["developer_instructions"]) for i in a.added] == [True, True, False, False]
    finally:
        p.close()


def test_chat_rule_reaches_tool_and_next_turn(harness):
    h = harness
    a = h.asb
    a.script = lambda t, v, x: [tool_req(t, v, "w1", "get_weather", {})]
    a.on_tool = lambda t, v, *x: [notif("itemAgentMessageDelta", threadId=t, turnId=v, delta="done"), done(t, v)]
    tools = [dict(type="function", function=dict(name="get_weather", parameters=dict(type="object")))]
    messages = [dict(role="system", content="ZEBRA"), dict(role="user", content="ask")]

    def post():
        return h.post("/v1/chat/completions", dict(model=MODEL, messages=messages, tools=tools), {"session-id": "chat"})

    r = post()
    call = r.json()["choices"][0]["message"]["tool_calls"][0]
    messages[0]["content"] = "OTTER"
    messages.extend(
        [
            dict(role="assistant", content=None, tool_calls=[call]),
            dict(role="tool", tool_call_id=call["id"], content="12C"),
        ]
    )
    r = post()
    assert r.status_code == 200 and r.headers["x-dot-bridge-instructions"] == "unverified"
    assert len(a.responses) == 1 and len(a.added) == 1 and not a.interrupts
    output = a.responses[0][2]
    assert "12C" in output and "client changed" in output and output.count("OTTER") == 1
    scripted(a)
    messages.extend([dict(role="assistant", content="done"), dict(role="user", content="which rule?")])
    next_reply = post()
    assert next_reply.status_code == 200 and "OTTER" in next_reply.text
    assert a.added[-1]["developer_instructions"].count("OTTER") == 1 and len(a.forks) == 1


def test_p1_batch(team):
    a, r = team
    r.update(
        helpers=["a", "b"],
        status="running",
        turns=[],
        submissions={"1": {m: dict(state="prepared", request_key="batch") for m in ["a", "b"]}},
        requests=["batch"],
        captures={"1": {m: dict(paths=["f"]) for m in ["a", "b"]}},
    )
    record = a._recover_turn(r, 1, {}, r["helpers"])
    a._store_recovery(r, record)
    assert r["status"] == "interrupted"
    a._save(r)
    with pytest.raises(BridgeError) as error:
        a._result("job", None, dict(export_artifacts=True, allow_partial=True), CTX)
    assert error.value.details["next_call_template"]["tool"] == "agent_spawn"
    assert error.value.details["written"] == []


@pytest.mark.parametrize(
    "name", [None, "shell", "mcp__calendar__read", "web_search", "environment_management", "namespace"]
)
def test_client_first(name):
    from dot_bridge.worker_plane import SUBAGENT_CLIENT_PREAMBLE

    tools = [dict(type="function", name=name, parameters={"type": "object"})] if name else []
    if name == "namespace":
        tools = [dict(type="namespace", name="environment_management", tools=tools)]
    req = pb.parse_request(
        dict(model=MODEL, input="hello", tools=tools), {}, wire="responses", defaults=pb.RequestDefaults()
    )
    text = SUBAGENT_CLIENT_PREAMBLE + " " + pb.developer_instructions(req)
    assert "Never execute work on the worker's own" in text and "Never use the built-in" in text
    assert "no computer to attach" in text and "prerequisites" in text
    assert ("for example with environment_management" in text) == (name not in ("environment_management", "namespace"))
    assert ("user's own machine" in text) == (name == "shell")
    assert ("connected and ready" in text) == bool(name)
    assert "not exist here" not in text and "client's machine" not in text


def test_read_guidance():
    for text in (agent_spec.TOOL_OUTPUT_NOTE, cloud_env.MANAGED_PREAMBLE):
        for word in ("512 KB", "1 MiB", "middle"):
            assert word in text


def test_stale_spawn(tmp_path, monkeypatch):
    monkeypatch.delenv(cloud.ENV_OVERRIDE, raising=False)
    with pytest.raises(cloud.CloudEnvConfigError) as error:
        cloud.resolve(Cloud([ready_config(start_skill="old")]), tmp_path, use_cache=False)
    assert "dot_bridge cloudenv update" in str(error.value) and "80 to 140" in str(error.value)


@pytest.mark.parametrize("yes,reply,build", [(False, "n", False), (False, "yes", True), (True, "", True)])
def test_offer_update(binaries, tmp_path, monkeypatch, capsys, yes, reply, build):
    monkeypatch.setitem(
        cloud.RELEASE_FINGERPRINTS, "fixture", cloud.config_view(ready_config(start_skill="old"))["fingerprint"]
    )
    calls = []
    report, code = cloud.cloudenv_command(Cloud([ready_config(start_skill="old")]), tmp_path, "verify")

    def run(argv, **kw):
        if "doctor" in argv:
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"issues": [], "auth": {"claims": {"expired": False}}})
            )
        assert str(tmp_path) in argv
        calls.append(argv[argv.index("cloudenv") + 1])
        if "update" in argv:
            assert argv[argv.index("--if-release") + 1] == report["upgrade_revision"]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"status": "published"}))
        return subprocess.CompletedProcess(argv, code, json.dumps(report))

    monkeypatch.setattr(post.subprocess, "run", run)
    stdin = io.StringIO(reply)
    monkeypatch.setattr(stdin, "isatty", lambda: True)
    monkeypatch.setattr(post.sys, "stdin", stdin)
    assert post.post_install(tmp_path, yes=yes, dry_run=False, uninstall=False) == 0
    assert calls == (["verify", "update"] if build else ["verify"])
    assert "80 to 140" in capsys.readouterr().out


def test_spawn_advice(client, monkeypatch):
    monkeypatch.setattr(cloud.ConfigService, "find_named", lambda *a: [ready_config(start_skill="old")])
    result = spawn(client)
    assert result["error_code"] == "cloud_env_config_error"
    assert "dot_bridge cloudenv update" in str(result) and "80 to 140" in str(result)


@pytest.mark.parametrize(
    "over",
    [
        {},
        {"install_script": "unrelated"},
        {"start_skill": "old", "draft": {"id": "active"}},
        {"start_skill": "old", "is_owner": False},
    ],
)
def test_no_upgrade_of_other_config(tmp_path, over):
    try:
        report, _ = cloud.cloudenv_command(Cloud([ready_config(**over)]), tmp_path, "verify")
    except cloud.CloudEnvConfigError:
        assert over.get("is_owner") is False
    else:
        assert not report.get("upgrade_available")


def test_native_user_item_matches(tmp_path):
    a = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), a)

    def submit(thread, text, **kw):
        a.listed_turns[thread] = [
            {
                "id": "mine",
                "status": "completed",
                "items": [
                    {"userMessage": {"clientId": kw["client_user_message_id"]}},
                    {"agentMessage": {"text": "HISTORY"}},
                ],
            }
        ]
        return {}

    a.add_user_message = submit
    try:
        assert ask(acquire(pool, "ZEBRA")) == "HISTORY"
    finally:
        pool.close()


def test_replay_compaction_once(tmp_path, monkeypatch):
    from dot_bridge.asb import AsbTurnDriver

    a = FakeAsb()
    held = scripted(a)
    pool = make_pool(tmp_path, FakeBackend(), a)
    try:
        session = acquire(pool, "ZEBRA")
        assert ask(session) == "ZEBRA"
        held.clear()
        drain_replay = AsbTurnDriver._drain_replay

        def with_replay(driver):
            driver._raw.put(("event", notif("threadCompacted", threadId=driver.thread_id, turnId="older")))
            return drain_replay(driver)

        monkeypatch.setattr(AsbTurnDriver, "_drain_replay", with_replay)
        assert ask(session) == "ZEBRA"
        assert session.confirmed["instructions"] == "message"
        assert ask(session) == "ZEBRA"
        assert session.confirmed["instructions"] == "retained"
    finally:
        pool.close()


@pytest.mark.parametrize("headers", [{"Idempotency-Key": "check"}, {"session-id": "s", "turn-id": "t"}])
def test_empty_history_is_not_permission_to_reissue(harness, headers, monkeypatch):
    from dot_bridge import replay

    a = harness.asb
    add = a.add_user_message
    a.add_user_message = lambda *args, **kw: add(*args, **kw) and {}

    def request():
        return harness.post(PATH, dict(model=MODEL, input="do once"), headers)

    first = request()
    assert first.status_code >= 400 and "Receipt " in first.text
    monkeypatch.setattr(replay.Receipt, "due", lambda self: True)
    a.add_user_message = add
    assert request().status_code >= 400
    assert len(a.added) == 1


def test_queue_becomes_visible_after_first_lookup(tmp_path):
    a = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), a)

    def submit(thread, text, **kw):
        old = dict(id="prior", clientUserMessageId="foreign")
        a.list_turns = Mock(side_effect=[{"turns": [old]}, {"turns": [{"id": "mine"}, old]}])
        a.list_items = Mock(
            side_effect=[
                {"items": [dict(item={"commandExecution": {"id": "c"}})], "nextCursor": "next"},
                {"items": [{"item": {"userMessage": {"client_id": kw["client_user_message_id"]}}}]},
            ]
        )
        for turn in ("prior", "mine"):
            a.feed(thread).put(notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=turn))
            a.feed(thread).put(done(thread, turn))
        return dict(admissionOutcome=QUEUED, queuedSubmission={"clientUserMessageId": kw["client_user_message_id"]})

    a.add_user_message = submit
    try:
        assert ask(acquire(pool, "ZEBRA")) == "mine"
        assert a.list_items.call_count == 2
    finally:
        pool.close()


def test_failed_steer_and_new_compaction_during_resend(active_turn):
    handle, control, calls = active_turn()
    asb = handle.session.pool.asb
    accept = asb.add_user_message

    def steer(thread, text, **fields):
        reply = accept(thread, text, **fields)
        if len(calls) == 1:
            reply["clientUserMessageId"] = "wrong"
        if len(calls) == 2:
            handle._driver._on_compacted()
        return reply

    asb.add_user_message = steer
    handle._driver._on_compacted()
    assert [control.send("more") for _ in range(4)] == ["unconfirmed", "steered", "steered", "steered"]
    assert [bool(c.get("developer_instructions")) for c in calls] == [True, True, True, False]


def test_json_offer_never_reads_input(tmp_path, monkeypatch):
    monkeypatch.setitem(
        cloud.RELEASE_FINGERPRINTS, "fixture", cloud.config_view(ready_config(start_skill="old"))["fingerprint"]
    )
    report, code = cloud.cloudenv_command(Cloud([ready_config(start_skill="old")]), tmp_path, "verify")
    run = Mock(return_value=subprocess.CompletedProcess([], code, json.dumps(report)))
    monkeypatch.setattr(post.subprocess, "run", run)
    stdin = Mock()
    monkeypatch.setattr(post.sys, "stdin", stdin)
    plan = {}
    assert post._offer_cloud_update(plan, tmp_path, yes=False, as_json=True) == 11
    assert plan["cloud_update"]["status"] == "offered"
    stdin.readline.assert_not_called()
    run.assert_called_once()


def test_responses_rule_after_restart(harness):
    a = harness.asb
    a.script = lambda t, v, x: [tool_req(t, v, "w1", "lookup", {})]
    body = dict(
        model=MODEL,
        instructions="BEFORE\n" + "Z" * 1000,
        input=[dict(role="user", content="ask")],
        tools=[dict(type="function", name="lookup", parameters=dict(type="object"))],
    )
    headers = {"session-id": "rules"}
    first = harness.post(PATH, body, headers)
    call = first.json()["output"][0]
    body["input"].extend([call, dict(type="function_call_output", call_id=call["call_id"], output="42")])
    body["instructions"] = "AFTER\n" + "Z" * 1000
    harness.restart()
    attach = a.attach

    def replay(thread, **kw):
        yield from a.script(thread, a.added[0]["turn"], "")
        yield from attach(thread, **kw)

    a.attach = replay
    a.on_tool = lambda t, v, *args: [done(t, v)]
    result = harness.post(PATH, body, headers)
    assert result.status_code == 200 and result.headers["x-dot-bridge-instructions"] == "unverified"
    assert len(a.responses) == len(a.forks) == len(a.added) == 1 and not a.interrupts
    assert a.responses[0][2].count(body["instructions"]) == 1 and "42" in a.responses[0][2]


def test_clock_over_five_tool_steps(harness):
    a = harness.asb
    a.script = lambda t, v, x: [tool_req(t, v, "w0", "lookup", {})]

    def step(thread, turn, rid, *args):
        i = int(rid[1:]) + 1
        return [tool_req(thread, turn, f"w{i}", "lookup", {})] if i < 5 else [done(thread, turn)]

    a.on_tool = step

    def prompt(i):
        return "x" * 30000 + f"\nClock {i}\n" + "y" * 30000

    body = dict(
        model=MODEL,
        instructions=prompt(0),
        input=[dict(role="user", content="start")],
        tools=[dict(type="function", name="lookup", parameters=dict(type="object"))],
    )
    headers = {"session-id": "clock"}
    reply = harness.post(PATH, body, headers)
    for i in range(1, 6):
        call = reply.json()["output"][0]
        body["input"].extend([call, dict(type="function_call_output", call_id=call["call_id"], output=f"result{i}")])
        body["instructions"] = prompt(i)
        reply = harness.post(PATH, body, headers)
        assert reply.status_code == 200 and reply.headers["x-dot-bridge-instructions"] == "unverified"
        text = a.responses[-1][2]
        assert f"result{i}" in text and "@@" in text and f"-Clock {i - 1}" in text and f"+Clock {i}" in text
        assert text.count("Clock ") == 2
    assert len(a.forks) == len(a.added) == 1 and not a.interrupts
    assert len(a.responses) == 5 and sum(len(row[2].encode()) for row in a.responses) < 2048


def test_full_snapshot_conflicting_messages():
    client = object.__new__(AsbClient)
    client.list_turns = Mock(
        return_value={
            "turns": [
                dict(
                    id=TURN,
                    status="completed",
                    itemsView={"string3": "TURN_ITEMS_VIEW_STRING3_FULL"},
                    items=[answer("FIRST"), answer("CONFLICT")],
                )
            ]
        }
    )
    with pytest.raises(BridgeError, match="Conflicting"):
        client._try_recover_completed_turn(THREAD, TURN, verify_history=True)


def test_normal_unkeyed_requests_are_independent(harness):
    scripted(harness.asb)
    for _ in range(2):
        assert harness.post(PATH, dict(model=MODEL, input="repeat", instructions="ZEBRA")).status_code == 200
    assert len(harness.asb.added) == 2


@pytest.mark.parametrize("lost", [True, False])
def test_unkeyed_uncertainty_is_never_cached(harness, lost):
    from dot_bridge.errors import AsbRpcError

    a = harness.asb
    add = a.add_user_message

    def submit(*args, **kw):
        add(*args, **kw)
        if lost:
            raise AsbRpcError("lost reply", method="ThreadService/AddUserMessage")
        return {}

    a.add_user_message = submit
    body = dict(model=MODEL, input="hi")
    first = harness.post(PATH, body)
    assert first.status_code >= 400 and "may have run" in first.text and "idempotency-key" in first.text
    assert not (harness.home / ".dot_bridge/replay").exists()
    a.add_user_message = add
    harness.restart()
    for _ in range(2):
        assert harness.post(PATH, body).status_code == 200
    assert len(a.added) == 3


def test_alias_and_leading_order(harness):
    a = harness.asb
    a.script = lambda t, v, x: [tool_req(t, v, "w", "lookup", {})]
    a.on_tool = lambda t, v, *x: [done(t, v)]
    tools = [
        dict(type="function", name="lookup", parameters=dict(type="object")),
        dict(
            type="namespace",
            name="functions",
            tools=[dict(type="function", name="exec", parameters=dict(type="object"))],
        ),
    ]
    b = dict(model=MODEL, input=[dict(role="user", content="start")], tools=tools, instructions="functions.exec old")
    headers = {"session-id": "order"}
    call = harness.post(PATH, b, headers).json()["output"][0]
    b["input"].extend(
        [
            call,
            dict(type="function_call_output", call_id=call["call_id"], output="result"),
            dict(role="developer", content="last_QQ"),
        ]
    )
    b["instructions"] = "functions.exec new"
    assert harness.post(PATH, b, headers).status_code == 200
    text = a.responses[0][2]
    assert text.index("local__functions__exec new") < text.index("last_QQ")


def test_long_single_line_does_not_diff(monkeypatch):
    import difflib

    monkeypatch.setattr(difflib, "unified_diff", Mock(side_effect=AssertionError))
    before = "x" * 60000 + "a"
    b = pb.Binding("k", "header", "s", leading_text=before, paused=dict(leading_policy=pb._sha(before)))
    assert pb._instruction_update(b, before[:-1] + "b").endswith("x" * 60000 + "b")


def test_parallel_outputs_carry_change_once_and_only_digest_persists():
    binding = pb.Binding("k", "header", "scope", calls={"a": "1", "b": "2"})
    binding.leading_text = "private-old-rule"
    binding.paused = {"leading_policy": pb._sha(binding.leading_text)}
    record = binding.to_record()
    assert binding.leading_text not in json.dumps(record)
    assert record["paused"]["leading_policy"] == pb._sha(binding.leading_text)
    binding.leading_text = None
    assert pb._instruction_update(binding, "private-old-rule") == ""
    live = Mock()
    delta = [dict(type="function_call_output", call_id=k, output="output" + k) for k in ("a", "b")]
    pb.WorkerBridge._continue(binding, live, delta, update=pb._instruction_update(binding, "new-rule"))
    first, second = live.submit_tool_output.call_args_list
    assert first.args[1].count("new-rule") == 1 and "outputa" in first.args[1]
    assert second.args[1] == "outputb"


def test_small_rule_falls_back_to_full_text_and_clear_is_explicit():
    binding = pb.Binding("k", "header", "scope", leading_text="old")
    binding.paused = {"leading_policy": pb._sha("old")}
    change = pb._instruction_update(binding, "new")
    assert "old" not in change and change.count("new") == 1 and "@@" not in change
    assert "cleared" in pb._instruction_update(binding, "")


def _user(mid):
    return {"userMessage": {"clientId": mid}}


def test_per_turn_identity():
    from dot_bridge import replay

    a = Mock()
    rows = [
        dict(id="mine", items=[_user("sent"), _user("steer")]),
        dict(id="older", items=[_user("old"), _user("other")]),
    ]
    a.list_turns.return_value = dict(turns=rows)
    saved = {"client_message_id": "sent"}
    assert replay._lookup(a, "thread", saved).turn_id == "mine"
    rows[1]["items"].append(_user("sent"))
    assert replay._lookup(a, "thread", saved).outcome == "unknown"
    rows[1]["items"][0]["userMessage"]["client_id"] = "conflict"
    with pytest.raises(ValueError):
        replay._lookup(a, "thread", saved)


@pytest.mark.parametrize("paged", [False, True])
def test_identity_search_resumes_and_checks_summary(paged):
    from dot_bridge import replay

    a = Mock()
    rows = [dict(id=str(i), status="completed") for i in range(70)]
    if paged:
        rows[68]["items"] = dict(values=[_user("previous")], nextCursor="more")
    else:
        rows[68].update(itemsView={"string2": 1}, items=[_user("previous")])
    a.list_turns.return_value = dict(turns=rows)
    a.list_items.side_effect = lambda t, turn_id, **kw: dict(
        items=[_user("previous"), _user("sent")] if turn_id == "68" else []
    )
    saved = {"client_message_id": "sent"}
    result = replay._lookup(a, "thread", saved)
    assert result.outcome == "incomplete" and 0 < a.list_items.call_count < 70
    for _ in range(10):
        result = replay._lookup(a, "thread", saved)
        if result.outcome != "incomplete":
            break
    assert result.turn_id == "68" and a.list_items.call_count == 70
    assert "previous" not in json.dumps(saved)


def test_identity_rejects_foreign_item_envelope():
    from dot_bridge import replay

    a = Mock()
    row = dict(id="mine", items=dict(turnId="other", values=[_user("sent")]))
    a.list_turns.return_value = dict(turns=[row])
    with pytest.raises(ValueError):
        replay._lookup(a, "thread", {"client_message_id": "sent"})


@pytest.mark.parametrize("count", [0, 1, 2])
def test_optional_summary_identity_and_single_verification(count):
    from dot_bridge.asb import AsbTurnDriver

    a = object.__new__(AsbClient)
    summary = [{"agentMessage": {"text": "hi"}}] if count else []
    a.list_turns = Mock(
        return_value={"turns": [dict(id="v", status="completed", itemsView={"string2": 1}, items=summary)]}
    )
    a.list_items = Mock(return_value={"items": [{"agentMessage": {"id": str(i), "text": "hi"}} for i in range(count)]})
    driver = AsbTurnDriver(a, "thread")
    driver.recover_existing("v")
    assert driver.status == ("failed" if count == 2 else "completed")
    assert driver.text == ("hi" if count == 1 else "")
    assert a.list_items.call_count == 1


@pytest.mark.parametrize("version", range(1, 7))
def test_published_fingerprint_from_git(tmp_path, version):
    tag = f"dot-bridge-v0.1.{version}"
    package = Path(__file__).resolve().parents[1]
    if (
        not shutil.which("git")
        or subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/tags/{tag}"], cwd=package, capture_output=True
        ).returncode
    ):
        pytest.skip("release tag unavailable")
    data = subprocess.check_output(
        ["git", "archive", "--format=tar", tag, "src/dot_bridge", "cloud_worker"], cwd=package
    )
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(tmp_path, filter="data")
    code = """import json,sys
from pathlib import Path
sys.path.insert(0, str(Path("src").resolve()))
from dot_bridge import cloud_worker_env as c
s=c.build_spec(Path("cloud_worker"))
print(json.dumps([s.install_script,s.start_skill,s.cwd]))"""
    parts = json.loads(subprocess.check_output([sys.executable, "-IB", "-c", code], cwd=tmp_path))
    assert cloud.content_fingerprint(*parts) == cloud.RELEASE_FINGERPRINTS[tag]


def test_custom_drift_manual_only(tmp_path, monkeypatch):
    cfg = ready_config(start_skill="custom")
    cfg["install_script"] += "\\necho team"
    report, code = cloud.cloudenv_command(Cloud([cfg]), tmp_path, "verify")
    assert not report.get("upgrade_available")
    run = Mock(return_value=subprocess.CompletedProcess([], code, json.dumps(report)))
    monkeypatch.setattr(post.subprocess, "run", run)
    plan = {}
    assert post._offer_cloud_update(plan, tmp_path, yes=True, as_json=True) == 0
    detail = plan["cloud_update"]["detail"]
    assert "installer" in detail and "start skill" in detail and "cloudenv update" in detail
    run.assert_called_once()


@pytest.mark.parametrize("source", ["json", "closed", "none", "pipe"])
def test_setup_decision_requires_terminal(binaries, tmp_path, monkeypatch, capsys, source):
    from dot_bridge import runtime_env

    for path in binaries:
        path.write_text("0.170.0")
    runtime_env.reset_runtime_caches()
    stream = Mock()
    stream.isatty.return_value = source == "json"
    stream.readline.side_effect = AssertionError("do not consume redirected input")
    if source == "closed":
        stream.isatty.side_effect = ValueError("closed")
    monkeypatch.setattr(post.sys, "stdin", None if source == "none" else stream)
    assert post.post_install(tmp_path, yes=False, dry_run=False, uninstall=False, as_json=source == "json") == 11
    out = capsys.readouterr().out
    assert json.loads(out)["exit_code"] == 11 if source == "json" else "Codex" in out
    assert not (tmp_path / "config.toml").exists()


@pytest.mark.parametrize("as_json", [True, False])
def test_setup_preserves_cleanup(tmp_path, monkeypatch, as_json, capsys):
    report = {"upgrade_available": True, "upgrade_revision": "a" * 64, "next_call": "dot_bridge cloudenv update"}
    updated = {
        "status": "published_cleanup_pending",
        "cleanup": {"state": "cleanup_pending", "private": "marker"},
        "next_call": "dot_bridge env gc",
        "suggested_action": "untrusted marker",
    }
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 1, json.dumps(report)),
            subprocess.CompletedProcess([], 0, json.dumps(updated)),
        ]
    )
    monkeypatch.setattr(post.subprocess, "run", run)
    plan = {}
    assert post._offer_cloud_update(plan, tmp_path, yes=True, as_json=as_json) == 0
    out = capsys.readouterr().out
    assert plan["cloud_update"]["status"] == "published_cleanup_pending"
    assert plan["cloud_update"]["next_call"] == "dot_bridge env gc"
    assert "marker" not in out + str(plan)
    assert as_json or "dot_bridge env gc" in out


def test_offered_revision_is_checked_again(tmp_path, monkeypatch):
    spec = cloud.build_spec()
    cfg = ready_config(start_skill="old")
    monkeypatch.setitem(cloud.RELEASE_FINGERPRINTS, "fixture", cloud.config_view(cfg)["fingerprint"])
    service = Cloud([cfg])
    report, _ = cloud.cloudenv_command(service, tmp_path, "verify")
    revision = report["upgrade_revision"]
    for changed in (dict(version_id="changed"), dict(install_script="private"), dict(start_skill="edited")):
        service.reads = [dict(cfg, **changed)]
        with pytest.raises(cloud.CloudEnvConfigError):
            cloud.ConfigService(service).update(cfg["id"], spec, expected_upgrade=revision)
    assert "UpdateConfigDraft" not in service.names()


def test_guarded_update_reports_actual_publication(snapshot, monkeypatch):
    from dot_bridge import cli

    monkeypatch.setattr(Path, "home", lambda: snapshot.home / "user")
    cloud._snapshot_pending(snapshot.home).unlink()
    cfg = snapshot.asb.configs[0]
    cfg["start_skill"] = "previous"
    monkeypatch.setitem(cloud.RELEASE_FINGERPRINTS, "fixture", cloud.config_view(cfg)["fingerprint"])

    def run(argv, **kw):
        args = cli._build_parser().parse_args(argv[4:])
        report, code = cloud.cloudenv_command(
            snapshot.asb, snapshot.home, args.cloudenv_verb, expected_upgrade=getattr(args, "if_release", None)
        )
        return subprocess.CompletedProcess(argv, code, json.dumps(report))

    monkeypatch.setattr(post.subprocess, "run", run)
    plan = {}
    assert post._offer_cloud_update(plan, snapshot.home, yes=True, as_json=True) == 0
    assert plan["cloud_update"]["status"] == "published_cleanup_pending"
    assert plan["cloud_update"]["next_call"] == "dot_bridge env gc"
    assert snapshot.asb.names().count("UpdateConfigDraft") == 1


def test_keyed_scan_survives_restart(harness, monkeypatch):
    from dot_bridge import replay

    monkeypatch.setattr(replay, "IDENTITY_BATCH", 2)
    a = harness.asb
    add = a.add_user_message

    def submit(thread, text, **fields):
        reply = add(thread, text, **fields)
        turn = reply["turn"]["id"]
        a.listed_turns[thread] = [dict(id=str(i), status="completed") for i in range(7)] + [
            dict(id=turn, status="completed")
        ]
        a.list_items = Mock(
            side_effect=lambda t, turn_id, **kw: dict(
                items=[_user(fields["client_user_message_id"]), {"agentMessage": {"text": "recovered"}}]
                if turn_id == turn
                else []
            )
        )
        return {}

    a.add_user_message = submit

    def request():
        return harness.post(PATH, dict(model=MODEL, input="wait"), {"Idempotency-Key": "key"})

    first = request()
    assert first.status_code >= 400 and "incomplete" in first.text
    assert a.list_items.call_count == 6
    harness.restart()
    response = request()
    assert response.status_code == 200 and response.json()["output_text"] == "recovered"
    assert len(a.added) == 1 and a.list_items.call_count == 9


def test_unkeyed_concurrent_windows(harness):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    a = harness.asb
    body = dict(model=MODEL, input="hi")
    first = threading.Event()

    def respond(thread, turn, text):
        if len(a.added) == 1:
            first.set()
            return []
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="second"), done(thread, turn)]

    a.script = respond
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(harness.post, PATH, body)
        assert first.wait(4)
        try:
            reply = harness.post(PATH, body)
            assert reply.status_code == 200 and reply.json()["output_text"] == "second"
        finally:
            row = a.added[0]
            a.feed(row["thread"]).put(done(row["thread"], row["turn"]))
        assert pending.result().status_code == 200 and len(a.added) == 2


@pytest.mark.parametrize("duplicate", [False, True])
def test_identity_scan_resumes_turn_pages_and_rejects_duplicate(duplicate):
    from dot_bridge import replay

    def page(thread, *, cursor=None, **kw):
        i = int(cursor or "0")
        target = i == 0 or (duplicate and i == 23)
        return dict(
            turns=[dict(id=str(i), status="completed", items=[_user("mine" if target else "other")])],
            nextCursor=str(i + 1) if i < 23 else "",
        )

    client = Mock(list_turns=page)
    saved = {"client_message_id": "mine"}
    assert replay._lookup(client, "thread", saved).outcome == "incomplete"
    result = replay._lookup(client, "thread", saved)
    assert result.outcome == ("unknown" if duplicate else "admitted")
    assert result.turn_id == (None if duplicate else "0")
