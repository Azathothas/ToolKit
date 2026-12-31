# SPDX-License-Identifier: 0BSD
"""Regression tests for the findings of the live test of 0.1.18."""

import datetime as dt
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from ports import free_port
from provider_harness import CATALOG, TOKEN, Harness
from test_attach_circuit_cancel import FakeAsb as RpcClient
from test_cloud_env import EnvAsb
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_cloud_worker_env import ready_config
from test_fix22_g7 import Snapshot
from test_fix22_g7 import snapshot as snapshot
from test_fix27_m1 import stage
from test_fix_f import server, tool, wait_ready
from test_qa_blind_fixes import answer_script, make_bundle
from test_r17_p6 import base as base
from test_r17_p6 import config as config
from test_r17_p6 import gateway as pooled  # noqa: F401
from test_receipt_locks import held
from test_w3_c import Compute
from test_worker_plane import FakeAsb, FakeBackend, make_pool
from test_zero_setup import managed as managed

from dot_bridge import affinity, analytics, cli, env_access, found_container, gateway, owned_compute, replay, upstream
from dot_bridge import cloud_worker_env as cloud
from dot_bridge.env_access import Environments
from dot_bridge.errors import AsbRpcError
from dot_bridge.fork_ledger import ForkLedger
from dot_bridge.input_files import InputFile
from dot_bridge.install_mcp import DEFAULT_MODEL_PROVIDER_ID
from dot_bridge.worker_plane import WorkerPool

RESPONSES = "/v1/responses"


@pytest.fixture
def h(tmp_path):
    server = Harness(tmp_path, confirm_wait_seconds=0)
    try:
        yield server
    finally:
        server.stop()


def send(h, answers, *, stream=False):
    body = dict(model=CATALOG[0]["slug"], input="hello", stream=stream)
    thread = threading.Thread(target=lambda: answers.append(h.post(RESPONSES, body, {"idempotency-key": "one"})))
    thread.start()
    return thread


# --- C1: a repeat of a request that still runs ---


@pytest.mark.parametrize("server", ["h", "pooled"])
def test_repeat_without_stream_waits_for_the_same_answer(request, monkeypatch, server):
    gateway = request.getfixturevalue(server)
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.2)
    owned = replay.owned
    # The pool waits 30 seconds for the same request.
    monkeypatch.setattr(replay, "owned", lambda root, key, wait=0, **kw: owned(root, key, min(wait, 0.2), **kw))
    first, second, runs = [], [], []
    up, go = threading.Event(), threading.Event()
    script = gateway.asb.script

    def slow(*args):
        runs.append(args)
        up.set()
        assert go.wait(20)
        return script(*args)

    gateway.asb.script = slow
    threads = [send(gateway, first)]
    assert up.wait(10)
    threads.append(send(gateway, second))
    time.sleep(1)
    assert not second, second[0].text
    go.set()
    for thread in threads:
        thread.join(20)
    assert first[0].status_code == second[0].status_code == 200
    assert first[0].json() == second[0].json()
    assert second[0].headers["x-dot-bridge-replayed"] == "true"
    assert len(runs) == 1


@pytest.mark.parametrize("stream", [True, False])
def test_wait_for_the_same_request_ends_retryable(h, monkeypatch, stream):
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.1)
    monkeypatch.setattr(replay, "JOIN_IDLE_S", 0.3)
    if not stream:
        h.server.state.config.worker_turn_timeout_s = 0.3
    body = dict(model=CATALOG[0]["slug"], input="hello", stream=stream)
    monkeypatch.setattr(replay, "fingerprint", lambda *a, **kw: "abc" + "1" * 61)
    with held(h.home, "abc" + "1" * 61):
        reply = h.post(RESPONSES, body, {"idempotency-key": "one"})
    assert reply.status_code == 503 and reply.headers["Retry-After"] == "2"
    assert "X-Should-Retry" not in reply.headers
    assert reply.json()["error"]["code"] == "server_busy" and "still runs" in reply.json()["error"]["message"]
    assert h.log(1)[-1]["reason"] == "same_request_running"
    assert h.asb.added == []


