# SPDX-License-Identifier: 0BSD
"""A lost answer in a gateway pool blocks one conversation for a bounded time, and never for good."""

import copy
import json
import queue
import re
import shutil
import sqlite3
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, replace
from http.client import HTTPConnection
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from provider_harness import CATALOG, TOKEN, Harness, sse_events
from test_cloud_env import EnvAsb
from test_fix29_m4b import ERROR as LIMIT
from test_fix29_m4b import typed
from test_limit_wait import until
from test_provider_bridge import fixture
from test_worker_plane import done, notif, tool_req

from dot_bridge import (
    affinity,
    dot_limits,
    http_server,
    pool,
    profiles,
    provider_bridge,
    replay,
    runtime_env,
    worker_plane,
)
from dot_bridge.asb import ADMISSION_STARTED, RPC_METHODS, _unwrap_asb_error
from dot_bridge.gateway_share import CODEX
from dot_bridge.errors import AsbRpcError, AuthError, BridgeError, ThreadNotFoundError
from dot_bridge.worker_plane import DotWorkerLimitError

PATH = "/v1/responses"
CAP = fixture("codex_turn_request.json")
RUNNING, COMPLETED, INTERRUPTED, FAILED = (
    "TURN_STATUS_" + status for status in ("IN_PROGRESS", "COMPLETED", "INTERRUPTED", "FAILED")
)


class Service:
    """The service behind both accounts. It keeps each turn and its open tool call, as the real one does.

    The model asks for `steps` tool calls for each task, one after the other. It looks for the results that it can
    see, so a turn that starts from a transcript goes on with the next step."""

    def __init__(self, asb):
        self.asb, self.steps = asb, 1
        self.turns, self.owner = {}, {}
        self.taken = []  # each result that a tool call got here, also if the reply to it gets lost
        self.down = self.silent = self.unlisted = False
        self.unlisted_submissions = set()
        self.pace = 0  # seconds that the model needs for each step
        self.limited = set()  # members whose turns end at the usage limit
        self.window = 1 << 40  # characters that one message may have
        self.largest = 1 << 40  # characters that one tool result may have
        self.refusal = {"code": "out_of_range", "message": "synthetic"}  # what it says to a larger one
        self.after_refusal = "open"  # the state of the call then: open, closed, or its turn failed
        self.offered = []  # each result that came here, also a refused one: the call, its size, its success
        self.lose = Counter()  # RPC name: how many replies get lost after the service accepted the call
        self.lock = threading.RLock()
        self.history, self.archive = asb.list_turns, asb.archive_thread
        names = "add_user_message respond_server_request list_turns attach interrupt_turn archive_thread"
        for name in names.split():
            setattr(asb, name, getattr(self, name))

    def connect(self, name):
        if self.down:
            raise AsbRpcError("offline", method=RPC_METHODS[name]) from httpx.ConnectError("offline")

    def reply(self, name, value):
        with self.lock:
            if self.lose[name] > 0:
                self.lose[name] -= 1
                if name == "ADD_USER_MESSAGE" and self.unlisted == "lost":
                    self.unlisted_submissions.add(value["turn"]["id"])
                raise AsbRpcError("no reply", method=RPC_METHODS[name], status_code=504)
        return value

    def go_on(self, turn):
        """The model writes its next tool call, or the final answer."""
        if self.pace:
            threading.Timer(self.pace, self.write, [turn]).start()
        else:
            self.write(turn)

    def write(self, turn):
        with self.lock:
            if not self.silent and turn["row"]["status"] == RUNNING:
                self.step(turn)

    def step(self, turn):
        row, thread = turn["row"], turn["thread"]
        if turn["seen"] < self.steps:
            turn["open"] = f"{row['id']}-{turn['seen']}"
            self.asb.feed(thread).put(self.call(turn))
            return
        self.finish(turn, f"finished after {turn['seen']}")

    def finish(self, turn, text):
        row, thread = turn["row"], turn["thread"]
        row.update(status=COMPLETED, items=[{"agentMessage": {"text": text}}])
        self.asb.feed(thread).put(self.text(turn, text))
        self.asb.feed(thread).put(done(thread, row["id"]))

    @staticmethod
    def text(turn, text):
        return notif("itemAgentMessageDelta", threadId=turn["thread"], turnId=turn["row"]["id"], delta=text, itemId="m")

    def wake(self, *, old):
        """New turns make progress again. `old`: the silent ones too."""
        self.silent = False
        for turn in self.running() if old else ():
            if not turn["open"]:
                self.go_on(turn)

    @staticmethod
    def call(turn):
        step = {"input": f"{turn['task']} step {turn['seen']}"}
        return tool_req(turn["thread"], turn["row"]["id"], turn["open"], "exec", step, ns="local__functions")

    def add_user_message(self, thread, text, *, client_user_message_id=None, **kw):
        self.connect("ADD_USER_MESSAGE")
        with self.lock:
            for turn in self.running(thread):
                turn.update(open=None)
                turn["row"]["status"] = INTERRUPTED
            text = text if isinstance(text, str) else json.dumps(text)
            row = dict(id=f"turn-{len(self.turns) + 1}", status=RUNNING, clientUserMessageId=client_user_message_id)
            test = text.startswith("Synthetic probe")
            before = next((t for t in reversed(self.turns.values()) if t["thread"] == thread), {"task": "test"})
            # The newest task shows up last. A message without one goes on with the task of its thread.
            task = max(set(re.findall(r"task-\d+-\d+", text)), key=text.index, default=before["task"])
            seen = max((int(n) + 1 for n in re.findall(rf"result of {task} step (\d+)", text)), default=0)
            if task == before["task"]:
                seen = max(seen, before.get("seen", 0))
            turn = dict(row=row, thread=thread, open=None, task=task, seen=seen)
            self.turns[row["id"]] = turn
            self.asb.added.append(dict(thread=thread, turn=row["id"], text=text, test=test))
            if self.owner.get(thread) in self.limited:
                row["status"] = FAILED
                row["error"] = LIMIT | {"message": "limit"}
                self.asb.feed(thread).put(typed("limit"))
            elif len(text) > self.window:
                error = {"message": "The input is too long.", "codexErrorInfo": "contextWindowExceeded"}
                row.update(status=FAILED, error=error)
                self.asb.feed(thread).put(notif("turnCompleted", threadId=thread, turn=dict(row)))
            elif test:
                first, second = re.findall(r"'(.*?)'", text)
                self.finish(turn, first + second)
            else:
                self.go_on(turn)
        return self.reply("ADD_USER_MESSAGE", {"turn": {"id": row["id"]}, "admissionOutcome": ADMISSION_STARTED})

    def respond_server_request(self, thread, rid, *, content_items=None, success=True, payload=None):
        self.connect("RESPOND_SERVER_REQUEST")
        size = len(json.dumps(content_items))
        with self.lock:
            self.offered.append((rid, size, success))
            turn = next((t for t in self.running(thread) if t["open"] == rid), None)
            if size > self.largest:
                if turn and self.after_refusal != "open":
                    turn["open"] = None
                if self.after_refusal == "failed":
                    self.fail(1)
                raise _unwrap_asb_error(RPC_METHODS["RESPOND_SERVER_REQUEST"], 400, json.dumps(self.refusal))
            if turn is None:
                raise ThreadNotFoundError(
                    "gone", method=RPC_METHODS["RESPOND_SERVER_REQUEST"], rpc_code="NOT_FOUND", status_code=404
                )
            self.taken.append((rid, json.dumps(content_items)))
            turn.update(open=None, seen=turn["seen"] + 1)
            self.go_on(turn)
        return self.reply("RESPOND_SERVER_REQUEST", {})

    def running(self, thread=None):
        return [t for t in self.turns.values() if t["row"]["status"] == RUNNING and thread in (None, t["thread"])]

    def fail(self, share):
        """One of `share` running turns ends without an answer."""
        with self.lock:
            for turn in self.running()[::share]:
                turn["row"]["status"] = FAILED
                turn["open"] = None
                self.asb.feed(turn["thread"]).put(done(turn["thread"], turn["row"]["id"], FAILED))

    def list_turns(self, thread, *, limit=50, cursor=None, sort_direction=None):
        self.connect("LIST_TURNS")
        if thread not in self.owner:
            return self.history(thread, limit=limit, cursor=cursor, sort_direction=sort_direction)
        rows = [t["row"] for t in reversed(self.turns.values()) if t["thread"] == thread]
        if self.unlisted == "lost":
            rows = [row for row in rows if row["id"] not in self.unlisted_submissions]
        return {"data": {"values": [] if self.unlisted is True else rows[:limit]}}

    def attach(self, thread, *, cancel_event=None, on_connected=None, **kw):
        """A new reader first sees the call that waits now, or the end of the last turn. Then it follows the thread."""
        self.connect("ATTACH")
        feed = self.asb.feed(thread)
        with self.lock:
            feed.backlog = [event for event in feed.backlog if isinstance(event, Exception)]
            events = feed.subscribe()
            last = [turn for turn in self.turns.values() if turn["thread"] == thread][-1:]
            for turn in last:
                if turn["open"]:
                    events.put(self.call(turn))
                for item in turn["row"].get("items", ()):
                    events.put(self.text(turn, item["agentMessage"]["text"]))
                    events.put(done(thread, turn["row"]["id"]))
        on_connected and on_connected()
        try:
            while not (cancel_event and cancel_event.is_set()):
                self.connect("ATTACH")
                try:
                    event = events.get(timeout=0.02)
                except queue.Empty:
                    continue
                if isinstance(event, Exception):
                    raise event
                yield event
        finally:
            feed.unsubscribe(events)

    def interrupt_turn(self, thread, turn_id=None):
        self.connect("INTERRUPT_TURN")
        with self.lock:
            self.asb.interrupts.append(turn_id)
            for turn in self.running(thread):
                if turn_id in (None, turn["row"]["id"]):
                    turn.update(open=None)
                    turn["row"]["status"] = INTERRUPTED
                    self.asb.feed(thread).put(done(thread, turn["row"]["id"], INTERRUPTED))
        return {}

    def archive_thread(self, thread):
        with self.lock:
            for turn in self.running(thread):
                turn["row"]["status"] = INTERRUPTED
        return self.archive(thread)


class Gateway(Harness):
    """One gateway with a pool of two accounts."""

    def _pool(self, pctx, bundle):
        pool = super()._pool(pctx, bundle)
        pool.max_workers = 32
        acquire = pool.acquire

        def named(*args, **kwargs):
            if error := self.refuse.get(pctx.name):
                raise error()
            session = acquire(*args, **kwargs)
            self.service.owner[session.thread_id] = pctx.name
            return session

        pool.acquire = named
        return pool

    def __init__(self, tmp_path, monkeypatch, windows=None):
        """`windows`: the largest context window of each account, if they are not all alike."""
        from dot_bridge.pool import Member, PoolConfig
        from dot_bridge.profiles import ProfileContext

        self.refuse = {}
        super().__init__(tmp_path, confirm_wait_seconds=0)
        self.stop()
        self.service = Service(self.asb)
        self.members, bundles = [], {}
        for name in windows or ("a", "b"):
            home = tmp_path / name
            write_auth_json(home, account_id="acct-" + name, user_id="user-" + name)
            ctx = ProfileContext(
                name=name, codex_home=home, source="test", email=None, locked_codex_home=home, allow_cross_profile=False
            )
            bundles[home] = bundle = Mock()
            bundle.backend.auth.read.return_value.account_id = "acct-" + name
            bundle.backend.get_wham_models = self.bundle.backend.get_wham_models
            if windows:
                rows = [dict(row, max_context_window=windows[name]) for row in CATALOG]
                bundle.backend.get_wham_models = Mock(return_value={"models": rows})
            self.members.append(Member(ctx, http_server.hash_token("acct-" + name)))
        self.dispatcher._get_clients.side_effect = lambda ctx=None: bundles.get(
            getattr(ctx, "codex_home", None), self.bundle
        )
        principals = frozenset([self.config["principals"][0].principal_id])
        self.pool_config = PoolConfig("fixture", "rev", tuple(self.members), principals, False, tmp_path / "pool")
        monkeypatch.setattr(http_server, "load_dot_pool", lambda *_: self.pool_config)
        self.config["dot_pool"] = "fixture"
        self.start()

    def where(self):
        """The account of each submitted turn, in order."""
        return [self.service.owner[row["thread"]] for row in self.asb.added]

    def rows(self):
        return self.log(1)


@pytest.fixture
def h(tmp_path, monkeypatch):
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 1.0)
    monkeypatch.setattr(provider_bridge, "UNCERTAIN_S", 1.0)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 4.0)
    monkeypatch.setattr(replay, "PRIOR_WAIT_S", 0.3)
    monkeypatch.setattr(replay, "CIRCUIT_WAIT_S", 0.3)
    monkeypatch.setattr(replay, "READER_GRACE_S", 0.5)
    monkeypatch.setattr(provider_bridge, "PAUSE_WAIT_S", 0.3)
    # A gateway that manages the model list of the client asks this at its start. On a busy Windows PC it takes seconds.
    runtime_env.codex_package_roots()
    server = Gateway(tmp_path, monkeypatch)
    try:
        yield server
    finally:
        server.stop()
    same_window(server.asb)


def same_window(asb):
    """However a conversation got its worker: without the setting the service gives a new one less than a third."""
    # The small test turn of the gateway has a worker of its own. It holds no conversation.
    talked = {row["thread"] for row in asb.added if not row.get("test")}
    sizes = [
        (row.get("config") or row.get("prewarm") or {}).get("model_context_window")
        for number, row in enumerate(asb.forks)
        if talked & {f"fork-{number + 1}", f"prewarm-{number}"}
    ]
    assert set(sizes) <= {872000}, sizes


def user(text):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


# Only a gateway that hangs lets a client wait this long. An answer writes up to 20 files and database rows, one after the
# other, and each one waits for the disk. On the busy Windows host one answer took 10 s, all of it in fsync (measured). So
# no test may take a slow disk for a lost answer. A test whose client shall leave sets its own patience.
ANSWER_S = 60.0


