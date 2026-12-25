# SPDX-License-Identifier: 0BSD
"""Regression tests for the findings of the live test of 0.1.18."""

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import CATALOG, TOKEN, Harness
from test_attach_circuit_cancel import FakeAsb as RpcClient
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_cloud_worker_env import ready_config
from test_fix_f import server, tool, wait_ready
from test_r17_p6 import base as base
from test_r17_p6 import config as config
from test_r17_p6 import gateway as pooled  # noqa: F401
from test_receipt_locks import held
from test_zero_setup import managed as managed

from dot_bridge import cloud_worker_env as cloud
from dot_bridge import env_access, replay
from dot_bridge.env_access import Environments
from dot_bridge.errors import AsbRpcError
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

    def config_rpc(method, request=None, **kw):
        if method.endswith("CreateOnboardingDraft"):
            service.calls.append(("CreateOnboardingDraft", request))
            raise AsbRpcError("timed out", method=method, status_code=504) from httpx.ReadTimeout("read")
        reply = create(method, request, **kw)
        if method.endswith("CreateConfig"):
            service.configs[0].update(ready_config(id="asenvcfg_new"))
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


def test_managed_spawn_with_a_lost_create_says_the_outcome_is_unknown(first_use, monkeypatch):
    d, bundle, home = first_use
    tool(d, "spawn", name="box", environment="managed", prompt="Work")
    page = wait_ready(d, ["box"])[0]
    (lease,) = Environments(home, None, None).records()
    command = f"dot_bridge env gc --recheck {lease}"
    assert page["error_code"] == "cloud_env_config_error"
    error = page["error"]
    assert error.startswith("Cloud setup failed (timeout). The task was not sent.") and command in error
    assert "one may exist" in error and "only this request" in error and " UTC, run " in error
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
        before["account_change"],
        tool(d, "spawn", name="box", environment="managed", prompt="Work")["structuredContent"]["account_change"],
    ):
        assert f"creates the private configuration '{cloud.CONFIG_NAME}' on your account" in text
        assert "stays" in text and "Only the web page" in text and "delete" in text
    wait_ready(d, ["box"])
    assert bundle.service.names().count("CreateConfig") == 1
    # The configuration exists now.
    assert "account_change" not in tool(d, "capabilities", refresh=True)["structuredContent"]


def test_ready_configuration_gives_no_notice(tmp_path, managed):  # noqa: F811
    d = server(tmp_path, managed)
    try:
        assert "account_change" not in tool(d, "capabilities", refresh=True)["structuredContent"]
        receipt = tool(d, "spawn", name="box", environment="managed", prompt="Work")["structuredContent"]
        assert "account_change" not in receipt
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
            in (receipt["structuredContent"]["account_change"])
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