def test_repeat_whose_client_left_stops_waiting(h, monkeypatch):
    monkeypatch.setattr(replay, "OWNER_WAIT_S", 0.1)
    monkeypatch.setattr(replay, "fingerprint", lambda *a, **kw: "abc" + "1" * 61)
    body = dict(model=CATALOG[0]["slug"], input="hello")
    headers = {"Authorization": "Bearer " + TOKEN, "idempotency-key": "one"}
    with held(h.home, "abc" + "1" * 61):
        with pytest.raises(httpx.ReadTimeout):
            httpx.post(h.base + RESPONSES, json=body, headers=headers, timeout=0.5)
        assert h.log(1)[-1]["status"] == 499
    assert h.asb.added == []


# --- D: a managed spawn that has to build its configuration ---


@pytest.fixture
def first_use(tmp_path, managed, monkeypatch):  # noqa: F811
    """No configuration on the account. The service makes one, but the request for the container gets no answer."""
    service = ConfigAsb()
    create = service.unary

    def lost(method, request, **kw):
        raise AsbRpcError("timed out", method=method, status_code=504) from httpx.ReadTimeout("read")

    managed.create_draft = lost

    def config_rpc(method, request=None, **kw):
        if method.endswith("CreateOnboardingDraft"):
            service.calls.append(("CreateOnboardingDraft", request))
            return managed.create_draft(method, request, **kw)
        reply = create(method, request, **kw)
        if method.endswith("CreateConfig"):
            service.configs[0].update(ready_config(id="asenvcfg_new", version_revision=1))
        return reply

    unary = managed.asb.unary
    managed.asb.unary = lambda method, *a, **kw: (config_rpc if "ConfigService" in method else unary)(method, *a, **kw)
    managed.asb.auth = SimpleNamespace(
        codex_home=tmp_path / "home", read=lambda **kw: SimpleNamespace(account_id="live-findings")
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    managed.service = service
    cloud.clear_resolution_cache()
    d = server(tmp_path, managed)
    yield d, managed, tmp_path / "home"
    d.close()


def test_managed_spawn_with_a_lost_create_says_the_outcome_is_unknown(first_use):
    d, bundle, home = first_use
    tool(d, "spawn", name="box", environment="managed", prompt="Work")
    page = wait_ready(d, ["box"])[0]
    (lease,) = Environments(home, None, None).records()
    command = f"dot_bridge env gc --recheck {lease}"
    assert page["error_code"] == "cloud_env_config_error"
    error = page["error"]
    assert error.startswith("Cloud setup failed (timeout). The task was not sent.") and command in error
    assert "A machine may exist" in error and "only this request" in error and " UTC, run " in error
    assert "asb_rpc_error" not in error
    assert page["container"] == "unknown"
    assert page["container_lease"]["id"] == lease and page["container_lease"]["command"] == command
    again = tool(d, "result", name="box", verbose=True)["structuredContent"]
    assert again["container"] == "unknown" and again["container_lease"]["id"] == lease
    closed = tool(d, "close", name="box")["structuredContent"]
    assert closed["status"] == "closed" and closed["name_free"]
    assert closed["container"] == "unknown" and closed["container_lease"]["command"] == command


@pytest.mark.parametrize("by", ["command", "background"])
def test_settled_lease_is_no_longer_reported(first_use, monkeypatch, by):
    d, bundle, home = first_use
    tool(d, "spawn", name="box", environment="managed", prompt="Work")
    assert wait_ready(d, ["box"])[0]["container"] == "unknown"
    manager = Environments(home, bundle.backend, bundle.asb)
    (lease,) = manager.records()
    early = manager.gc(recheck=lease)
    assert early["pending"] == [lease] and f"--recheck {lease}" in early["recovery"]
    monkeypatch.setattr(env_access, "DRAFT_SETTLE_S", 0)
    monkeypatch.setattr(env_access, "_verified_computers", lambda backend: set())
    if by == "command":
        assert manager.gc(recheck=lease)["released"] == [lease]
    else:
        for task in env_access.ManagedRecovery(manager, threading.Event()).tick():
            task.join(10)
    again = tool(d, "result", name="box", verbose=True)["structuredContent"]
    assert again["container"] == "settled" and again["container_lease"] == {"id": lease, "state": "settled"}
    assert tool(d, "close", name="box")["structuredContent"]["container"] == "not_provisioned"


def test_managed_spawn_names_the_configuration_that_it_creates(first_use):
    d, bundle, _ = first_use
    before = tool(d, "capabilities", refresh=True)["structuredContent"]
    for text in (
        before["creates_configuration"],
        tool(d, "spawn", name="box", environment="managed", prompt="Work")["structuredContent"][
            "creates_configuration"
        ],
    ):
        assert f"creates the private configuration '{cloud.CONFIG_NAME}' on your account" in text
        assert "stays" in text and "dot_bridge configuration delete" in text
    wait_ready(d, ["box"])
    assert bundle.service.names().count("CreateConfig") == 1
    # The configuration exists now.
    assert "creates_configuration" not in tool(d, "capabilities", refresh=True)["structuredContent"]


def test_ready_configuration_gives_no_notice(tmp_path, managed):  # noqa: F811
    d = server(tmp_path, managed)
    try:
        assert "creates_configuration" not in tool(d, "capabilities", refresh=True)["structuredContent"]
        receipt = tool(d, "spawn", name="box", environment="managed", prompt="Work")["structuredContent"]
        assert "creates_configuration" not in receipt
        wait_ready(d, ["box"])
    finally:
        d.close()


def test_offline_spawn_names_the_configuration_that_it_may_create(tmp_path, managed, monkeypatch):  # noqa: F811
    monkeypatch.setattr(WorkerPool, "prepare_managed", Mock(side_effect=cloud.CloudEnvConfigError("not built here")))
    d = server(tmp_path, managed)
    try:
        receipt = tool(d, "spawn", name="box", environment="managed", network=False, prompt="Work")
        assert (
            f"creates the private configuration '{cloud.OFFLINE_CONFIG_NAME}'"
            in (receipt["structuredContent"]["creates_configuration"])
        )
        wait_ready(d, ["box"])
    finally:
        d.close()


def test_preparation_gives_a_create_request_its_own_time(tmp_path):
    """The bridge gave up after 5 seconds although the call names 120. Reads stay short, so a cancel stays quick."""
    seen = {}

    def answer(request):
        body = json.loads(request.content)
        seen[body["method"].rsplit("/", 1)[-1]] = request.extensions["timeout"]["read"]
        return httpx.Response(200, json={"config": {"id": "asenvcfg_new"}, "data": {"values": []}})

    client = RpcClient(tmp_path)
    client._client = httpx.Client(transport=httpx.MockTransport(answer))

    def setup(**kw):
        service = cloud.ConfigService(client)
        service._call("CREATE_ONBOARDING", {"environment_config_id": "x"}, timeout=120)
        service.list()
        return {}

    cloud.prepare(
        SimpleNamespace(prepare_managed=setup),
        None,
        threading.Event(),
        offline=False,
        deadline=time.monotonic() + 900,
    )
    assert seen["CreateOnboardingDraft"] > 100 and seen["ListConfigs"] <= 5


def test_show_reads_an_unfinished_publication(tmp_path):
    service = ConfigAsb([ready_config()])
    pending = cloud._snapshot_pending(tmp_path)
    pending.parent.mkdir(parents=True)
    pending.write_text(json.dumps({"fingerprint": "x", "config": "asenvcfg_mine"}))
    before = pending.read_bytes()
    report, code = cloud.cloudenv_command(service, tmp_path, "show")
    assert code == 0 and report["status"] == "publication_pending"
    seen = report["publication"]
    assert seen["name"] == cloud.CONFIG_NAME and seen["id"] == cloud.short_hash("asenvcfg_mine")
    assert seen["state"] == "not_built" and seen["since"].endswith("Z")
    assert "publishes" in seen["explanation"] and "on your account" in seen["explanation"]
    assert report["live"][0]["ready"] and report["resolves_to"] is None
    assert set(service.names()) <= {"ListConfigs", "ReadConfig"} and pending.read_bytes() == before
    pending.write_text("no json")
    report, code = cloud.cloudenv_command(service, tmp_path, "show")
    assert code == 0 and report["publication"]["state"] == "unreadable"


# --- C2 to C4: a server that the user started with `dot_bridge serve` ---


@pytest.fixture
def serve(tmp_path):
    """A real `dot_bridge serve` process. Its upstream addresses are closed loopback ports."""
    home = tmp_path / "home"
    write_auth_json(home)
    token = tmp_path / "token.txt"
    token.write_text(TOKEN)
    port = free_port()
    nowhere = f"http://127.0.0.1:{free_port()}"
    log = tmp_path / "serve.log"
    argv = ["--codex-home", home, "--base-url", nowhere, "--asb-url", nowhere, "serve", "--port", port]
    with log.open("wb") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", "dot_bridge", *map(str, argv), "--token-file", str(token)],
            stdout=out,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path), "USERPROFILE": str(tmp_path)},
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    try:
        end = time.monotonic() + 40
        while b"listening" not in log.read_bytes():
            assert process.poll() is None and time.monotonic() < end, log.read_text()
            time.sleep(0.05)
        yield SimpleNamespace(process=process, home=home, port=port, log=log)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def test_break_ends_serve_with_its_cleanup(serve):
    record = serve.home / ".dot_bridge" / f"serve-{serve.port}.json"
    assert record.exists()
    started = time.monotonic()
    serve.process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
    assert serve.process.wait(gateway.STOP_TIMEOUT_SECONDS + 5) == 0, serve.log.read_text()
    assert time.monotonic() - started < gateway.STOP_TIMEOUT_SECONDS
    assert not record.exists() and "Traceback" not in serve.log.read_text()