class Client:
    """The coding client: it repeats a failed request, runs each tool call that it gets, and sends the whole history."""

    def __init__(self, h, number=1, *, stream=True):
        raw = json.dumps([CAP["headers"], CAP["body"]])
        self.headers, self.body = json.loads(raw.replace("4000-8000-0000000000", f"4000-8000-0000000{number:03d}"))
        self.h, self.number, self.ran, self.failures = h, number, [], []
        self.body["stream"] = stream
        self.turn, self.patience, self.token = 0, ANSWER_S, TOKEN
        self.message = ""
        self.padding = ""  # what each tool prints beside its result
        self.give_up = 0  # failed tries of one request, before the client starts a new turn instead

    def turn_id(self, name):
        self.headers.update({"x-codex-turn-id": name, "turn-id": name})

    def say(self, text="go on"):
        """A new message of the user has a new turn ID and is a new task."""
        self.turn += 1
        self.turn_id(f"turn-{self.turn}")
        self.body["input"] = [*self.body["input"], user(f"{text} task-{self.number}-{self.turn}")]
        return self

    def post(self, body=None, headers=None):
        """One request. The client leaves when its patience ends, also in the middle of a stream."""
        auth = {"Authorization": f"Bearer {self.token}", **(headers or self.headers)}
        end, lines = time.monotonic() + self.patience, []
        try:
            with httpx.stream(
                "POST", self.h.base + PATH, json=body or self.body, headers=auth, timeout=self.patience
            ) as reply:
                for line in reply.iter_lines():
                    lines.append(line)
                    if time.monotonic() > end:
                        raise httpx.ReadTimeout("no answer")
        except httpx.TransportError as exc:
            self.failures.append((0, type(exc).__name__, None))
            return None
        text = "\n".join(lines)
        if reply.status_code != 200:
            error = json.loads(text)["error"]
            self.failures.append((reply.status_code, error.get("code"), reply.headers.get("Retry-After")))
            self.message = error["message"]
            return None
        if "text/event-stream" not in reply.headers["content-type"]:
            return json.loads(text)
        last = sse_events(text)[-1]
        self.last = last
        if last["type"] != "response.completed":
            self.failures.append((200, last["type"], None))
            return None
        return last["response"]

    def recovery_state(self):
        """Snapshot only this client's pool route and member records. Never include request or result content."""
        h = self.h
        snapshot = {"binding": None, "receipt": None, "pause": None}
        db_path = h.pool_config.root / "affinity.sqlite3"
        if not db_path.exists():
            return snapshot
        req = provider_bridge.parse_request(
            self.body, self.headers, wire="responses", defaults=provider_bridge.RequestDefaults()
        )
        principal = next(p for p in h.config["principals"] if p.token_sha256 == http_server.hash_token(self.token))
        scope = pool.digest(principal.principal_id, h.pool_config.id, req.agent_name, req.lane)
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute(
                "SELECT data FROM routes WHERE scope=? AND conversation=?", (scope, pool.digest(req.conv_id))
            ).fetchone()
            if not row:
                return snapshot
            route = json.loads(row[0])
            intent = route["intent"]
            snapshot.update(open_intent=bool(intent), open_since=route.get("open_since"), pending=len(route["pending"]))
            if not intent:
                row = db.execute(
                    "SELECT intent FROM completed WHERE scope=? AND json_extract(intent, '$.binding')=? "
                    "ORDER BY rowid DESC LIMIT 1",
                    (scope, route["binding"]),
                ).fetchone()
                intent = json.loads(row[0]) if row else None
        member = next((m for m in h.members if m.account == (intent or route)["account"]), None)
        if member is None:
            return snapshot
        home = member.profile.codex_home
        data = (
            replay.Receipt(home / ".dot_bridge" / "replay" / (intent["receipt_key"] + ".json")).data if intent else {}
        )
        if data:
            fields = ("state", "phase", "generation", "checks", "first_seen", "outage_started", "abandoned", "held")
            snapshot["receipt"] = {k: data[k] for k in fields if k in data}
        key = data.get("key")
        if not key:
            issuer = pool.digest(pool.digest(scope, route["revision"]), member.account)
            account = http_server._account_id(h.dispatcher._get_clients(member.profile), member)
            owner = provider_bridge._sha(provider_bridge.compact([issuer, member.profile.name, account]))
            key = provider_bridge.binding_key(owner, (intent or route)["binding"], req.agent_name, req.lane)
        state = h.server.bridge._states.get(str(home))
        cached = next((b for b in state.store.known() if b.key == key), None) if state else None
        binding = cached or provider_bridge.BindingStore(home / ".dot_bridge" / "bindings").get(key)
        if binding:
            snapshot["binding"] = dict(
                generation=binding.generation,
                locked=cached and cached.lock.locked(),
                owner=bool(binding.owner),
                fenced=binding.fenced,
                handle=getattr(binding.handle, "status", None),
            )
            if pause := binding.paused:
                snapshot["pause"] = dict(
                    calls=len(pause.get("calls", {})),
                    acknowledged=len(pause.get("acknowledged", [])),
                    uncertain_since=pause.get("uncertain_since"),
                )
        return snapshot

    def stuck(self):
        try:
            state = self.recovery_state()
        except (OSError, sqlite3.Error, ValueError, KeyError, StopIteration, BridgeError) as exc:
            state = {"snapshot_error": type(exc).__name__}
        return (
            f"stuck worker {self.number}: {self.failures[-3:]} of {len(self.failures)}; "
            f"last HTTP refusal={self.message!r}; recovery={state}"
        )

    def send(self, seconds=2 * ANSWER_S):
        end, tries = time.monotonic() + seconds, 0
        while (response := self.post()) is None:
            tries += 1
            if self.give_up and tries % self.give_up == 0:
                self.turn_id(f"turn-{self.turn}-{len(self.failures)}")
                self.body["input"] = [*self.body["input"], user("please continue")]
                # On a busy machine no answer might ever come in time. A socket takes no unlimited number of seconds.
                self.patience = min(self.patience * 1.5, max(self.patience, 600.0))
            assert self.failures[-1][0] in (0, 200, 429, 500, 502, 503, 504), (
                f"lost worker {self.number}: {self.failures} {self.message}"
            )
            assert time.monotonic() < end, self.stuck()
            time.sleep(0.1)
        return response

    def take(self, response):
        """Run the tool calls of an answer. True: the turn goes on."""
        calls = [i for i in response["output"] if i["type"] == "custom_tool_call"]
        self.body["input"] = [*self.body["input"], *response["output"]]
        for call in calls:
            self.ran.append(call["input"])
            text = f"result of {call['input']} {self.padding}"
            self.body["input"].append(dict(type="custom_tool_call_output", call_id=call["call_id"], output=text))
        return bool(calls)

    def work(self, seconds=2 * ANSWER_S):
        while self.take(response := self.send(seconds)):
            pass
        return response["output_text"]


def test_healthy_conversation_keeps_its_member(h):
    """One turn for each message, each on the same thread."""
    h.service.steps = 3
    clients = [Client(h, n) for n in range(4)]
    for client in clients:
        for turn in (1, 2):
            assert client.say().work() == "finished after 3"
            assert client.ran[-3:] == [f"task-{client.number}-{turn} step {step}" for step in range(3)]
        assert not client.failures and len(client.ran) == 6
    assert Counter(h.where()) == dict(a=4, b=4) and len(h.asb.forks) == 4


# --- a: the answer is lost after the turn was admitted ---


def lose_submission(client):
    client.h.service.lose["ADD_USER_MESSAGE"] = 1


def lose_delivery(client):
    client.take(client.send())
    client.h.service.lose["RESPOND_SERVER_REQUEST"] = 1


FAULTS = {"submission": lose_submission, "delivery": lose_delivery}


def intents(h):
    """The open turns that the pool remembers: conversation key to intent."""
    with closing(sqlite3.connect(h.pool_config.root / "affinity.sqlite3")) as db:
        rows = db.execute("SELECT conversation, data FROM routes").fetchall()
    return {key: data["intent"] for key, raw in rows if (data := json.loads(raw))["intent"]}


@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
@pytest.mark.parametrize("known", ["listed", "unlisted", "silent"])
@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("later", ["repeat", "new"])
def test_lost_answer_ends_by_itself(h, fault, later, known, restart, monkeypatch):
    """The service knows the turn, does not know it, or lists it as running without any progress."""
    if (fault, later, known) == ("delivery", "new", "silent"):
        # Keep the silent Attach read inside the synthetic client's six-second budget.
        monkeypatch.setattr(provider_bridge, "DELIVERY_WAIT_S", 2.0)
    client = Client(h).say()
    FAULTS[fault](client)
    h.service.unlisted, h.service.silent = known == "unlisted", known == "silent"
    client.patience = 1.0
    first = client.post()
    if restart:
        h.restart()
    if later == "new" and first is None:
        h.service.silent = False
        client.say()
    client.patience = ANSWER_S
    h.service.wake(old=later == "repeat")
    if first is None or client.take(first):
        assert client.work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1 and not h.service.running() and not intents(h)
    assert client.say().work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1


# --- b: a short fault of the service ---


@pytest.mark.parametrize("later", ["repeat", "new"])
@pytest.mark.parametrize("fault", ["submission", "delivery", "stream"])
def test_short_fault_of_the_service(h, fault, later):
    client = Client(h).say()
    if fault == "delivery":
        client.take(client.send())
    client.patience = 1.5
    if fault == "stream":
        h.service.silent = True
        threading.Timer(0.5, lambda: setattr(h.service, "down", True)).start()
    else:
        h.service.down = True
    for _ in range(3):
        assert client.post() is None
    client.patience = ANSWER_S
    h.service.down = False
    h.service.wake(old=True)
    if later == "new":
        client.say()
    assert client.work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1 and not intents(h)
    assert client.say().work() == "finished after 1"


def test_lost_stream_after_a_lost_delivery(h):
    """The reader still holds the call whose result got through without a reply, and then it loses its stream."""
    h.service.steps = 3
    client = Client(h).say()
    client.take(client.send())
    h.service.lose["RESPOND_SERVER_REQUEST"] = 1
    client.take(client.send())
    h.service.down = True
    time.sleep(0.2)
    h.service.down = False
    assert client.work() == "finished after 3"
    assert max(Counter(client.ran).values()) == 1 and len(h.asb.added) == 1


def results(h):
    """What the service took: the call and the result, in order."""
    return [(rid, re.findall(r"result of task-1-1 step \d+", text) or text) for rid, text in h.service.taken]


@pytest.mark.parametrize("then", ["repeat", "new"])
def test_result_after_a_lost_reply_reaches_the_model(h, then):
    """The reader still shows a call whose result got through without a reply. The next result meets a service that is
    offline. The old call is no proof that the service took that one too."""
    h.service.steps = 4
    client = Client(h, stream=False).say()
    client.take(client.send())
    h.service.lose["RESPOND_SERVER_REQUEST"] = 1
    client.take(client.send())
    assert client.ran == ["task-1-1 step 0", "task-1-1 step 1"] and len(h.service.taken) == 1
    h.service.down = True
    assert client.post() is None
    h.service.down = False
    client.patience = 3.0
    if then == "new":
        client.post()
        h.service.fail(1)
        client.turn_id("turn-1-again")
        client.body["input"] = [*client.body["input"], user("please continue")]
        client.patience = ANSWER_S
    assert client.work() == "finished after 4"
    assert client.ran == [f"task-1-1 step {step}" for step in range(4)]
    if then == "repeat":
        assert results(h) == [(f"turn-1-{step}", [f"result of task-1-1 step {step}"]) for step in range(4)]
    assert not any("returned no result" in text for _, text in h.service.taken)


# --- a tool result that the service refuses for its size ---

TOO_LARGE = "This tool result is too large: 2.00 MB"


def without_pool(h, route):
    """The same gateway for one account, on Dot credits or on the other credits."""
    h.stop()
    h.config.pop("dot_pool")
    if route == "codex":
        h.config.update(force_plane="subagent", allow_codex_credits=True)
    h.start()


def large_result(h, **options):
    """A client whose second tool result of three has two million characters. The service takes one and a half."""
    h.service.steps, h.service.largest = 3, 1_500_000
    client = Client(h, **options).say()
    client.take(client.send())
    client.padding = "x" * 2_000_000
    client.take(client.send())
    client.padding = ""
    return client


@pytest.mark.parametrize("stream", [True, False], ids=["sse", "json"])
@pytest.mark.parametrize("route", ["pool", "dot", "codex"])
def test_model_learns_that_its_tool_result_was_too_large(h, route, stream, caplog):
    if route != "pool":
        without_pool(h, route)
    client = large_result(h, stream=stream)
    assert client.work() == "finished after 3" and not client.failures
    assert client.ran == [f"task-1-1 step {step}" for step in range(3)]
    calls = [(rid, success) for rid, _, success in h.service.offered]
    # The large result goes out once. The note answers the same call, and the worker goes on with its turn.
    assert calls == [("turn-1-0", True), ("turn-1-1", True), ("turn-1-1", False), ("turn-1-2", True)]
    note = h.service.taken[1][1]
    assert TOO_LARGE in note and "limit" not in note and "xxx" not in note and len(note) < 600
    assert len(h.asb.added) == 1 and not h.asb.interrupts
    row = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("tool_result_too_large"))
    assert json.loads(row.split(" ", 1)[1])["result_bytes"] > 2_000_000
    # The client keeps the large result in its history. The next message does not send it again.
    assert client.say().work() == "finished after 3" and not client.failures
    assert len(h.asb.added) == 2 and len(h.asb.added[1]["text"]) < 10_000


def test_note_names_the_limit_only_if_the_service_does(h):
    text = "Error, decoded message length too large: found 2000123 bytes, the limit is: 1500000 bytes"
    h.service.refusal = {"code": "out_of_range", "message": text}
    assert large_result(h).work() == "finished after 3"
    assert f"{TOO_LARGE}, limit 1.50 MB." in h.service.taken[1][1]


def test_note_replaces_only_the_large_result(h):
    """The text that the user added while the tool ran is in the same answer. It still reaches the model."""
    client = large_result(h)
    client.body["input"].append(user("also look at the second page"))
    assert client.work() == "finished after 3" and not client.failures
    assert TOO_LARGE in h.service.taken[1][1] and "also look at the second page" in h.service.taken[1][1]