def test_status_recognises_the_own_server(serve):
    program = {"win32": "netstat.exe", "darwin": "lsof"}.get(sys.platform, "ss")
    if not shutil.which(program):
        pytest.skip(f"{program} is unavailable")
    out = gateway.manage(serve.home, "status", port=serve.port)
    assert not out["running"] and "foreign_listener" not in out and "error" not in out
    import psutil

    family = psutil.Process(serve.process.pid)
    assert out["own_serve"]["pid"] in {family.pid, *(p.pid for p in family.children(recursive=True))}
    assert "own dot_bridge serve" in out["advisories"][-1] and "Ctrl-C" in out["advisories"][-1]
    assert gateway.provider_listener(serve.home, f"http://127.0.0.1:{serve.port}/v1") == {}


def test_status_does_not_trust_a_record_alone(tmp_path):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        with gateway.serving(tmp_path, port):
            record = gateway._serve_record(tmp_path, port)
            record.write_text(json.dumps({"pid": os.getpid() + 1}))
            assert gateway._port_in_use(port, tmp_path).details.keys() == {"foreign_listener"}


def test_hanging_cleanup_of_serve_has_an_end(tmp_path):
    code = (
        "import signal, time\n"
        "from dot_bridge import gateway\n"
        "gateway.STOP_TIMEOUT_SECONDS = 0.5\n"
        "with gateway.clean_stop():\n"
        "    try:\n        signal.raise_signal(signal.SIGINT)\n"
        "    except KeyboardInterrupt:\n        time.sleep(300)\n"
    )
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=200,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    # Without its end the cleanup sleeps for 300 s. The start of Python alone can take many seconds on a busy machine.
    assert done.returncode == 1 and "cleanup takes too long" in done.stderr and time.monotonic() - started < 180


def provider(home, *args):
    config = home / "config.toml"
    if not config.exists():
        home.mkdir(parents=True, exist_ok=True)
        config.write_text("")
    assert cli.main(["--codex-home", str(home), "install-provider", *args]) == 0
    return tomllib.loads(config.read_text(encoding="utf8")).get("model_providers", {}).get(DEFAULT_MODEL_PROVIDER_ID)


@pytest.mark.parametrize("name", ["DOT_BRIDGE_HTTP_TOKEN", "MY_TOKEN"])
def test_provider_honours_an_explicit_variable(tmp_path, name):
    entry = provider(tmp_path / "home", "--port", str(free_port()), "--env-key", name)
    assert entry["env_key"] == name and "auth" not in entry
    entry = provider(tmp_path / "home", "--port", str(free_port()))
    assert "env_key" not in entry and entry["auth"]["command"]


def test_provider_preview_works_while_a_server_runs(tmp_path, capsys):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = str(other.getsockname()[1])
        assert provider(tmp_path / "home", "--port", port, "--dry-run") is None
        assert "needs this port free" in capsys.readouterr().out
        assert cli.main(["--codex-home", str(tmp_path / "home"), "install-provider", "--port", port]) == 1
    assert "in use" in capsys.readouterr().err


# --- Small findings ---