@pytest.mark.parametrize("route", ["pool", "dot"])
def test_lost_reply_to_the_note_sends_no_large_result_again(h, route):
    if route != "pool":
        without_pool(h, route)
    client = large_result(h)
    respond = h.asb.respond_server_request

    def offline(*args, **kwargs):
        if h.service.offered[-1][0] == "turn-1-1":
            h.asb.respond_server_request = respond
            raise AsbRpcError("no reply", method=RPC_METHODS["RESPOND_SERVER_REQUEST"], status_code=504)
        return respond(*args, **kwargs)

    h.asb.respond_server_request = offline
    assert client.work() == "finished after 3"
    assert [size > 1_500_000 for rid, size, _ in h.service.offered if rid == "turn-1-1"] == [True, False]
    assert TOO_LARGE in h.service.taken[1][1] and len(h.asb.added) == 1


@pytest.mark.parametrize("after", ["closed", "failed"])
def test_refusal_that_also_ends_the_call(h, after, monkeypatch):
    """Then no note can arrive. The conversation goes on from its history, as after each lost turn."""
    monkeypatch.setattr(provider_bridge, "DELIVERY_WAIT_S", 2)
    h.service.after_refusal = after
    client = large_result(h)
    client.patience = 10.0
    assert client.work() == "finished after 3"
    assert client.ran == [f"task-1-1 step {step}" for step in range(3)]
    assert sum(size > 1_500_000 for _, size, _ in h.service.offered) == 1


@pytest.mark.parametrize("fault", ["small", "other"])
def test_other_refusals_get_no_note_about_the_size(h, fault):
    """A small result, or another code: the size is not the reason."""
    client = large_result(h)
    if fault == "small":
        client.body["input"][-1]["output"] = "x" * 10_000
        h.service.largest = 5_000
    else:
        h.service.refusal = {"code": "invalid_argument", "message": "synthetic"}
    assert client.post() is None and client.failures
    assert len(h.service.taken) == 1 and all(success for _, _, success in h.service.offered)


def lost_delivery_after_a_change(h, change, taken):
    """One account. The client changes something during the turn, and then the reply to its tool result gets lost."""
    without_pool(h, "dot")
    h.service.steps = 3
    client, respond = Client(h).say(), h.asb.respond_server_request
    client.take(client.send())
    client.take(client.send())
    if change == "instructions":
        client.body["instructions"] = "It is 12:01 now."
    elif change == "tools":
        client.body["tools"] = [dict(type="function", name="more", parameters={"type": "object", "properties": {}})]

    def lose(*args, **kwargs):
        h.asb.respond_server_request = respond
        if taken:
            respond(*args, **kwargs)
        raise AsbRpcError("no reply", method=RPC_METHODS["RESPOND_SERVER_REQUEST"], status_code=504)

    h.asb.respond_server_request = lose
    assert client.post() is None and client.failures == [(503, "upstream_unavailable", "1")]
    return client


@pytest.mark.parametrize("taken", [True, False], ids=["taken", "not_taken"])
@pytest.mark.parametrize("change", ["nothing", "instructions", "tools"])
def test_first_repeat_settles_a_lost_delivery(h, change, taken, monkeypatch):
    """The worker is ours and still in this turn. New instructions or tools do not make it somebody else's."""
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 20)
    monkeypatch.setattr(provider_bridge, "UNCERTAIN_S", 20)
    client = lost_delivery_after_a_change(h, change, taken)
    assert client.work() == "finished after 3" and len(client.failures) == 1
    assert client.ran == [f"task-1-1 step {step}" for step in range(3)]
    assert [rid for rid, _ in results(h)] == ["turn-1-0", "turn-1-1", "turn-1-2"] and len(h.asb.added) == 1


@pytest.mark.parametrize("taken", [True, False], ids=["taken", "not_taken"])
def test_a_new_conversation_beside_a_lost_delivery_repeats_no_finished_step(h, taken):
    """The history holds the result, so the new turn goes on after it. Nobody runs what the open turn still asks for."""
    client = lost_delivery_after_a_change(h, "nothing", taken)
    assert "Do not move it to a new conversation" in client.message
    other = Client(h, 2)
    other.body["input"] = client.body["input"]
    assert other.work() == "finished after 3"
    assert client.ran + other.ran == [f"task-1-1 step {step}" for step in range(3)]
    assert len(h.service.running()) == 1 and h.service.running()[0]["open"]


@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
@pytest.mark.parametrize("shows", ["text", "old_call"])
def test_older_output_is_no_proof_of_a_delivery(h, shows, restart):
    """The result was not taken. A new reader repeats older output of the turn and shows the open call only later."""
    h.service.steps = 3
    client, attach, late = Client(h, stream=False).say(), h.asb.attach, []
    client.take(client.send())
    h.service.lose["RESPOND_SERVER_REQUEST"] = 1
    client.take(client.send())

    def replaying(thread, *, on_connected=None, **kw):
        if late:
            turn = [turn for turn in h.service.turns.values() if turn["thread"] == thread][-1]
            on_connected()
            on_connected = None
            yield h.service.text(turn, "I look.") if shows == "text" else h.service.call(turn | {"open": "turn-1-0"})
            time.sleep(2.5)  # The gateway asks for the state of the turn after two seconds.
        yield from attach(thread, on_connected=on_connected, **kw)

    h.asb.attach = replaying
    h.service.down = True
    late.append(True)
    assert client.post() is None
    h.service.down = False
    if restart:
        h.restart()
    client.patience = 10.0
    assert client.work() == "finished after 3"
    assert client.ran == [f"task-1-1 step {step}" for step in range(3)]
    assert results(h) == [(f"turn-1-{step}", [f"result of task-1-1 step {step}"]) for step in range(3)]


def test_result_during_a_refused_sign_in_reaches_the_model_after_the_next_one(h):
    """The sign-in ends while a result is on its way. The client hears it each time. Then somebody signs in again."""
    h.service.steps = 3
    client, refused = Client(h, stream=False).say(), []

    def guarded(real):
        def call(*args, **kwargs):
            if refused:
                raise AuthError("signed out")
            return real(*args, **kwargs)

        return call

    for name in ("attach", "list_turns", "respond_server_request"):
        setattr(h.asb, name, guarded(getattr(h.asb, name)))
    client.take(client.send())
    client.take(client.send())
    refused.append(True)
    for _ in range(3):
        assert client.post() is None and client.failures[-1][:2] == (401, "auth_error")
    refused.clear()
    assert client.work() == "finished after 3"
    assert client.ran == [f"task-1-1 step {step}" for step in range(3)] and len(h.asb.added) == 1
    assert results(h) == [(f"turn-1-{step}", [f"result of task-1-1 step {step}"]) for step in range(3)]


@pytest.mark.parametrize("always", [False, True], ids=["once", "always"])
def test_thread_that_nobody_may_read_goes_on_from_the_history(h, always):
    """The result was not taken. The history says that the turn runs, but the service refuses a reader."""
    h.service.steps = 3
    client, attach, refused = Client(h, stream=False).say(), h.asb.attach, []
    client.take(client.send())
    client.take(client.send())

    def refusing(thread, **kw):
        if refused and thread == h.asb.added[0]["thread"]:
            if not always:
                refused.clear()
            raise ThreadNotFoundError("gone", method=RPC_METHODS["ATTACH"], rpc_code="NOT_FOUND", status_code=404)
        yield from attach(thread, **kw)

    h.asb.attach = refusing
    h.service.down = True
    assert client.post() is None
    refused.append(True)
    h.service.down = False
    assert client.work() == "finished after 3"
    assert client.ran == [f"task-1-1 step {step}" for step in range(3)] and len(h.asb.added) == 2


@pytest.mark.parametrize("model", ["writes", "is silent", "wrote before"])
def test_only_a_turn_that_still_writes_goes_on_at_the_limit(h, monkeypatch, model):
    """The service took the result, but its reply got lost. No call follows until the limit."""
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 3.0)
    monkeypatch.setattr(provider_bridge, "DELIVERY_WAIT_S", 2)
    monkeypatch.setattr(provider_bridge, "REPLAY_S", 0.5)
    client, attach, finish = Client(h).say(), h.asb.attach, h.service.finish
    client.take(client.send())

    def slowly(turn, text):
        def write():
            end = time.monotonic() + 9
            while time.monotonic() < end and turn["row"]["status"] == RUNNING:
                h.asb.feed(turn["thread"]).put(h.service.text(turn, "word "))
                time.sleep(0.1)
            if turn["row"]["status"] == RUNNING:
                finish(turn, text)

        if model == "writes":
            threading.Thread(target=write, daemon=True).start()

    def repeating(thread, *, on_connected=None, **kw):
        if model == "wrote before":
            on_connected and on_connected()
            on_connected = None
            yield h.service.text(next(iter(h.service.turns.values())), "I look.")
        yield from attach(thread, on_connected=on_connected, **kw)

    h.service.finish, h.asb.attach = slowly, repeating
    h.service.lose["RESPOND_SERVER_REQUEST"] = 1
    if model == "writes":
        client.patience = 30.0
        assert client.work().endswith("finished after 1") and not h.asb.interrupts and len(h.asb.added) == 1
    else:
        until(lambda: client.post() or h.asb.interrupts[:1] == ["turn-1"], 60)
    assert client.ran == ["task-1-1 step 0"]


def test_failed_turn_and_then_a_short_fault(h):
    """The failure of the turn is reported. The repeat then meets a service that does not answer."""
    client = Client(h).say()
    h.service.silent = True

    def fail():
        until(h.service.running)
        time.sleep(0.3)
        h.service.fail(1)

    threading.Thread(target=fail).start()
    assert client.post() is None and client.failures[-1] == (200, "response.failed", None)
    h.service.silent, h.service.down = False, True
    for _ in range(2):
        assert client.post() is None
    h.service.down = False
    assert client.work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1 and not h.service.running()


@pytest.mark.parametrize("later", ["repeat", "new"])
def test_result_for_a_failed_turn_reaches_the_next_one(h, later):
    """The delivery failed, and then the turn. The next turn must not ask for the same tool call again."""
    client = paused(h)
    h.service.down = True
    assert client.post() is None
    h.service.down = False
    real = h.asb.list_turns

    def fail_after_the_lookup(*args, **kwargs):
        try:
            return copy.deepcopy(real(*args, **kwargs))
        finally:
            h.service.fail(1)

    h.asb.list_turns = fail_after_the_lookup
    first = client.post()
    h.asb.list_turns = real
    if first is None and later == "new":
        client.turn_id("next")
        client.body["input"] = [*client.body["input"], user("please continue")]
    if first is None or client.take(first):
        assert client.work() == "finished after 1"
    assert client.ran == ["task-1-1 step 0"] and not h.service.running()


# --- c: a refusal before anything was sent ---


CAUSES = dict(
    store=lambda: BridgeError("The receipt store is busy.", code="server_busy"),
    file=lambda: PermissionError("The file is open."),
    login=lambda: AuthError("No token."),
    worker=lambda: BridgeError("No free worker.", code="worker_unavailable"),
)


@pytest.mark.parametrize("later", ["repeat", "new"])
@pytest.mark.parametrize("cause", CAUSES)
def test_refusal_before_submission_leaves_no_mark(h, monkeypatch, cause, later):
    client = Client(h).say()
    assert client.work() == "finished after 1"
    sent = len(h.asb.added)

    def fail(*args, **kwargs):
        raise CAUSES[cause]()

    client.say()
    with monkeypatch.context() as m:
        if cause == "worker":
            h.refuse.update(a=CAUSES[cause], b=CAUSES[cause])
        else:
            m.setattr(*((h.server.bridge, "open") if cause == "login" else (replay, "claim")), fail)
        assert client.post() is None
    h.refuse.clear()
    assert len(h.asb.added) == sent and not intents(h), client.failures
    if later == "new":
        client.say()
    assert client.work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1


@pytest.mark.parametrize("recorded", [False, True], ids=["nothing", "submission"])
def test_receipt_of_a_live_writer_proves_nothing(h, monkeypatch, recorded):
    """Another process works on the same request. Only what it recorded says whether the request may run."""
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.2)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 1.0)
    claim, paths, owns, leave = replay.claim, [], threading.Event(), threading.Event()

    def writer(root, key):
        with replay.owned(root, key):
            owns.set()
            leave.wait(30)
            if recorded:
                entry = dict(state="submitting", phase="dispatching", client_message_id="m", key="elsewhere")
                paths[0].write_text(json.dumps(entry | {"created_at": time.time()}))

    def after_the_writer(home, key, **kwargs):
        if not paths:
            root = home / ".dot_bridge" / "replay"
            root.mkdir(parents=True, exist_ok=True)
            paths.append(root / (key + ".json"))
            threads.append(threading.Thread(target=writer, args=(root, key)))
            threads[0].start()
            assert owns.wait(5)
        return claim(home, key, **kwargs)

    threads = []
    monkeypatch.setattr(replay, "claim", after_the_writer)
    client, later = Client(h).say(), Client(h)
    later.turn = 5
    later.say()
    try:
        for each in (client, client, later, later):
            assert each.post() is None and each.failures[-1][0] == 503, each.failures
            time.sleep(0.6)
        assert not h.asb.added
    finally:
        leave.set()
        threads[0].join()
    if recorded:
        # Check the new receipt before its recovery grace expires, even if the client was descheduled.
        with monkeypatch.context() as m:
            m.setattr(replay, "MAX_UNCERTAIN_S", float("inf"))
            assert client.post() is None and not h.asb.added
    assert client.work() == "finished after 1"
    assert len(h.asb.added) == 1 and not intents(h)


# --- d: the same history under another thread ID ---


def paused(h, *, number=1, headers=None):
    """A conversation that waits for the result of a tool call. The client has it already."""
    client = Client(h, number).say()
    if headers is not None:
        client.headers = headers
    assert client.take(client.send())
    return client


def test_same_history_under_a_new_thread_id(h):
    client = paused(h)
    other = Client(h, 2)
    other.body["input"] = client.body["input"]
    assert other.work() == "finished after 1"
    assert client.work() == "finished after 1"
    assert client.ran == ["task-1-1 step 0"] and not other.ran
    assert len({row["thread"] for row in h.asb.added}) == 2


@pytest.mark.parametrize("identity", ["thread", "none"])
def test_edited_history_while_a_call_waits(h, identity):
    client = paused(h, headers={"thread-id": "conversation"} if identity == "thread" else {})
    edited = [i for i in client.body["input"] if i["type"] in ("custom_tool_call", "custom_tool_call_output")]
    client.body["input"] = [*client.body["input"][:1], user("a summary of the earlier work"), *edited]
    assert client.say().work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1


def test_result_without_its_call_is_still_refused(h):
    client = paused(h)
    other = Client(h, 2)
    other.body["input"] = [i for i in client.body["input"] if i["type"] != "custom_tool_call"]
    assert other.post() is None and "complete client history" in other.message
    assert len(h.asb.added) == 1


# --- e: a member at its limit ---


@pytest.fixture
def clock(monkeypatch):
    now = Mock(return_value=time.time())
    monkeypatch.setattr(dot_limits, "time", Mock(time=now))
    return now


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "json"])
@pytest.mark.parametrize("known", [False, True], ids=["new", "owner"])
def test_due_member_is_tested_by_the_gateway(h, clock, known, stream):
    """The other member is free. No request of a worker finds out whether the limit is over."""
    client = Client(h, stream=stream).say()
    if known:
        assert client.work() == "finished after 1" and h.where() == ["a"]
        client.say()
    dot_limits.remember_worker(h.members[0].profile.codex_home, typed("limit"), turn="earlier")
    clock.return_value += 601
    h.service.limited.add("a")
    others = [Client(h, n, stream=stream).say() for n in (2, 3)]
    sent = len(h.asb.added)
    for each in (client, *others):
        assert each.work() == "finished after 1" and not each.failures
    turns = [(row["test"], h.service.owner[row["thread"]]) for row in h.asb.added[sent:]]
    assert turns.count((False, "b")) == 3 and (False, "a") not in turns
    until(lambda: [row["test"] for row in h.asb.added].count(True) == 1)
    h.service.limited.clear()
    clock.return_value += 1300
    assert Client(h, 4).say().work() == "finished after 1"
    until(lambda: [row["test"] for row in h.asb.added].count(True) == 2)
    until(lambda: not dot_limits.health(h.members[0].profile.codex_home).get("probe_due"))
    assert Client(h, 5).say().work() == "finished after 1" and h.where()[-1] == "a"


def test_member_without_a_login_is_not_free(h, clock):
    """The due member is the only one that can take the request."""
    h.service.steps = 0
    home = h.members[0].profile.codex_home
    dot_limits.remember_worker(home, typed("limit"), turn="earlier")
    (h.members[1].profile.codex_home / "auth.json").unlink()
    clock.return_value += 601
    assert Client(h, stream=False).say().work() == "finished after 0"
    assert h.where() == ["a", "a"] and [row["test"] for row in h.asb.added] == [True, False]


# --- the wait, its end and the way out ---


def lost(h, client, **state):
    """The reply of the submission is lost, and the service does not list the turn."""
    # Hide the lost submission only once it exists. Its pre-dispatch read must see prior turns.
    h.service.lose["ADD_USER_MESSAGE"], h.service.unlisted = 1, "lost"
    vars(h.service).update(state)
    assert client.post() is None
    return client


def test_refusals_name_the_wait_and_the_way_out(h, monkeypatch):
    client = lost(h, Client(h).say())
    monkeypatch.setattr(replay, "OUTAGE_RETRY_S", 3)
    assert client.say().post() is None
    status, _, delay = client.failures[-1]
    assert (status, delay) == (503, "3") and "dot_bridge --profile a replay resolve" in client.message
    config = json.dumps([dict(id="fixture", members=["a", "b"], principals=["x"], share_history=True)])
    folder = h.home / ".dot_bridge"
    folder.mkdir(exist_ok=True)
    (folder / "dot-pools.json").write_text(config)
    monkeypatch.setattr(profiles, "_resolve_pool", lambda *_: h.pool_config)
    (folder / "pools").mkdir()
    shutil.copytree(h.pool_config.root, folder / "pools" / http_server.hash_token("fixture"))
    (row,) = replay.pool_status(h.dispatcher.profile_ctx)
    assert row["pool"] == "fixture" and row["member"] == "a" and row["phase"] == "dispatching"
    command = row["suggested_action"].split()
    assert command[:-1] == ["dot_bridge", "--profile", "a", "replay", "resolve"]
    assert replay.resolve(h.members[0].profile.codex_home, command[-1], h.asb)["status"] == "recovery_requested"
    assert client.work() == "finished after 1"
    assert not intents(h) and not affinity.open_intents(h.pool_config.root)


def test_new_turn_is_visible_once_in_the_log(h):
    client = lost(h, Client(h).say())
    first = dict(client.body), dict(client.headers)
    client.say()
    assert client.work() == "finished after 1"
    outcomes = [row.get("replay_outcome") for row in h.log(2)]
    assert outcomes.count("isolated_rebuild") == 1
    # The replaced request never runs again.
    assert client.post(*first) is None and client.failures[-1][:2] == (409, "conversation_conflict")
    assert len(h.asb.added) == 2 and len(h.asb.interrupts) == 1


def test_a_running_turn_is_stopped_before_the_next_one(h):
    client = lost(h, Client(h).say(), silent=True)
    h.service.silent = h.service.unlisted = False
    order = []
    for name in ("interrupt_turn", "add_user_message"):
        real = getattr(h.asb, name)
        setattr(h.asb, name, lambda *a, _n=name, _f=real, **kw: (order.append(_n), _f(*a, **kw))[1])
    assert client.say().work() == "finished after 1"
    assert order[:2] == ["interrupt_turn", "add_user_message"] and not h.service.running()


def test_the_lost_turn_is_stopped_and_not_an_earlier_one(h):
    """A tool call waits, the client sends a new message instead, and the reply of that submission is lost."""
    client = paused(h)
    h.service.silent = True
    lost(h, client.say())
    h.service.silent = h.service.unlisted = False
    assert client.say().work() == "finished after 1"
    assert not h.service.running() and [t["row"]["status"] for t in h.service.turns.values()].count(COMPLETED) == 1


@pytest.mark.parametrize("later", ["repeat", "new"])
@pytest.mark.parametrize("error", [AuthError, DotWorkerLimitError], ids=["login", "limit"])
def test_new_turn_uses_the_free_member(h, error, later):
    """The member of the lost turn takes no work. The conversation goes on at the other one."""
    client = lost(h, Client(h).say())
    assert h.where() == ["a"]
    h.refuse["a"] = lambda: error("refused")
    if later == "new":
        client.say()
    assert client.work() == "finished after 1"
    assert set(h.where()[1:]) == {"b"} and max(Counter(client.ran).values()) == 1


@pytest.mark.parametrize("later", ["repeat", "new"])
@pytest.mark.parametrize("damage", ["receipt", "account"])
def test_unreadable_evidence_has_a_time_limit(h, damage, later):
    """Nobody can ask about the turn. After the limit the history starts anew, also after a restart."""
    client = lost(h, Client(h).say())
    if damage == "receipt":
        for path in (h.members[0].profile.codex_home / ".dot_bridge" / "replay").glob("*.json"):
            path.write_text("damaged")
    else:
        account = h.dispatcher._get_clients(h.members[0].profile).backend.auth.read.return_value
        account.account_id = "somebody else"
    if later == "new":
        client.say()
    assert client.post() is None and len(h.asb.added) == 1
    h.restart()
    assert client.work() == "finished after 1"
    assert h.where()[1:] == ["b"] or damage == "receipt"
    assert max(Counter(client.ran).values()) == 1 and not intents(h)


@pytest.mark.parametrize("fault", FAULTS)
def test_client_without_a_turn_id(h, fault):
    client = Client(h).say()
    client.headers = {"thread-id": "conversation"}
    client.body.pop("client_metadata")
    FAULTS[fault](client)
    h.service.unlisted = True
    client.post()
    client.body["input"] = [*client.body["input"], user("go on task-1-2")]
    assert client.work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1 and not intents(h)


@pytest.mark.parametrize("damage", ["receipt", "none"])
def test_clock_that_was_set_back_does_not_block(h, monkeypatch, damage):
    """The wait began at a time that now lies one hour ahead."""
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 1.5)
    client = lost(h, Client(h).say())
    if damage == "receipt":
        for path in (h.members[0].profile.codex_home / ".dot_bridge" / "replay").glob("*.json"):
            path.write_text("damaged")
    assert client.say().post() is None and len(h.asb.added) == 1
    with closing(sqlite3.connect(h.pool_config.root / "affinity.sqlite3")) as db, db:
        for key, raw in db.execute("SELECT conversation, data FROM routes").fetchall():
            data = json.loads(raw)
            assert data["open_since"]
            data["open_since"] += 3600
            db.execute("UPDATE routes SET data=? WHERE conversation=?", (json.dumps(data), key))
    assert client.work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1 and not intents(h)


@pytest.mark.parametrize("cause", ["receipt", "member"])
def test_client_is_still_there_when_the_long_wait_ends(h, monkeypatch, cause):
    """Nobody can be asked for 15 minutes. The real client repeats about 30 times and keeps Retry-After."""
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 900.0)
    client = lost(h, Client(h).say())
    if cause == "receipt":
        for path in (h.members[0].profile.codex_home / ".dot_bridge" / "replay").glob("*.json"):
            path.write_text("damaged")
    else:
        h.stop()
        h.pool_config = replace(h.pool_config, members=tuple(h.members[1:]), revision="other")
        h.start()
    passed = 0
    clock = Mock(wraps=time)
    start = time.time()
    clock.time.side_effect = lambda: start + passed
    epoch = time.monotonic()
    clock.monotonic.side_effect = lambda: epoch + passed
    monkeypatch.setattr(pool, "time", clock)
    monkeypatch.setattr(replay, "time", clock)
    for _ in range(30):
        if response := client.post():
            break
        status, _, delay = client.failures[-1]
        assert status == 503 and 1 <= int(delay) <= 45
        passed += int(delay)
    assert response, f"the client gave up after {passed} s"
    assert 895 <= passed <= 910
    assert client.take(response) and client.work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1 and len(h.asb.added) == 2


def leave(h, client):
    """Disconnect after the gateway records admission. End the service turn after the gateway records the disconnect."""

    def admitted():
        active = {turn["row"]["id"] for turn in h.service.running()}
        for member in h.members:
            for path in replay._pending_paths(member.profile.codex_home):
                saved = replay.Receipt(path).data
                if saved.get("phase") == "admitted" and saved.get("turn_id") in active:
                    return path

    headers = {"Authorization": f"Bearer {client.token}", "Content-Type": "application/json", **client.headers}
    h.service.silent = True
    try:
        with closing(HTTPConnection(*h.server.server_address, timeout=ANSWER_S)) as connection:
            connection.request("POST", PATH, json.dumps(client.body), headers)
            path = until(admitted, ANSWER_S)
        until(lambda: replay.Receipt(path).detached(), ANSWER_S)
        for turn in h.service.running():
            h.asb.interrupt_turn(turn["thread"], turn["row"]["id"])
    finally:
        h.service.silent = False


def test_receipt_that_an_older_version_closed(h):
    """The version before did not record whether the thread has the last tool results."""
    client = Client(h).say()
    leave(h, client)
    home = next(m.profile.codex_home for m in h.members if m.profile.name == h.where()[0])
    until(lambda: replay.status(home, h.asb)["retired"] == 1)
    assert intents(h)
    h.stop()
    for path in (home / ".dot_bridge" / "replay").glob("*.json"):
        entry = json.loads(path.read_text())
        del entry["undelivered"]
        path.write_text(json.dumps(entry))
    h.start()
    assert client.say().work() == "finished after 1"
    assert max(Counter(client.ran).values()) == 1 and not intents(h)


# --- a long history ---


def long_conversation(h):
    """Four large tool results. Together they are above the limit for a transcript, 124,000 characters here."""
    h.stop()
    h.config["transcript_window_share"] = 0.05
    h.start()
    h.service.steps = 4
    client = Client(h).say()
    client.padding = "x" * 40_000
    assert client.work() == "finished after 4"
    return client


def whole(h):
    """The last new thread got the whole history."""
    text = next(row["text"] for row in reversed(h.asb.added) if "conversation_transcript" in row["text"])
    return "go on task-1-1" in text and "omitted" not in text and len(text) > 160_000


@pytest.mark.parametrize("fault", ["once", "twice", "limit", "restart"])
def test_new_start_keeps_the_whole_history(h, fault):
    """The old thread is gone, so the request is all that is left of the conversation."""
    client = long_conversation(h)
    lost(h, client.say())
    client.say()
    if fault in ("twice", "restart"):
        # The reply of the new start is lost too. Its repeat must not trim either.
        h.service.lose["ADD_USER_MESSAGE"] = 1
    if fault in ("limit", "twice"):
        # The other member takes over. It has its own check of the size.
        home = next(m.profile.codex_home for m in h.members if m.profile.name == h.where()[0])
        dot_limits.remember_worker(home, typed("limit"), turn="earlier")
    if fault == "restart":
        while h.service.lose["ADD_USER_MESSAGE"]:
            assert client.post() is None
        h.restart()
    assert client.work() == "finished after 4"
    assert whole(h) and max(Counter(client.ran).values()) == 1 and not h.service.running()


def test_new_message_after_a_lost_result_with_a_long_history(h):
    """The turn failed before it had the last result. The next message starts a new thread with all of them."""
    client = long_conversation(h)
    client.say()
    for _ in range(4):
        client.take(client.send())
    h.service.down = True
    assert client.post() is None
    h.service.down = False
    h.service.fail(1)
    client.turn_id("next")
    client.body["input"] = [*client.body["input"], user("please continue")]
    assert client.work() == "finished after 4"
    assert whole(h) and max(Counter(client.ran).values()) == 1


def test_replaced_worker_gets_the_whole_history(h):
    """The client leaves, its turn ends, and then the worker of the conversation disappears."""
    client = long_conversation(h)
    leave(h, client.say())
    home = next(m.profile.codex_home for m in h.members if m.profile.name == h.where()[0])
    until(lambda: replay.status(home, h.asb)["retired"] == 1)
    assert intents(h)
    h.stop()
    for path in (home / ".dot_bridge" / "workers").glob("registry.json*"):
        path.unlink()
    h.start()
    assert client.say().work() == "finished after 4"
    assert whole(h) and max(Counter(client.ran).values()) == 1