@pytest.fixture
def agent(tmp_path):
    d = server(tmp_path, make_bundle(FakeAsb()))
    analytics._refusals.clear()
    yield d, tmp_path / "home" / ".dot_bridge" / "analytics.jsonl"
    d.close()
    analytics._refusals.clear()


def test_repeated_refusals_share_one_row(agent, monkeypatch, caplog):
    d, ledger = agent
    clock = [time.monotonic()]
    monkeypatch.setattr(analytics.time, "monotonic", lambda: clock[0])
    pages = [tool(d, "result", name="nobody")["structuredContent"] for _ in range(50)]
    rows = lambda: [json.loads(line) for line in ledger.read_text().splitlines()]  # noqa: E731
    assert {page["code"] for page in pages} == {"unknown_id"} and len(rows()) == 1
    # The client can look up its reference in the ledger.
    assert {page["correlation_id"] for page in pages} == {rows()[0]["correlation_id"]}
    assert sum("worker failure" in r.getMessage() for r in caplog.records) == 1
    tool(d, "result", name="somebody")
    assert len(rows()) == 2
    clock[0] += analytics.REFUSAL_WINDOW_S + 1
    tool(d, "result", name="nobody")
    assert [r.get("repeats") for r in rows()] == [None, None, 49, None]
    assert sum(analytics.refusal_count(r) for r in rows()) == 52
    tool(d, "result", name="nobody")
    analytics.flush_refusals()
    assert rows()[-1]["repeats"] == 1


def test_foreign_worker_is_no_reason_to_retry(tmp_path):
    bundle = make_bundle(FakeAsb())
    answer_script(bundle.asb)
    first, second = server(tmp_path, bundle), server(tmp_path, bundle)
    try:
        tool(first, "spawn", name="mine", prompt="a")
        wait_ready(first, ["mine"])
        page = tool(second, "send", name="mine", message="b")
        assert page["structuredContent"]["code"] == "not_owner" and not page["structuredContent"]["retryable"]
        assert "retry_after" not in json.dumps(page)
    finally:
        first.close()
        second.close()


def test_doctor_and_profiles_hide_the_account(tmp_path, capsys):
    from dot_bridge.auth import hide_identity

    home = tmp_path / "home"
    ids = dict(email="tester@example.com", account_id="acct-secret-1", user_id="user-secret-1")
    write_auth_json(home, **ids)
    entry = {"profiles": {"one": {"codex_home": str(home), "email": ids["email"]}}}
    known = tmp_path / "profiles.json"
    known.write_text(json.dumps(entry))
    base = ["--json", "--config", str(known), "--codex-home", str(home)]
    for command in (["doctor", "--local-only"], ["profiles"]):
        cli.main([*base, *command])
        text = capsys.readouterr().out
        assert json.loads(text) and not any(value in text for value in ids.values())
        cli.main([*base, *command, "--show-ids"])
        assert ids["email"] in capsys.readouterr().out
    alias = hide_identity({"account_id": "a", "claims": {"chatgpt_account_id": "a", "chatgpt_user_id": "b"}})
    assert alias["account_id"] == alias["claims"]["chatgpt_account_id"] != alias["claims"]["chatgpt_user_id"]


def test_unconfirmed_fork_names_a_command_that_shows_it(tmp_path):
    clock = [1000.0]
    ledger = ForkLedger(tmp_path / ".dot_bridge" / "workers", lambda: clock[0])
    ref = ledger.open("source", 1000, 1001)
    ledger.record(ref, [], state="ambiguous", reason="incomplete_listing")
    report = owned_compute.inventory(tmp_path, FakeBackend(), FakeAsb(), offline=True)
    (row,) = [r for r in report["resources"] if r["kind"] == "fork_attempt"]
    assert "dot_bridge dot-worker gc" in row["reason"] and "recovery status" not in row["reason"]
    pool = make_pool(tmp_path, FakeBackend(), FakeAsb(), clock=lambda: clock[0])
    try:
        assert ref in pool.gc(older_than_s=3600, dry_run=True)["would_reconcile"]
    finally:
        pool.close()


# --- After the review ---


class Clock:
    """The wall clock of the leases. Everything else keeps the real time."""

    def __init__(self):
        self.now = time.time()

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class LateDraft(Compute):
    """The service makes the container. The request for it runs its full 120 seconds and gets no answer."""

    def __init__(self, clock):
        super().__init__()
        self.clock, self.failed, self.during = clock, False, lambda: None
        self.config = ready_config()

    def unary(self, method, request=None, **opts):
        name = method.split("/")[-1]
        if name == "ListConfigs":
            return {"data": {"values": [self.config]}}
        if name == "ReadConfig":
            if self.failed:
                raise AsbRpcError("unavailable", status_code=503)
            return {"config": self.config}
        if name == "CreateOnboardingDraft":
            created = dt.datetime.fromtimestamp(self.clock.now + 2, dt.UTC).isoformat()
            self.config["draft"] = dict(id="late", environment_id="draft-live", revision=17, created_at=created)
            self.began = self.clock.now + 2
            self.during()
            self.clock.now += 120.04
            self.failed = True
            raise AsbRpcError("timed out", status_code=504)
        if name == "ExecuteCommand":
            # The look into a found container: nobody marked or used this one.
            seen = dict(marks=[], older=0, late=0, changed=0, age=self.clock.now - self.began)
            return {"exit_code": 0, "stdout": json.dumps(seen), "stderr": ""}
        return super().unary(method, request, **opts)


@pytest.fixture
def late(tmp_path, monkeypatch):
    clock = Clock()
    for module in (env_access, found_container):
        monkeypatch.setattr(module, "time", clock)
    return Environments(tmp_path, FakeBackend(), LateDraft(clock))


@pytest.mark.parametrize("how", ["read_failed", "killed"])
def test_container_of_a_lost_create_is_taken_over(late, how):
    asb, saved = late.asb, {}
    asb.during = lambda: saved.update(late.records())
    with pytest.raises(AsbRpcError):
        late.start(draft=True)
    (lease,) = late.records()
    if how == "killed":
        # The process ended during the request. Nothing after this record was written.
        assert saved[lease]["state"] == "starting" and "create_ended_at" not in saved[lease]
        late._save(saved)
    asb.failed = False
    assert late.gc(recheck=lease)["pending"] == [lease] and not asb.discards
    asb.clock.now += env_access.DRAFT_SETTLE_S
    # Another computer marks its container within ten minutes. Until then nobody ends this one.
    assert late.gc(recheck=lease)["pending"] == [lease] and not asb.discards
    asb.clock.now += found_container.MARKED_S
    assert late.gc(recheck=lease)["released"] == [lease]
    assert asb.discards == ["late"] and not late.records()