def test_a_rebuilt_worker_keeps_the_window_of_the_first(h):
    """Generation 1 had 828,400 tokens, and generation 2, after a cut, 258,400."""
    client = Client(h).say()
    assert client.work() == "finished after 1"
    lost(h, client.say())  # The service does not list the turn, so only a new worker can go on.
    assert client.work() == "finished after 1"
    assert len(h.asb.forks) == 2
    lost(h, client.say())
    h.stop()  # A new process knows only the records on the disk.
    h.start()
    assert client.work() == "finished after 1"
    assert len(h.asb.forks) == 3


@pytest.mark.parametrize("size, fits", [(600_000, True), (700_000, False)])
def test_a_large_history_moves_whole_or_not_at_all(h, size, fits):
    """Four results of `size` characters. 2.4 million characters are about 600,000 tokens."""
    h.service.steps = 4
    client = Client(h).say()
    client.patience, client.padding = 60, "x" * size
    assert client.work() == "finished after 4"
    [first] = set(h.where())
    h.service.limited.add(first)
    client.padding = ""
    client.say()
    if fits:
        assert client.work() == "finished after 4"
        assert h.where()[-1] != first
        text = next(r["text"] for r in reversed(h.asb.added) if "conversation_transcript" in r["text"])
        assert text.count("x" * size) == 4 and "omitted" not in text
    else:
        for _ in range(3):
            client.post()
        assert (400, "validation_error") in {f[:2] for f in client.failures}, client.failures
        assert "does not fit" in client.message and set(h.where()) == {first}


def test_history_above_the_window_is_one_named_failure(h, monkeypatch):
    """The whole history does not fit the model. A repeat reads the same failure and starts no other turn."""
    client = long_conversation(h)
    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    mono = time.monotonic()
    start = clock.time()
    recovery_clock = SimpleNamespace(time=clock.time, monotonic=lambda: mono + (clock.time() - start))
    for module in (replay, provider_bridge, pool):
        monkeypatch.setattr(module, "time", clock)
    wait_clock = replay.wait_clock
    monkeypatch.setattr(replay, "wait_clock", lambda since, stamp, source: wait_clock(since, stamp, recovery_clock))

    lost(h, client.say())
    assert len(h.asb.added) == 2 and client.failures[-1][0] == 503
    client.say()
    h.service.window = 150_000
    # Let the new message establish its wait before moving past the recovery deadline.
    for _ in range(4):
        assert client.post() is None
        if len(h.asb.added) >= 3:
            break
        clock.time.return_value += replay.MAX_OUTAGE_S + 1
    assert len(h.asb.added) == 3
    h.service.unlisted = False
    for _ in range(4):
        assert client.post() is None and client.failures[-1][1] == "response.failed", client.failures
        message = client.last["response"]["error"]["message"]
        assert "CONTEXTWINDOWEXCEEDED" in message
        assert "shorten" in message.lower()
    assert len(h.asb.added) == 3 and not intents(h)


def test_changed_pool_configuration(h):
    client = lost(h, Client(h).say())
    waiting = paused(h, number=2)
    h.stop()
    h.pool_config = replace(h.pool_config, revision="other")
    h.start()
    for each in (client, waiting):
        assert each.work() == "finished after 1"
        assert each.say().work() == "finished after 1"
        assert max(Counter(each.ran).values()) == 1


def managed_client(h, monkeypatch, tmp_path):
    """A client whose turns run in a container of the account."""
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    monkeypatch.setattr(worker_plane, "_registry_directory", lambda: tmp_path / "registries")
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 2.0)
    h.stop()
    h.config["allow_environment_header"] = True
    h.asb = EnvAsb()
    h.service = Service(h.asb)
    h.service.steps = 0
    submit = h.asb.add_user_message

    def provision(thread, text, **kw):
        h.asb.container_of.setdefault(thread, f"ccarenv_fake{len(h.asb.container_of) + 1:08d}")
        return submit(thread, text, **kw)

    h.asb.add_user_message = provision
    h.start()
    client = Client(h).say()
    client.headers["x-dot-bridge-environment"] = "managed"
    return client


def refused_once(client):
    """Repeat until the wait is over. The end is one final refusal that names the effects."""
    end = time.monotonic() + 8
    while client.post() is None and client.failures[-1][0] == 503:
        assert time.monotonic() < end
        time.sleep(0.2)
    assert client.failures[-1][:2] == (409, "conversation_conflict") and "Check them" in client.message


def goes_on(h, client):
    end = time.monotonic() + 8
    while client.post() is None:
        # The account has one container slot. It is free when the old container has stopped.
        assert time.monotonic() < end and client.failures[-1][1] == "cloud_env_busy", client.failures[-1]
        for workers in h.pools:
            workers.janitor_pass()
    assert len(h.asb.added) == 2 and h.where() == ["a", "a"]


@pytest.mark.parametrize("known", ["running", "unlisted"])
def test_environment_work_never_starts_anew_unseen(h, monkeypatch, tmp_path, known):
    """Such a turn can have effects. It is refused once, and the user decides to go on."""
    client = managed_client(h, monkeypatch, tmp_path)
    lost(h, client, silent=True)
    request = dict(client.body), dict(client.headers)
    h.service.silent, h.service.unlisted = False, known == "unlisted"
    client.say()
    if known == "unlisted":
        # An uncertain environment turn stays with its worker even while the service hides it.
        until(lambda: client.post() is None and client.failures[-1][0] == 409)
        assert client.post() is None and len(h.asb.added) == 1 and not h.asb.interrupts
        h.service.unlisted = False
    else:
        refused_once(client)
    # The first message never runs again. While its turn runs, its repeat only waits for that answer.
    client.patience = 2
    assert client.post(*request) is None and client.failures[-1][0] in (0, 409)
    client.patience = 60
    assert len(h.asb.added) == 1 and not h.asb.interrupts
    assert client.post() is None and len(h.asb.added) == 1
    h.service.finish(h.service.running()[0], "late answer")
    goes_on(h, client)


def test_ended_environment_work_does_not_run_again_under_another_key(h, monkeypatch, tmp_path):
    """The commands ran and only the reply was lost. The client then sends the same input with a new key."""
    client = managed_client(h, monkeypatch, tmp_path)
    lost(h, client)
    original = dict(client.body), dict(client.headers)
    h.service.unlisted = False
    for number in range(3):
        client.headers["Idempotency-Key"] = f"another-{number}"
        refused_once(client)
    assert len(h.asb.added) == 1 and not h.asb.interrupts
    del client.headers["Idempotency-Key"]
    goes_on(h, client.say())
    assert client.post(*original)["output_text"] == "finished after 0"
    assert len(h.asb.added) == 2


def test_a_message_whose_text_occurred_before_goes_on_after_a_lost_reply(h, monkeypatch, tmp_path):
    """The client shortened its history and says "continue" again. That is a new message, no copy of the lost one."""
    client = managed_client(h, monkeypatch, tmp_path)
    client.body["input"] = [*client.body["input"][:-1], user("continue"), client.body["input"][-1]]
    lost(h, client)
    h.service.unlisted = False
    client.turn_id("turn-2")
    client.body["input"] = [user("Summary of the work so far."), user("continue")]
    # The first submission already spent its wait. This new input just began waiting on the pool route.
    age = replay.Receipt._wait_age

    def prior_age(receipt, field):
        return replay.MAX_OUTAGE_S if field == "first_seen" else age(receipt, field)

    monkeypatch.setattr(replay.Receipt, "_wait_age", prior_age)
    end = time.monotonic() + 8
    while client.post() is None:
        assert client.failures[-1][0] in (429, 503) and time.monotonic() < end, (client.failures[-1], client.message)
        for workers in h.pools:
            workers.janitor_pass()
        time.sleep(0.2)
    assert len(h.asb.added) == 2


# --- several gateways and several people ---


def test_two_gateways_on_one_home(h):
    """One gateway loses the answer. The request and the next ones go to the other one."""
    other = http_server.create_http_server(h.dispatcher, http_server.HttpGatewayConfig(**h.config))
    threading.Thread(target=other.serve_forever, daemon=True).start()
    bases = [h.base, f"http://127.0.0.1:{other.server_address[1]}"]
    try:
        clients = [lost(h, Client(h).say()), Client(h, 2).say()]
        h.service.unlisted = False
        clients[1].take(clients[1].send())
        h.service.down = True
        assert clients[1].post() is None
        h.service.down = False
        h.base = bases[1]
        for client in clients:
            assert client.work() == "finished after 1"
            assert client.say().work() == "finished after 1"
            assert max(Counter(client.ran).values()) == 1
    finally:
        h.base = bases[0]
        other.shutdown()
        other.server_close()


def test_running_turn_is_not_started_again_by_the_other_gateway(h, monkeypatch):
    """The other gateway holds the worker, so this one cannot ask about the turn. That is no failed check."""
    for module, name in ((replay, "MAX_UNCERTAIN_S"), (provider_bridge, "UNCERTAIN_S")):
        monkeypatch.setattr(module, name, 10.0)
    other = http_server.create_http_server(h.dispatcher, http_server.HttpGatewayConfig(**h.config))
    threading.Thread(target=other.serve_forever, daemon=True).start()
    first, order = h.base, []
    for name in ("interrupt_turn", "add_user_message"):
        real = getattr(h.asb, name)
        setattr(h.asb, name, lambda *a, _n=name, _f=real, **kw: (order.append((_n, time.monotonic())), _f(*a, **kw))[1])
    try:
        client = lost(h, Client(h).say())
        h.service.unlisted = False
        h.base = f"http://127.0.0.1:{other.server_address[1]}"
        assert client.work() == "finished after 1"
    finally:
        h.base = first
        other.shutdown()
        other.server_close()
    assert [name for name, _ in order] == ["add_user_message", "interrupt_turn", "add_user_message"]
    assert order[1][1] - order[0][1] >= 9 and client.ran == ["task-1-1 step 0"] and not h.service.running()


def test_a_late_repeat_leaves_the_newer_turn_of_another_gateway_alone(h, monkeypatch):
    """Without a pool no lock says that a newer turn runs on the thread. The late copy starts nothing over it."""
    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    for module in (provider_bridge, replay):
        monkeypatch.setattr(module, "time", clock)
    h.stop()
    del h.config["dot_pool"]
    h.start()
    other = http_server.create_http_server(h.dispatcher, http_server.HttpGatewayConfig(**h.config))
    threading.Thread(target=other.serve_forever, daemon=True).start()
    bases = [h.base, f"http://127.0.0.1:{other.server_address[1]}"]
    try:
        client = Client(h).say()
        assert client.work() == "finished after 1"
        lost(h, client.say())
        late = dict(client.body), dict(client.headers)
        h.base = bases[1]
        copy_ = Client(h)
        assert copy_.post(*late) is None
        assert copy_.failures[-1][0] != 0  # The second gateway actually answered before the newer turn existed.
        h.base = bases[0]
        clock.time.return_value += replay.MAX_UNCERTAIN_S + 1
        h.service.unlisted = False
        assert client.say().take(client.send())
        (newer,) = h.service.running()
        before = list(h.asb.interrupts)
        h.base = bases[1]
        # Repeat across the receipt's retry schedule, including after its uncertainty budget.
        for advance in (0, 1, 2, 4, replay.MAX_UNCERTAIN_S):
            clock.time.return_value += advance
            copy_.post(*late)
        assert h.asb.interrupts == before and newer in h.service.running()
        h.base = bases[0]
        assert client.work() == "finished after 1"
    finally:
        h.base = bases[0]
        other.shutdown()
        other.server_close()


def test_people_never_share_a_conversation(h):
    """Two people use the same thread ID with their own keys. One of them loses an answer."""
    h.stop()
    h.config["principals"] = http_server.parse_token_specs([TOKEN, "other-token-not-secret"])
    h.pool_config = replace(h.pool_config, principals=frozenset(p.principal_id for p in h.config["principals"]))
    h.start()
    one, two = Client(h).say(), Client(h)
    two.token, two.turn = "other-token-not-secret", 10
    two.say()
    assert two.take(two.send())
    lost(h, one)
    one.say()
    assert two.work() == "finished after 1" and one.work() == "finished after 1"
    threads = {}
    for row in h.asb.added:
        threads.setdefault(row["thread"], set()).update(re.findall(r"task-1-(\d+)", row["text"]))
    assert all(tasks == {"11"} or tasks <= {"1", "2"} for tasks in threads.values()) and len(threads) >= 2


# --- the way back to an earlier version, and forward again ---


@dataclass(frozen=True)
class EarlierIntent:
    """Intent of 0.1.17. The next two are also copies. That version passes every stored field to them."""

    account: str
    binding: str
    fingerprint: str
    receipt_key: str
    fresh: bool
    failover: bool
    keyed: bool = False
    resume_only: bool = False


@dataclass(frozen=True)
class EarlierRoute:
    revision: str
    account: str = ""
    binding: str = ""
    environment: str = "none"
    pending: tuple[str, ...] = ()
    intent: EarlierIntent | None = None
    replayable: bool = False
    refused: bool = False


@dataclass(frozen=True)
class EarlierHealth:
    success: float = 0
    until: float = 0
    limits: int = 0
    failures: int = 0
    quarantined: bool = False


def stored(h, table, column):
    with closing(sqlite3.connect(h.pool_config.root / "affinity.sqlite3")) as db:
        return [json.loads(raw) for (raw,) in db.execute(f"SELECT {column} FROM {table}")]


def test_earlier_version_reads_the_conversations_of_this_one(h):
    """A user can go back to 0.1.17 with finished, paused and running conversations."""
    assert Client(h, 1).say().work() == "finished after 1"
    paused = Client(h, 2).say()
    assert paused.take(paused.send())
    # A new message that replaces a lost turn, and its answer.
    lost = Client(h, 3).say()
    lose_delivery(lost)
    assert lost.work() == "finished after 1" and lost.say().work() == "finished after 1"
    h.service.silent = True
    running = Client(h, 4).say()
    # A client that leaves before the gateway has recorded its turn leaves nothing behind. Wait for the record.
    left = threading.Thread(target=running.post, daemon=True)
    left.start()
    until(lambda: any(row["intent"] for row in stored(h, "routes", "data")), 30)
    h.server.state.dot_pool._store.note(h.members[0].account, code="dot_worker_limit")

    rows = stored(h, "routes", "data")
    routes = [EarlierRoute(**{**r, "intent": r["intent"] and EarlierIntent(**r["intent"])}) for r in rows]
    assert len(routes) == 4 and sum(bool(r.pending) for r in routes) == 1
    assert sum(r.intent is not None for r in routes) == 1
    for row in stored(h, "completed", "intent"):
        EarlierIntent(**row)
    assert [EarlierHealth(**row).limits for row in stored(h, "health", "data") if row["limits"]] == [1]
    h.service.wake(old=True)
    left.join(30)
    assert not left.is_alive()