def test_draft_of_somebody_else_stays(late):
    """Made after the end of our request, so it is not ours."""
    with pytest.raises(AsbRpcError):
        late.start(draft=True)
    (lease,) = late.records()
    late.asb.failed = False
    after = dt.datetime.fromtimestamp(late.asb.clock.now + 60, dt.UTC).isoformat()
    late.asb.config["draft"].update(id="other", created_at=after)
    late.asb.clock.now += found_container.MARKED_S
    assert late.gc(recheck=lease)["pending"] == [lease] and not late.asb.discards


def test_inventories_say_that_the_container_is_unknown(late, tmp_path):
    saved = {}
    late.asb.during = lambda: saved.update(late.records())
    with pytest.raises(AsbRpcError):
        late.start(draft=True)
    (lease,) = late.records()
    for rows in (late.records(), saved):
        late._save(rows)
        (item,) = [r for r in late.recovery_status() if r["scope"] == "lease"]
        assert item["cause"] == "create_unconfirmed" and f"--recheck {lease}" in item["suggested_action"]
        report = owned_compute.inventory(tmp_path, late.backend, late.asb, offline=True)
        row = next(r for r in report["resources"] if r["kind"] == "lease")
        assert row["action_argv"][-3:] == ["gc", "--recheck", lease] and "A machine may exist" in row["reason"]


def test_closing_server_does_not_wait_for_a_create(first_use, tmp_path, monkeypatch):
    d, bundle, home = first_use
    monkeypatch.setattr(upstream, "SHORT_REQUEST_S", 0.5, raising=False)
    entered, release = threading.Event(), threading.Event()

    def answer(request):
        entered.set()
        release.wait(12)
        return httpx.Response(200, json={})

    client = RpcClient(tmp_path)
    client.timeout = 120
    client._client = httpx.Client(transport=httpx.MockTransport(answer))
    bundle.create_draft = client.unary
    tool(d, "spawn", name="box", environment="managed", prompt="Work")
    assert entered.wait(10)
    try:
        time.sleep(1)
        # While the server is open, the request keeps its time.
        assert tool(d, "list")["structuredContent"]["agents"][0]["status"] == "running"
        started = time.monotonic()
        d.close()
        assert time.monotonic() - started < 6
        ((lease, row),) = Environments(home, None, None).records().items()
        # Its container can still appear, so no end of the request is on record.
        assert row["state"] == "cleanup_pending" and "create_ended_at" not in row
        assert env_access.create_unknown(row)
    finally:
        release.set()


def test_next_spawn_builds_the_own_configuration(first_use, monkeypatch):
    d, bundle, home = first_use
    creates = lambda: bundle.service.names().count("CreateOnboardingDraft")  # noqa: E731
    tool(d, "spawn", name="one", environment="managed", prompt="Work")
    wait_ready(d, ["one"])
    (lease,) = Environments(home, None, None).records()
    # The outcome is still open: no second request, and the text names the one next step.
    tool(d, "spawn", name="two", environment="managed", prompt="Work")
    page = wait_ready(d, ["two"])[0]
    assert page["error_code"] == "cloud_env_busy"
    assert page["container_lease"]["command"] == f"dot_bridge env gc --recheck {lease}"
    assert creates() == 1
    monkeypatch.setattr(env_access, "DRAFT_SETTLE_S", 0)
    monkeypatch.setattr(env_access, "_verified_computers", lambda backend: set())
    assert Environments(home, bundle.backend, bundle.asb).gc(recheck=lease)["released"] == [lease]
    tool(d, "spawn", name="three", environment="managed", prompt="Work")
    wait_ready(d, ["three"])
    assert creates() == 2 and bundle.service.names().count("CreateConfig") == 1