def test_this_version_ignores_the_fields_of_a_later_one(h):
    finished, paused = Client(h, 1).say(), Client(h, 2).say()
    assert finished.work() == "finished after 1" and paused.take(paused.send())
    h.stop()
    with closing(sqlite3.connect(h.pool_config.root / "affinity.sqlite3")) as db, db:
        for table, column in (("routes", "data"), ("completed", "intent"), ("health", "data")):
            for key, raw in db.execute(f"SELECT rowid, {column} FROM {table}").fetchall():
                row = json.loads(raw) | {"of_a_later_version": 1}
                if row.get("intent"):
                    row["intent"] |= {"of_a_later_version": 1}
                db.execute(f"UPDATE {table} SET {column}=? WHERE rowid=?", (json.dumps(row), key))
    h.start()
    assert paused.work() == "finished after 1" and finished.say().work() == "finished after 1"
    assert not paused.failures and not finished.failures


# --- acceptance ---


def test_sixteen_clients_survive_three_cuts(h, monkeypatch):
    """Three times the service goes away under all clients. Some turns fail, and some submissions cannot be found.

    Half of the clients repeat a failed request. The others give up and start a new turn. Nobody is lost, and each
    tool call runs exactly once. On a busy machine all of this only takes longer: a cut waits for running turns, and the
    limits are far above what a client needs."""
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 60.0)
    monkeypatch.setattr(replay, "OUTAGE_RETRY_S", 1)
    monkeypatch.setattr(replay, "SILENCE_S", 0.6)
    h.service.steps, h.service.pace = 6, 0.15
    clients = [Client(h, n, stream=n % 4 != 3) for n in range(1, 17)]
    for client in clients:
        client.give_up, client.patience = (2, 12.0) if client.number % 2 else (0, 30.0)

    over, ended = threading.Event(), []

    def job(client):
        answers = [client.say().work(600)]
        while len(answers) < 2 or not over.is_set():  # On a slow machine too, every cut finds work to interrupt.
            answers.append(client.say().work(600))
        return answers

    def strike():
        """The service goes away in the moment in which turns run. Every third one ends without an answer."""
        with h.service.lock:
            if turns := len(h.service.running()[::3]):
                h.service.down = True
                h.service.fail(3)
                ended.append(turns)
            return turns

    def cuts():
        try:
            for unlisted in (False, True, True):
                time.sleep(1.5)
                h.service.lose.update(ADD_USER_MESSAGE=3, RESPOND_SERVER_REQUEST=3)
                h.service.unlisted = unlisted
                time.sleep(0.5)
                until(strike, 600)
                time.sleep(0.7)
                h.service.down = False
                time.sleep(1.5)
                h.service.unlisted = False
        finally:
            over.set()

    breaker = threading.Thread(target=cuts)
    with ThreadPoolExecutor(16) as pool:
        replies = [pool.submit(job, client) for client in clients]
        breaker.start()
        answers = [reply.result(1300) for reply in replies]
    breaker.join()
    assert len(ended) == 3
    for client, replied in zip(clients, answers, strict=True):
        assert replied == ["finished after 6"] * client.turn
        turns = range(1, client.turn + 1)
        assert client.ran == [f"task-{client.number}-{turn} step {step}" for turn in turns for step in range(6)]
    assert not intents(h) and not h.service.running()
    assert any(row.get("replay_outcome") == "isolated_rebuild" for row in h.log(1))


def test_each_cut_that_hides_a_turn_rebuilds_its_conversation_once(h, monkeypatch):
    """Such a cut made on purpose, twice. The test above cannot count this, because there the clients decide by their
    own speed whether they repeat a request or start a new turn."""
    monkeypatch.setattr(replay, "OUTAGE_RETRY_S", 1)
    for cut in (1, 2):
        client = Client(h, cut).say()
        # The service took the message, but its reply is lost, and its list of turns is empty.
        h.service.lose["ADD_USER_MESSAGE"], h.service.unlisted = 1, True
        assert client.post() is None and len(h.service.running()) == 1
        h.service.down = True
        assert client.post() is None and not h.service.lose["ADD_USER_MESSAGE"]
        h.service.down = h.service.unlisted = False
        assert client.say().work(600) == "finished after 1"
        assert client.ran == [f"task-{cut}-2 step 0"]
        outcomes = [row.get("replay_outcome") for row in h.log(0)]
        assert outcomes.count("isolated_rebuild") == cut, outcomes
    assert not intents(h) and not h.service.running()


def test_unkeyed_delivery_outage_expires(tmp_path):
    bridge = provider_bridge.WorkerBridge(lambda *_: None, clock=lambda: replay.MAX_OUTAGE_S + 1, janitor=False)
    binding = provider_bridge.Binding("k", "header", "scope", paused={"uncertain_since": 1, "calls": {"a": "1"}})
    store = provider_bridge.BindingStore(tmp_path)
    from types import SimpleNamespace

    error = bridge._delivery_unknown(SimpleNamespace(store=store), binding, "unreachable")
    assert error.code == "conversation_conflict"
    assert binding.paused["calls"] == {"a": "1"}


@pytest.mark.parametrize("ended", [False, True])
def test_first_repeat_delivers_unattempted_parallel_result(h, monkeypatch, ended):
    without_pool(h, "dot")
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 20)
    service = h.service

    def parallel(turn):
        if turn["seen"] == 0:
            turn["open"] = "a"
            feed = h.asb.feed(turn["thread"])
            feed.put(service.call(turn))
            feed.put(service.call(turn | {"open": "b", "seen": 1}))
        elif turn["seen"] == 1:
            # Already advertised in the same batch. A fresh attachment sees only B.
            turn["open"] = "b"
        else:
            service.finish(turn, "both arrived")

    service.step = parallel
    client = Client(h).say()
    client.take(client.send())
    assert len(client.ran) == 2
    service.lose["RESPOND_SERVER_REQUEST"] = 1
    assert client.post() is None and [rid for rid, _ in service.taken] == ["a"]
    if ended:
        # The service finished on a timer while the second result was still local.
        (turn,) = service.running()
        service.finish(turn, "answer before second result")
        [entry] = replay.status(h.home, None)["pending"]
        replay.resolve(h.home, entry["ref"], h.asb)
        service.step = lambda t: service.finish(t, "answer with both results")
        answer = client.post()
        assert answer and answer["output_text"] == "answer with both results", client.stuck()
        assert len(h.asb.added) == 2 and client.ran[1] in h.asb.added[-1]["text"]
        assert client.post()["id"] == answer["id"]
        return
    reply = client.post()
    assert [rid for rid, _ in service.taken] == ["a", "b"]
    assert reply and reply["output_text"] == "both arrived"
    assert len(h.asb.added) == 1


def test_hot_member_share_skips_closed_member(h):
    from dot_bridge.gateway_share import Shares

    shares = Shares(h.home)
    shares.set("account", "a", 0, None)
    assert Client(h).say().work() == "finished after 1"
    assert h.where() == ["b"]
    shares.set("account", "b", 0, None)
    client = Client(h, 2).say()
    result = h.post(PATH, client.body, client.headers)
    assert result.status_code == 429 and "account" in result.json()["error"]
    assert h.where() == ["b"]


def test_open_result_moves_after_a_due_probe_confirms_the_limit(h, clock):
    client = paused(h)
    home = h.members[0].profile.codex_home
    dot_limits.remember_worker(home, typed("limit"), turn="earlier")
    clock.return_value += 601
    assert dot_limits.member_evidence(home)["probe_due"]
    h.service.limited.add("a")
    client.headers["X-Dot-Bridge-Limit-Wait"] = "0"
    answer = client.post()
    assert answer and answer["output_text"] == "finished after 1", client.failures
    assert h.where() == ["a", "a", "b"]
    assert [row["test"] for row in h.asb.added] == [False, True, False]
    assert not h.service.offered
    assert sum("result of task-1-1 step 0" in row["text"] for row in h.asb.added) == 1


@pytest.mark.parametrize("refused", ["owner", "peer"])
def test_pending_result_moves_only_to_a_member_that_accepts_its_model(h, refused):
    from dot_bridge import model_health

    client = paused(h)
    client.headers["X-Dot-Bridge-Limit-Wait"] = "0"
    owner, peer = [m.profile.codex_home for m in h.members]
    home = owner if refused == "owner" else peer
    model_health.observe(home, dot_limits.scope(home), client.body["model"], accepted=False)
    if refused == "peer":
        dot_limits.remember_worker(owner, typed("limit"), turn="earlier")
        assert client.post() is None and h.where() == ["a"]
        assert len(h.service.running()) == 1, "the peer cannot take the result yet"
        dot_limits._record(owner, dot_limits.WORKER, dot_limits.scope(owner), time.time(), success=True)
    answer = client.post()
    assert answer and answer["output_text"] == "finished after 1", client.failures
    if refused == "owner":
        assert h.where() == ["a", "b"] and not h.service.offered
        assert sum("result of task-1-1 step 0" in r["text"] for r in h.asb.added) == 1
    else:
        assert h.where() == ["a"] and len(h.service.taken) == 1


def test_idle_conversation_moves_when_its_owner_loses_its_sign_in(h):
    client = Client(h).say()
    assert client.work() == "finished after 1"
    member = h.members[0]
    (member.profile.codex_home / "auth.json").unlink()
    h.dispatcher._get_clients(member.profile).backend.auth.read.side_effect = AuthError("signed out")
    client.say()
    answer = client.post()
    assert answer and client.take(answer), client.failures
    assert client.work() == "finished after 1"
    assert h.where() == ["a", "b"]
    assert client.ran == ["task-1-1 step 0", "task-1-2 step 0"]


def test_no_member_accepts_the_model_names_the_next_step(h):
    from dot_bridge import model_health

    client = Client(h).say()
    for member in h.members:
        home = member.profile.codex_home
        model_health.observe(home, dot_limits.scope(home), client.body["model"], accepted=False)
    assert client.post() is None
    assert client.failures[-1][:2] == (400, "model_unavailable")
    assert not h.asb.added
    assert "choose another model" in client.message.lower()


@pytest.mark.parametrize("codex", [False, True], ids=["dot", "codex"])
@pytest.mark.parametrize("ended", ["completed", "at once", "and the clock jumps two days"])
def test_a_result_after_the_tool_deadline_goes_on(tmp_path, monkeypatch, codex, ended):
    """A command ran longer than the deadline. On Codex credits the client got a final 409, also for each repeat."""

    class Short(Gateway):
        def _pool(self, *args):
            pool = super()._pool(*args)
            pool.tool_deadline_s = deadline[0]
            pools.append(pool)
            return pool

    deadline, pools = [2.0], []
    gateway = Short(tmp_path, monkeypatch)
    try:
        gateway.stop()
        if codex:
            gateway.config.update(allow_codex_credits=True, codex_models=("gpt-6.3-astra",), force_plane=None)
        gateway.start()
        if codex:
            gateway.server.state.shares.set(*CODEX, 8, None)
        client = Client(gateway).say()
        client.patience = 20
        if codex:
            client.body["model"] = "gpt-6.3-astra"
        assert client.take(client.send())
        time.sleep(2.1)
        if ended == "completed":
            until(lambda: not gateway.service.running(), 10)
        if "jumps" in ended:
            clock = SimpleNamespace(time=lambda: time.time() + 2 * 86400, monotonic=time.monotonic)
            monkeypatch.setattr(affinity, "time", clock)
        assert client.work(20) == "finished after 1"
        assert gateway.where() == [gateway.where()[0]] * 2  # Its own account goes on with it.
        assert client.ran == ["task-1-1 step 0"] and not [f for f in client.failures if f[0] == 409]
        # A second late result would rightly send the whole history to one more worker.
        deadline[0] = 60
        for member_pool in pools:
            member_pool.tool_deadline_s = 60
        assert client.say().work(20) == "finished after 1"
        told = [m["text"] for m in gateway.asb.added if "result of task-1-1 step 0" in m["text"]]
        told += [text for _, text in gateway.service.taken if "result of task-1-1 step 0" in text]
        assert len(told) == 1
    finally:
        gateway.stop()


@pytest.mark.parametrize("wall_shift", [-3600, 86401, 7 * 86400 - 60])
def test_pooled_previous_response_survives_clock_jump_after_restart(h, monkeypatch, wall_shift):
    one = Client(h).say()
    one.body["store"] = True
    response = one.send(30)
    assert one.take(response)
    result = one.body["input"][-1]
    one.body.update(previous_response_id=response["id"], input=[one.body["input"][0], result])
    assert h.server.bridge.hand_over()
    h.restart()

    def shifted():
        return time.time() + wall_shift

    monkeypatch.setattr(affinity, "time", SimpleNamespace(time=shifted, monotonic=time.monotonic))
    bridge = h.server.bridge
    bridge.clock = shifted
    for state in bridge._states.values():
        state.store.clock = shifted
    reply = one.post()
    assert reply and reply["output_text"] == "finished after 1", (one.failures, one.message)
    assert len(h.service.taken) == 1 and len(h.asb.added) == 1


@pytest.mark.parametrize("stamp", ["created_at", "first_seen", None], ids=["dated", "legacy", "undated"])
def test_earlier_release_can_check_the_printed_wait_reference(tmp_path, monkeypatch, stamp):
    now = Mock(return_value=1100.0)
    monkeypatch.setattr(replay, "time", SimpleNamespace(time=now, monotonic=now))
    path = tmp_path / ("a" * 64 + ".json")
    receipt = replay.Receipt(path)
    age = {stamp: 1000} if stamp else {}
    receipt.save(state="submitting", phase="dispatching", **age)
    if stamp is None:
        now.return_value = path.stat().st_mtime + 100
    error = receipt.unresolved(schedule=False)
    saved = replay.Receipt(path).data
    # The clock fields ignored by 0.1.17 when it computes a replay resolve reference.
    clocks = {"first_seen", "checks", "outage_started", "outage_seconds", "reconcile_at", "identity_scan"}
    stable = {key: value for key, value in saved.items() if key not in clocks}
    old_reference = path.stem[:12] + "-" + replay._digest(stable)[:16]
    assert error.details["operator_action"].endswith(old_reference)
    assert receipt.age() == 100


@pytest.mark.parametrize("failure", ["member", "finished answer", "window writer"])
def test_lost_json_reader_releases_binding_before_delivery(h, monkeypatch, failure):
    """The client leaves after admission. A local read then fails before the response writer starts."""
    admitted, leave = threading.Event(), threading.Event()

    def after_timeout():
        admitted.set()
        assert leave.wait(ANSWER_S)

    if failure == "window writer":
        note_window = pool.Turn.note_window

        def contend(turn, *args, **kwargs):
            if admitted.is_set():
                return note_window(turn, *args, **kwargs)
            after_timeout()
            # The window lookup begins a write transaction. A second writer owns the database until it times out.
            with closing(sqlite3.connect(h.pool_config.root / "affinity.sqlite3")) as db:
                db.execute("BEGIN IMMEDIATE")
                return note_window(turn, *args, **kwargs)

        monkeypatch.setattr(pool.Turn, "note_window", contend)
    else:
        clients = h.dispatcher._get_clients.side_effect

        def fail_once(ctx=None):
            if h.asb.added and not admitted.is_set():
                after_timeout()
                raise OSError("member unavailable before delivery")
            return clients(ctx)

        h.dispatcher._get_clients.side_effect = fail_once
    h.service.steps = 0 if failure == "finished answer" else 1
    client = Client(h, 7, stream=False).say()
    client.patience = 0.5
    try:
        assert client.post() is None
        assert admitted.wait(10) and client.failures[-1][1] == "ReadTimeout"
    finally:
        leave.set()
    # Acquiring the original receipt proves its writer has unwound.
    (intent,) = intents(h).values()
    home = h.members[0].profile.codex_home
    with replay.claim(home, intent["receipt_key"], expire=False) as receipt:
        assert receipt.data["state"] == "active"
    client.patience = 20
    monkeypatch.setattr(replay, "OUTAGE_RETRY_S", 1)
    if failure == "finished answer":
        assert client.work(10) == "finished after 0"
        assert len(h.asb.added) == 1 and not h.asb.interrupts
        return
    original = dict(client.body), dict(client.headers)
    client.turn_id("turn-1-again")
    client.body["input"] = [*client.body["input"], user("please continue")]
    monkeypatch.setattr(provider_bridge, "UNCERTAIN_S", 0)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 0.15)
    client.give_up = 2
    assert client.work(4) == "finished after 1", client.message
    assert client.ran == ["task-7-1 step 0"]
    assert len(h.service.taken) == 1 and not intents(h)
    assert client.post(*original) is None and client.failures[-1][0] == 409


@pytest.mark.parametrize(
    "refusal", ["owner", "held", "worker missing", "interrupt failed", "unconfirmed", "outage", "frontier"]
)
def test_receipt_refusals_end_from_first_wait(tmp_path, monkeypatch, refusal):
    now = Mock(return_value=1000.0)
    monkeypatch.setattr(replay, "time", SimpleNamespace(time=now, monotonic=now))
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 60)
    path = tmp_path / ("a" * 64 + ".json")
    if refusal != "frontier":
        replay.Receipt(path).save(state="active", phase="admitted", created_at=500, key="key", turn_id="turn")

    def retry():
        receipt = replay.Receipt(path)
        if refusal == "frontier":
            return receipt.frontier_failure()
        if refusal == "owner":
            return receipt.prior_error("still owns the conversation")
        if refusal == "held":
            return receipt.held("Another gateway holds the worker.")
        if refusal == "outage":
            return receipt.unavailable(now())
        if refusal == "unconfirmed":
            return receipt.unresolved(schedule=False)
        service = Mock()
        if refusal == "interrupt failed":
            monkeypatch.setattr(
                replay, "saved_worker", lambda *_: {"thread_id": "thread", "environment": {"mode": "none"}}
            )
            monkeypatch.setattr(replay, "lookup", lambda *_: replay.Lookup("admitted", "in_progress", "turn"))
            service.interrupt_turn.side_effect = OSError("disconnected")
        with pytest.raises(BridgeError) as refused:
            receipt.stop_detached(tmp_path, service)
        if refusal == "interrupt failed":
            service.interrupt_turn.assert_called_once_with("thread", turn_id="turn")
        return refused.value

    for elapsed in (0, 59, 60, 180):
        now.return_value = 1000.0 + elapsed
        error = retry()
        if elapsed < 60:
            assert error.code == "upstream_unavailable" and error.retry_after > 0
        else:
            assert error.code == "conversation_conflict" and error.details["operator_action"]
            assert not getattr(error, "retry_after", None)
    if refusal != "frontier":
        assert replay.Receipt(path).data["turn_id"] == "turn"


@pytest.mark.parametrize("wait", ["binding owner", "history search"])
def test_pooled_wait_expires_across_requests_and_restart(h, monkeypatch, wait):
    client = lost(h, Client(h, 7, stream=False).say())
    home = h.members[0].profile.codex_home
    (intent,) = intents(h).values()
    receipt = replay.Receipt(home / ".dot_bridge" / "replay" / (intent["receipt_key"] + ".json"))
    key = receipt.data["key"]
    clock = Mock(wraps=time)
    start = receipt.data.get("first_seen", time.time())
    monkeypatch.setattr(replay, "time", clock)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 60.0)
    monkeypatch.setattr(replay, "PRIOR_WAIT_S", 0)
    if wait == "history search":
        monkeypatch.setattr(replay, "lookup", lambda *_: replay.Lookup("incomplete"))
    # Reuse the monotonic origin already written by the initial refused request.
    anchor = receipt.path.with_suffix(".first_seen.clock")
    epoch = json.loads(anchor.read_text())["mono"] if anchor.exists() else time.monotonic()
    for elapsed in (0, 10, 59, 60.001, 180):  # (epoch + 60) - epoch can be less than 60.
        clock.monotonic.return_value = epoch + elapsed
        clock.time.return_value = start + elapsed
        if elapsed == 59:
            h.restart()
        if wait == "binding owner":
            client.turn_id(f"later-{elapsed}")
            client.body["input"].append(user("please continue"))
            member = h.members[0].profile
            state = h.server.bridge.state(member, h.dispatcher._get_clients(member))
            with state.store.get(key).lock:
                assert client.post() is None
            assert client.failures[-1][0] == (503 if elapsed < 60 else 409), (client.failures, client.message)
            if elapsed >= 60:
                assert "replay resolve" in client.message
        else:
            response = h.post(PATH, client.body, client.headers)
            error = response.json()["error"]
            assert (response.status_code, error["code"]) == (503, "upstream_unavailable")
            assert int(response.headers["Retry-After"]) > 0
            if elapsed >= 60:
                command = replay.Receipt(receipt.path).command()
                assert f"Run {command} to check it." in error["message"]
                assert error["operator_action"] == command
            elif elapsed:  # The initial submission backoff has elapsed.
                assert "same key" in error["message"] and "replay resolve" not in error["message"]
                assert "operator_action" not in error
    assert len(h.asb.added) == 1 and not h.asb.interrupts


@pytest.mark.parametrize("reader", ["attach", "circuit", "finished history"])
def test_recovery_driver_ends_at_its_budget(tmp_path, monkeypatch, reader):
    from dot_bridge import asb

    now = Mock(return_value=1000.0)
    service = Mock()
    driver = asb.AsbTurnDriver(service, "thread", drift_home=tmp_path, turn_timeout_s=1, clock=now)
    if reader == "finished history":
        missing = asb.AnswerUnreadableError()
        driver.signals["recovery"] = {"checks": 1}
        assert not driver._history_failure(missing)
        now.return_value += replay.MAX_OUTAGE_S
        assert driver._history_failure(missing)
        assert driver.signals["outcome"] == "answer_unreadable"
    else:
        monkeypatch.setattr(driver, "_recover", lambda: False)
        monkeypatch.setattr(asb, "backoff", lambda *args, **kwargs: 2)
        circuit = BridgeError("Attach unavailable.", code="upstream_unavailable")
        circuit.retry_after = 11
        driver._on_stream_end(circuit if reader == "circuit" else None)
        assert driver.error_code == "upstream_unavailable"
    assert driver.status == "failed"
    service.add_user_message.assert_not_called()
    service.interrupt_turn.assert_not_called()


@pytest.mark.parametrize("holder", ["receipt", "retired binding", "pause handoff"])
def test_owner_wait_ends_when_original_owner_releases(tmp_path, monkeypatch, holder):
    if holder == "receipt":
        monkeypatch.setattr(replay, "OWNER_WAIT_S", 0)
        key = "a" * 64
        with replay.claim(tmp_path, key):
            with pytest.raises(BridgeError) as busy, replay.claim(tmp_path, key):
                pytest.fail("two writers")
            assert busy.value.code == "conversation_conflict" and busy.value.same_request
        with replay.claim(tmp_path, key) as receipt:
            assert not receipt.data
        return
    member = SimpleNamespace(codex_home=tmp_path, name="member")
    bridge = provider_bridge.WorkerBridge(lambda *_: Mock(tool_deadline_s=1), janitor=False)
    st = bridge.state(member, None)
    req = SimpleNamespace(conv_id="conversation", agent_name="agent", lane="turn", account_scope="scope")
    owner = provider_bridge._sha(provider_bridge.compact(["principal", member.name, req.account_scope]))
    key = provider_bridge.binding_key(owner, req.conv_id, req.agent_name, req.lane)
    binding = st.store.create(key, "header", provider_bridge.binding_scope(owner, req.agent_name, req.lane))
    if holder == "pause handoff":
        monkeypatch.setattr(replay, "PRIOR_WAIT_S", 0)
        with binding.lock, pytest.raises(BridgeError) as busy:
            bridge.leave_paused(member, None, req, "principal")
        assert busy.value.code == "conversation_conflict" and busy.value.reason == "prior_request_open"
        bridge.leave_paused(member, None, req, "principal")
        assert st.store.get(key) is None
        return
    receipt = SimpleNamespace(data={"prefix": [], "turn_id": "turn"})
    handle = SimpleNamespace(session=SimpleNamespace(thread_id="thread"), status="completed")
    old = binding.owner = SimpleNamespace(no_readers=lambda: True, _committed=False, handle=handle)
    with binding.lock:
        successor = st.store.replace_orphan(binding, old, receipt)
    successor.lock.release()
    with pytest.raises(BridgeError) as stale:
        bridge._lock_binding(st, binding)
    assert stale.value.code == "upstream_unavailable"
    monkeypatch.setattr(replay, "lookup", lambda *_: replay.Lookup("admitted", "completed", "turn"))
    acquired = bridge._lock_binding(st, st.store.get(key))
    acquired.lock.release()
    assert acquired is successor and not acquired.orphan


@pytest.mark.parametrize("status,limit", [("unreachable", 60), ("in_progress", 20), (None, 20)])
def test_unkeyed_pause_keeps_its_first_refusal(tmp_path, monkeypatch, status, limit):
    now = Mock(return_value=1000.0)
    bridge = provider_bridge.WorkerBridge(lambda *_: None, clock=now, janitor=False)
    monkeypatch.setattr(provider_bridge, "UNCERTAIN_S", 20)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 60)
    binding = provider_bridge.Binding("k", "header", "scope", paused={"calls": {"call": "pending"}})
    for elapsed in (0, limit - 1, limit):
        now.return_value = 1000.0 + elapsed
        store = provider_bridge.BindingStore(tmp_path, clock=now)
        binding = store.get("k") or binding
        error = bridge._delivery_unknown(SimpleNamespace(store=store), binding, status)
        assert binding.paused == {"calls": {"call": "pending"}, "uncertain_since": 1000.0}
        if elapsed < limit:
            assert error.code == "upstream_unavailable"
        elif status == "unreachable":
            assert error.code == "conversation_conflict"
        else:
            assert isinstance(error, provider_bridge.TurnLost) and not error.over


@pytest.mark.parametrize("site", ["tool pause", "stream headers"])
def test_recovery_wait_ends_without_an_answer(tmp_path, monkeypatch, site):
    now = Mock(return_value=1000.0)
    monkeypatch.setattr(replay, "time", SimpleNamespace(time=now, monotonic=now))
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 60)
    monkeypatch.setattr(replay, "JOIN_IDLE_S", 0)
    stream = replay.LiveStream()
    handler = SimpleNamespace(_disconnected=lambda: False)
    path = tmp_path / ("a" * 64 + ".json")
    replay.Receipt(path).save(state="submitting", phase="tool_delivery", key="key", turn_id="turn", created_at=500)
    bridge = provider_bridge.WorkerBridge(lambda *_: None, janitor=False)
    monkeypatch.setattr(bridge, "_turn_evidence", lambda *_: "in_progress")
    binding = provider_bridge.Binding("key", "header", "scope", paused={"calls": {"call": "pending"}})
    live = SimpleNamespace(session=SimpleNamespace(origin="fork"), status="running")
    for elapsed in (0, 59, 60):
        now.return_value = 1000.0 + elapsed
        if site == "tool pause":
            req = SimpleNamespace(receipt=replay.Receipt(path))
            error = bridge._pause_fault(None, binding, req, live)
        else:
            stream.readers += 1
            with pytest.raises(BridgeError) as refused:
                stream.follow(handler)
            error = refused.value
        assert error.code == ("upstream_unavailable" if elapsed < 60 else "conversation_conflict")
    assert binding.paused["calls"] == {"call": "pending"} and not stream.closed