@pytest.mark.parametrize("change", [{}, {"own_create": None}, {"config": "asenvcfg_other"}, {"fingerprint": "old"}])
def test_spawn_publishes_only_what_its_own_create_made(snapshot, change):  # noqa: F811
    asb, pending = snapshot.asb, cloud._snapshot_pending(snapshot.home)
    record = dict(fingerprint=cloud.build_spec().fingerprint, config=asb.configs[0]["id"], own_create=True)
    pending.write_text(json.dumps({k: v for k, v in (record | change).items() if v is not None}))
    pool = WorkerPool.__new__(WorkerPool)
    pool.home, pool.asb, pool.env_config_resolver = snapshot.home, asb, cloud.resolve

    def spawn():
        selection = cloud.preflight(pool, builds=True)
        return cloud.prepare(pool, selection, threading.Event(), offline=False, deadline=time.monotonic() + 60)

    assert isinstance(asb, Snapshot)
    # A fork of the gateway and `env start` build nothing. They refuse until the configuration is published.
    with pytest.raises(cloud.CloudEnvConfigError):
        pool.resolve_environment_config()
    if change:
        with pytest.raises(cloud.CloudEnvConfigError):
            spawn()
        assert not {"BeginOnboardingDraftApproval", "CreateOnboardingDraft"} & set(asb.names())
        assert pending.exists()
    else:
        assert not spawn()["fallback"]
        assert asb.names().count("BeginOnboardingDraftApproval") == 1 and not pending.exists()
        assert not pool.resolve_environment_config()[1]["fallback"]


def test_refusals_belong_to_their_client(agent, monkeypatch):
    d, ledger = agent
    clock = [time.monotonic()]
    monkeypatch.setattr(analytics.time, "monotonic", lambda: clock[0])
    refused = lambda: analytics.record_refusal(d.profile_ctx, "worker_result", {"name": "x"}, AsbRpcError("no"))  # noqa: E731
    for name, count in (("codex", 3), ("claude", 2)):
        with analytics.client_context(name):
            for _ in range(count):
                refused()
    clock[0] += analytics.REFUSAL_WINDOW_S + 1
    with analytics.client_context("dot-bridge"):
        refused()
    counts = {}
    for row in map(json.loads, ledger.read_text().splitlines()):
        counts[row["client"]] = counts.get(row["client"], 0) + analytics.refusal_count(row)
    assert counts == {"codex": 3, "claude": 2, "dot_bridge": 1}


def test_large_file_gets_longer(monkeypatch):
    client, seen = EnvAsb(), {}
    unary = client.unary

    def timed(method, request=None, *, timeout=None):
        if method.endswith("WriteFile"):
            size = len(request["data_base64"])
            seen[size] = upstream.RetryBudget(timeout, None).remaining(**({"change": True} if CHANGES else {}))
        return unary(method, request, timeout=timeout)

    CHANGES = "change" in upstream.RetryBudget.remaining.__kwdefaults__
    monkeypatch.setattr(client, "unary", timed)
    stage(client, [InputFile("small", b"x"), InputFile("large", bytes(4 * 1024 * 1024))])
    assert min(seen.values()) < 5.1 and seen[max(seen)] > 20


def test_pooled_repeat_looks_after_its_client_often(tmp_path, monkeypatch):
    waits = []
    owned = replay.owned
    monkeypatch.setattr(
        replay, "owned", lambda root, key, wait=0, **kw: waits.append(wait) or owned(root, key, 0, **kw)
    )
    options = dict(
        scope="s", revision="r", explicit="a", previous="", prefixes=[], outputs=[], fallback="", deadline=None
    )
    with affinity.Affinity(tmp_path).lock(fingerprint="f" * 64, **options):
        pass
    assert waits[0] <= replay.OWNER_WAIT_S