def test_stuck_client_reports_its_prior_owner(h, monkeypatch):
    other = paused(h).recovery_state()
    assert other["pause"]["calls"] == 1 and other["receipt"]["state"] == "complete"
    client = lost(h, Client(h, 7, stream=False).say())
    (intent,) = intents(h).values()
    member = next(m for m in h.members if m.account == intent["account"]).profile
    receipt = replay.Receipt(member.codex_home / ".dot_bridge" / "replay" / (intent["receipt_key"] + ".json"))
    store = h.server.bridge.state(member, h.dispatcher._get_clients(member)).store
    monkeypatch.setattr(replay, "PRIOR_WAIT_S", 0)
    with store.get(receipt.data["key"]).lock, pytest.raises(AssertionError) as stuck:
        client.say().send(0)
    message = str(stuck.value)
    assert "still owns the conversation" in message
    for field in ("'locked': True", "'phase': 'dispatching'", "'pause': None"):
        assert field in message


@pytest.mark.parametrize("route", ["pool", "dot", "codex"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_failed_admission_timing_releases_owner(h, monkeypatch, route, stream):
    from contextlib import contextmanager

    if route != "pool":
        without_pool(h, route)
    h.service.steps = 0
    client = Client(h, stream=stream).say()
    opened = []
    original_open = h.server.bridge.open
    timings = http_server.worker_timings

    def remember(*args, **kwargs):
        ex = original_open(*args, **kwargs)
        opened.append(ex)
        return ex

    @contextmanager
    def interrupted():
        with timings() as fields:
            yield fields
        if opened:
            raise MemoryError("admission timing interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(h.server.bridge, "open", remember)
        patch.setattr(http_server, "worker_timings", interrupted)
        assert client.post() is None
    (ex,) = opened
    assert not ex.binding.lock.locked()
    assert ex.binding.owner is None
    assert client.work() == "finished after 0"
    assert len(h.asb.added) == 1


def test_outage_expiry_preserves_prior_submission(h, monkeypatch):
    client = lost(h, Client(h, stream=False).say())
    (intent,) = intents(h).values()
    path = h.members[0].profile.codex_home / ".dot_bridge" / "replay" / (intent["receipt_key"] + ".json")
    message = replay.Receipt(path).data["client_message_id"]
    original = dict(client.body), dict(client.headers)
    h.service.down = True
    client.say()
    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    clock.monotonic.return_value = time.monotonic()
    for module in (pool, replay):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 900)
    for seconds in (0, 600, 600):
        clock.time.return_value += seconds
        clock.monotonic.return_value += seconds
        assert client.post() is None
    saved = replay.Receipt(path).data
    assert saved["state"] == "submitting" and saved["client_message_id"] == message
    assert len(h.asb.added) == 1 and not h.asb.interrupts
    assert client.failures[-1][0] == 409 and "replay resolve" in client.message
    h.service.down = h.service.unlisted = False
    response = client.post(*original)
    client.body, client.headers = original
    assert response and client.take(response)
    assert client.work() == "finished after 1"
    assert len(h.asb.added) == len(h.service.taken) == len(client.ran) == 1


def test_legacy_receipt_age_does_not_spend_the_first_refusal(tmp_path, monkeypatch):
    # Earlier releases use first_seen as the original record's mtime, even before checking a worker.
    now = Mock(return_value=5000.0)
    monkeypatch.setattr(replay, "time", SimpleNamespace(time=now, monotonic=now))
    path = tmp_path / ("a" * 64 + ".json")
    replay.Receipt(path).save(state="active", phase="admitted", first_seen=1000.0, turn_id="turn")
    for elapsed in (0, 600, 900):
        now.return_value = 5000.0 + elapsed
        receipt = replay.Receipt(path)
        error = receipt.held("Another gateway owns the worker.")
        assert error.code == ("upstream_unavailable" if elapsed < 900 else "conversation_conflict")
        assert receipt.age() == 4000 + elapsed


def test_joined_reader_times_out_after_headers_and_resumes_on_progress(monkeypatch):
    now = Mock(return_value=1000.0)
    monkeypatch.setattr(replay, "time", SimpleNamespace(monotonic=now))
    monkeypatch.setattr(replay, "JOIN_IDLE_S", 0)
    stream = replay.LiveStream()
    stream.start({})
    stream.append("response.created", json.dumps({"response": {"id": "resp_original"}}))

    def join(handler):
        stream.readers += 1
        return stream.follow(handler)

    for seconds in (0, 600):
        now.return_value = 1000.0 + seconds
        handler = Mock(_disconnected=lambda: False)
        assert join(handler) and handler._joined_outcome == "failed"
        assert handler._write_sse.call_args.kwargs["event"] == "response.failed"
    now.return_value = 1900.0
    handler = Mock(_disconnected=lambda: False)
    with pytest.raises(BridgeError) as refused:
        join(handler)
    assert refused.value.code == "conversation_conflict"
    handler._start_sse.assert_not_called()
    stream.append("response.completed", json.dumps({"response": {"id": "resp_original"}}))
    assert join(handler) and handler._joined_outcome == "completed"
    assert not stream.closed and stream.readers == 0


def test_recovered_tool_pause_is_checked_after_a_long_wait(h, monkeypatch):
    client = paused(h)
    h.restart()
    now = Mock(wraps=time)
    now.time.return_value = time.time()
    monkeypatch.setattr(replay, "time", now)
    resume = worker_plane.WorkerSession.recover_existing

    def after_replay(session, *args, **kwargs):
        handle = resume(session, *args, **kwargs)
        until(lambda: handle.pending_tool_calls(), 10)
        now.time.return_value += 2400
        return handle

    monkeypatch.setattr(worker_plane.WorkerSession, "recover_existing", after_replay)
    answer = client.post()
    assert answer and answer["output_text"] == "finished after 1", (client.failures, client.message)
    assert len(h.asb.added) == len(h.service.taken) == len(client.ran) == 1


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_full_disk_during_publication_keeps_the_call_recoverable(h, monkeypatch, stream):
    from errno import ENOSPC

    write = replay.atomic_write_text
    failed = []

    def full(path, data, **options):
        if path.suffix == ".json" and json.loads(data).get("state") == "complete":
            failed.append(True)
            raise OSError(ENOSPC, "synthetic full disk")
        return write(path, data, **options)

    client = Client(h, stream=stream).say()
    with monkeypatch.context() as patch:
        patch.setattr(replay, "atomic_write_text", full)
        assert client.post() is None
    assert failed
    replayed = client.post()
    assert replayed and client.take(replayed), (client.failures, client.message)
    assert client.work() == "finished after 1"
    assert len(client.ran) == len(h.asb.added) == len(h.service.taken) == 1


@pytest.mark.parametrize("outcome", ["no reply", "still running"])
def test_failed_interrupt_keeps_original_turn_open(h, monkeypatch, outcome):
    client = lost(h, Client(h, stream=False).say(), silent=True)
    old = h.service.running()[0]["row"]["id"]
    (intent,) = intents(h).values()
    home = h.members[0].profile.codex_home
    receipt = home / ".dot_bridge" / "replay" / (intent["receipt_key"] + ".json")
    h.service.unlisted = h.service.silent = False
    h.service.steps = 0
    attempted = []

    def disconnected(thread, turn_id=None):
        attempted.append(turn_id)
        if outcome == "no reply":
            raise OSError("interrupt transport unavailable")
        return {}

    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    monkeypatch.setattr(pool, "time", clock)
    monkeypatch.setattr(replay, "PRIOR_WAIT_S", 0)
    clock.monotonic.return_value = time.monotonic()
    monkeypatch.setattr(h.asb, "interrupt_turn", disconnected)
    client.say()
    assert client.post() is None
    clock.time.return_value += 2
    clock.monotonic.return_value += 2
    reply = client.post()
    assert attempted == [old] and h.service.running()[0]["row"]["id"] == old
    assert len(h.asb.added) == 1 and reply is None
    assert replay.Receipt(receipt).data["state"] in ("submitting", "active")
    h.service.unlisted = True
    assert client.post() is None and len(h.asb.added) == 1


def test_memory_error_transferring_member_claim_keeps_binding_recoverable(h, monkeypatch):
    client = Client(h, stream=False).say()
    h.service.steps = 0
    refused = []
    opened = []
    admission = h.server.bridge.open

    def remember(*args, **kwargs):
        ex = admission(*args, **kwargs)
        opened.append(ex)
        return ex

    class FailStack(http_server.ExitStack):
        def enter_context(self, manager):
            if isinstance(manager, FailStack) and not refused:
                refused.append(True)
                raise MemoryError("cannot register member claim")
            return super().enter_context(manager)

    with monkeypatch.context() as patch:
        patch.setattr(http_server, "ExitStack", FailStack)
        patch.setattr(h.server.bridge, "open", remember)
        assert client.post() is None
    assert refused
    assert all(not ex.binding.lock.locked() and ex.binding.owner is None for ex in opened)
    assert client.work() == "finished after 0"
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("outcome", ["no reply", "still running", "already completed", "already interrupted"])
def test_repeat_preserves_unstopped_turn_on_another_gateway(h, monkeypatch, outcome):
    client = lost(h, Client(h, stream=False).say(), silent=True)
    old = h.service.running()[0]["row"]["id"]
    h.service.unlisted = h.service.silent = False
    h.service.steps = 0
    attempts = []

    def interrupt(thread, turn_id=None):
        attempts.append(turn_id)
        if outcome == "no reply":
            raise OSError("interrupt transport unavailable")
        if outcome.startswith("already"):
            (turn,) = h.service.running(thread)
            if outcome == "already completed":
                h.service.finish(turn, "original answer")
            else:
                turn["row"]["status"] = INTERRUPTED
            raise AsbRpcError("race", method=RPC_METHODS["INTERRUPT_TURN"], rpc_code="FAILED_PRECONDITION")
        return {}

    monkeypatch.setattr(h.asb, "interrupt_turn", interrupt)
    monkeypatch.setattr(replay, "MAX_UNCERTAIN_S", 0)
    monkeypatch.setattr(provider_bridge, "UNCERTAIN_S", 0)
    other = http_server.create_http_server(h.dispatcher, http_server.HttpGatewayConfig(**h.config))
    serving = threading.Thread(target=other.serve_forever, daemon=True)
    serving.start()
    first = h.base
    h.base = f"http://127.0.0.1:{other.server_address[1]}"
    try:
        answer = client.post()
        assert attempts == [old]
        if outcome == "already completed":
            assert answer and answer["output_text"] == "original answer"
            assert len(h.asb.added) == 1
        elif outcome == "already interrupted":
            assert answer and answer["output_text"] == "finished after 0"
            assert len(h.asb.added) == 2
        else:
            assert len(h.asb.added) == 1 and answer is None
            assert h.service.running()[0]["row"]["id"] == old
            h.service.unlisted = True
            assert client.post() is None and len(h.asb.added) == 1
    finally:
        h.base = first
        other.shutdown()
        other.server_close()
        serving.join()


def test_recovery_grace_subtracts_outages_before_rounding(tmp_path, monkeypatch):
    now = Mock(return_value=1004.1)
    monkeypatch.setattr(replay, "time", SimpleNamespace(time=now, monotonic=now))
    receipt = replay.Receipt(tmp_path / ("a" * 64 + ".json"))
    receipt.save(state="submitting", phase="dispatching", created_at=1000.0, outage_seconds=3.8)
    assert receipt.age() == 4
    remaining = 1.0 - receipt.uncertain_age()
    now.return_value += remaining + 0.001
    assert receipt.uncertain_age() >= 1.0


def test_backward_clock_step_does_not_retire_an_admitted_turn(tmp_path, monkeypatch):
    key = "a" * 64
    now = time.time()
    with replay.claim(tmp_path, key) as receipt:
        receipt.save(state="active", phase="admitted", turn_id="original", created_at=now)
    clock = Mock(wraps=time)
    clock.time.return_value = now - replay.PENDING_TTL - 60
    monkeypatch.setattr(replay, "time", clock)
    with replay.claim(tmp_path, key) as receipt:
        assert receipt.data["state"] == "active" and receipt.data["turn_id"] == "original"
    clock.time.return_value = now + replay.PENDING_TTL + 60
    with pytest.raises(BridgeError) as expired, replay.claim(tmp_path, key):
        pytest.fail("an expired receipt was admitted")
    assert expired.value.reason == "receipt_closed"


def test_pause_keeps_environment_bound(h, monkeypatch, tmp_path):
    from dot_bridge.gateway_share import Shares

    client = managed_client(h, monkeypatch, tmp_path)
    assert client.post() is not None
    shares = Shares(h.home)
    shares.pause(h.where()[0], None)
    assert client.say().post() is None and "environment" in client.message
    assert len(h.asb.added) == 1
    shares.resume(h.where()[0])
    assert client.post() is not None
    assert len(h.asb.added) == 2 and len(set(h.where())) == 1


def test_paused_account_tracks_tool_across_restart(h):
    from dot_bridge.gateway_share import Shares

    client = paused(h)
    shares = Shares(h.home)
    shares.pause(h.where()[0], None)
    assert shares.list()[0]["running"] == {"dot": 1}
    h.server.state.bridge.hand_over()
    h.restart()
    [row] = shares.list()
    assert row["unconfirmed"] or row["running"]
    assert client.work(10) == "finished after 1"
    [row] = shares.list()
    assert not row["unconfirmed"] and not row["running"] and row["last_use_at"]
    assert len(h.asb.added) == 1


def test_pause_counts_submission_after_lost_ack(h, monkeypatch):
    from dot_bridge.gateway_share import Shares

    client = Client(h).say()
    lose_submission(client)
    reply = h.service.reply

    def offline(name, value):
        if name == "ADD_USER_MESSAGE":
            h.service.down = True
        return reply(name, value)

    h.service.reply = offline
    h.service.silent = True
    assert client.post() is None
    assert len(h.service.running()) == 1
    shares = Shares(h.home)
    shares.pause(h.where()[0], None)
    [row] = shares.list()
    assert row["unconfirmed"] or row["running"]
    h.service.down = False
    h.service.wake(old=True)
    # The history search can take longer than the receipt's first-refusal budget.
    with monkeypatch.context() as slow:
        slow.setattr(replay, "lookup", lambda *_: replay.Lookup("incomplete"))
        slow.setattr(replay.Receipt, "_wait_age", lambda self, field: replay.MAX_OUTAGE_S)
        assert client.post() is None
        assert client.failures[-1][0] == 503 and int(client.failures[-1][2]) > 0, (client.failures, client.message)
    assert client.work(12) == "finished after 1"
    [row] = shares.list()
    assert not row["running"] and not row["unconfirmed"] and row["last_use_at"]
    assert len(h.asb.added) == 1
