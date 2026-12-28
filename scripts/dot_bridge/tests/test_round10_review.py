# SPDX-License-Identifier: 0BSD
"""Offline regressions for the round 10 review."""

import json
import logging
import time
from threading import Timer
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from conftest import make_test_jwt, write_auth_json
from filelock import FileLock
from provider_harness import CATALOG, Harness
from test_fix_f import codex_bundle, server, tool, wait_ready
from test_qa_blind_fixes import write_catalog
from test_room_transport import DOT, ROOM, FakeRoom
from test_worker_plane import notif

from dot_bridge import auth, delegate, worker_plane, ws
from dot_bridge.asb import AsbClient, AsbTurnDriver
from dot_bridge.auth import AuthManager, load_auth_file
from dot_bridge.backend import DotsBackendClient, RoomSendUncertainError
from dot_bridge.doctor import readiness
from dot_bridge.dots_workers import validate_dots
from dot_bridge.errors import FORBIDDEN_MESSAGES, BackendError, BridgeError, UpstreamForbidden
from dot_bridge.responses import ResponseHistory, Turn
from dot_bridge.upstream import check_status, last_edge_block


def configure(home, data):
    path = home / ".dot_bridge" / "model-aliases.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def test_replacing_invalid_aliases_during_validation_warns_for_both_revisions(tmp_path, caplog, monkeypatch):
    from dot_bridge.model_aliases import profile_aliases

    configure(tmp_path, "{")
    parse = json.loads

    def parse_after_edit(source, **kwargs):
        if source == "{":
            configure(tmp_path, "{  ")
        return parse(source, **kwargs)

    monkeypatch.setattr(json, "loads", parse_after_edit)
    for _ in range(3):
        assert profile_aliases(tmp_path) == {}
    assert sum("model-aliases.json" in rec.message for rec in caplog.records) == 2


def test_truncated_config_preserves_clients_and_warns_once(tmp_path, caplog):
    h = Harness(tmp_path)
    try:
        configure(h.home, "{")
        caplog.set_level(logging.WARNING)
        assert h.get("/v1/codex/models").status_code == 200
        assert h.post("/v1/responses", {"model": CATALOG[0]["slug"], "input": "hi"}).status_code == 200
        assert sum("model-aliases.json" in rec.message for rec in caplog.records) == 1
        configure(h.home, "{  ")
        assert h.get("/v1/codex/models").status_code == 200
        assert sum("model-aliases.json" in rec.message for rec in caplog.records) == 2
        home = tmp_path / "home"
        write_catalog(home, CATALOG)
        configure(home, "{")
        d = server(tmp_path, codex_bundle())
        assert tool(d, "capabilities")["structuredContent"]["models"][0]["model"] == CATALOG[0]["slug"]
    finally:
        h.stop()


@pytest.mark.parametrize("name", ["gpt-a", "short"])
def test_legacy_effort_cannot_bypass_alias(tmp_path, name):
    h = Harness(tmp_path)
    try:
        h.bundle.backend.get_wham_models.return_value = {
            "models": [dict(CATALOG[0], slug=n) for n in ("gpt-a", "gpt-b")]
        }
        target = {"model": "gpt-b", "effort": "high"}
        configure(h.home, {"gpt-*": target, "short": target})
        r = h.post("/v1/responses", {"model": name + "@low", "input": "hi"})
        assert r.status_code == 200
        assert r.headers.get("x-dot-bridge-model-alias") == name + "->gpt-b"
        assert h.log(1)[-1]["effort"] == "high"
    finally:
        h.stop()


def test_codex_alias_inheritance_and_confirmation(tmp_path):
    home = tmp_path / "home"
    configure(home, {"short": {"model": "gpt-a", "effort": "high", "context_window": 128000}, "gpt-*": "gpt-b"})
    bundle = codex_bundle()
    resolver = bundle.sessions.model_resolver
    resolver.backend.auth.codex_home = home
    resolver.get_catalog.return_value = [
        dict(id=name, supported_efforts=["high", "low"], max_context_window=500000) for name in ("gpt-a", "gpt-b")
    ]
    resolver.resolve.side_effect = lambda model, effort, context_window: (model, effort, context_window or 500000)
    d = server(tmp_path, bundle, allow_codex=True)
    result = tool(
        d,
        "spawn",
        backend="codex",
        name="batch",
        model="short",
        assignments=[{"name": "child", "prompt": "read", "effort": "low"}, {"name": "other", "prompt": "read"}],
    )
    try:
        assert not result["isError"]
        settings = result["structuredContent"]["helper_settings"]
        for helper in ("child", "other"):
            assert settings[helper] == dict(
                model="gpt-a", effort="high", context_window=128000, model_alias="short->gpt-a"
            )
        page = wait_ready(d, ["batch"], verbose=True, all=True)[0]
        assert page["settings"]["confirmed"]["child"]["model_alias"] == "short->gpt-a"
    finally:
        tool(d, "close", name="batch")


def direct(home, reply):
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=reply))) as client:
        mgr = AuthManager(home, codex_bin="", desktop_wait_seconds=0, allow_direct_refresh=True, http_client=client)
        mgr.refresh(previous_access_token=load_auth_file(home).access_token)


def test_identity_only_malformed_refresh_preserves_profile(tmp_path):
    path = tmp_path / "auth.json"
    path.write_text(
        json.dumps({"tokens": {"access_token": "opaque", "id_token": make_test_jwt(), "refresh_token": "initial"}})
    )
    before = load_auth_file(tmp_path)
    with pytest.raises(BackendError):
        direct(tmp_path, {"id_token": "broken"})
    assert load_auth_file(tmp_path) == before


def test_expired_room_skips_final_poll(tmp_path):
    room = FakeRoom(tmp_path)
    room.read_all_after = Mock(side_effect=BackendError("slow read", status_code=504))
    result = ws.wait_for_room_turn(
        room,
        dot=DOT,
        room_id=ROOM,
        message_id="sample",
        watcher=None,
        pre_turns=frozenset(),
        pre_known=False,
        deadline=time.monotonic() - 1,
    )
    assert result.status == "timeout"
    room.read_all_after.assert_not_called()


def room_turn(room, live=False):
    return delegate.run_room_turn(room, dot_obj=DOT, room_id=ROOM, text="test", timeout=1, use_live=live)


def test_failed_poll_records_unresolved_send(tmp_path):
    room = FakeRoom(tmp_path)
    room.read_all_after = Mock(side_effect=BackendError("slow poll", status_code=504))
    try:
        result = room_turn(room)
    except BackendError:
        pass
    else:
        assert result.status == "timeout"
    assert delegate.AbandonedRegistry(tmp_path).get(ROOM) is not None


def test_unattached_watcher_exhausts_budget_before_send(tmp_path, monkeypatch):
    room = FakeRoom(tmp_path)
    watcher = Mock()
    watcher.snapshot.return_value = ws.LiveSnapshot()
    clock = [0.0]
    watcher.wait_change.side_effect = lambda *a: clock.__setitem__(0, clock[0] + 1.1)
    monkeypatch.setattr(delegate, "RoomLiveWatcher", Mock(return_value=Mock(start=Mock(return_value=watcher))))
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    try:
        room_turn(room, live=True)
    except BridgeError:
        pass
    assert room.posts == []


def test_reconcile_never_reposts_after_expiry(tmp_path, monkeypatch):
    room = FakeRoom(tmp_path)
    room.send_message = Mock(side_effect=RoomSendUncertainError("uncertain"))
    clock = [0.0]

    def lookup(*args, **kw):
        clock[0] = 1.1

    room.find_message_by_request_id = Mock(side_effect=lookup)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    with pytest.raises(RoomSendUncertainError):
        room_turn(room)
    assert room.send_message.call_count == 1
    assert room.find_message_by_request_id.call_count == 1


def test_ineligible_aliases_are_never_offered_or_admitted(tmp_path):
    h = Harness(tmp_path)
    try:
        rows = [dict(CATALOG[0], slug="visible"), dict(CATALOG[0], slug="private", visibility="hide")]
        h.bundle.backend.get_wham_models.return_value = {"models": rows}
        h.bundle.asb.list_models.return_value = {"models": []}
        h.bundle.backend.list_dots.return_value = []
        aliases = {"secret": "private", "missing": "absent", "bad": {"model": "visible", "effort": "bogus"}}
        configure(h.home, aliases)
        listed = h.get("/v1/models").json()["data"]
        assert not set(aliases).intersection(m["id"] for m in listed)
        assert not set(aliases).intersection(m["slug"] for m in h.get("/v1/codex/models").json()["models"])
        for name in aliases:
            with pytest.raises(BridgeError):
                validate_dots({"model": name, "name": "demo"}, h.home, lambda: rows)
            assert h.post("/v1/responses", {"model": name, "input": "hi"}).status_code == 400
    finally:
        h.stop()


def test_patterns_are_discovery_only_and_worker_size_is_normalized(tmp_path):
    h = Harness(tmp_path)
    try:
        h.bundle.backend.get_wham_models.return_value = {
            "models": [dict(CATALOG[0], slug="target", context_window=64000, max_context_window=160000)]
        }
        configure(h.home, {"claude-*": "target", "short": "target"})
        data = h.get("/v1/codex/models").json()
        by_name = {r["slug"]: r for r in data["models"]}
        assert "claude-*" not in by_name
        assert "claude-*" in data["alias_patterns"]
        assert by_name["short"]["context_window"] == 160000
        assert h.post("/v1/responses", {"model": "claude-one", "input": "hi"}).status_code == 200
    finally:
        h.stop()


@pytest.mark.parametrize(
    "error,expected",
    [({"code": "token_expired"}, "forbidden"), ({"code": "access_denied", "source": "WAF"}, "edge_blocked")],
)
def test_structured_diagnosis_beats_proxy_headers(tmp_path, error, expected):
    resp = httpx.Response(403, json={"error": error}, headers={"cf-ray": "example"})
    with pytest.raises(UpstreamForbidden) as raised:
        check_status(AuthManager(tmp_path), resp)
    assert raised.value.code == expected
    assert last_edge_block(tmp_path) == (expected == "edge_blocked")


@pytest.mark.parametrize("code", FORBIDDEN_MESSAGES)
def test_delegation_forbidden_advice(code):
    assert delegate.public_error(UpstreamForbidden(code)) == (code, FORBIDDEN_MESSAGES[code])


@pytest.mark.parametrize("failure", [1, 2])
def test_direct_save_failure_reports_rotation(tmp_path, monkeypatch, failure):
    write_auth_json(tmp_path)
    save = auth._atomic_write_json
    count = 0

    def fail(path, raw):
        nonlocal count
        count += 1
        if count == failure:
            raise OSError("disk full")
        save(path, raw)

    monkeypatch.setattr(auth, "_atomic_write_json", fail)
    with pytest.raises(BackendError) as exc:
        # A genuinely new access value must reach the second write even within the same second.
        direct(tmp_path, {"refresh_token": "changed", "access_token": make_test_jwt(exp=int(time.time()) + 7200)})
    report = auth.load_refresh_report(tmp_path)
    assert report["status"] == "failed"
    assert report["refresh_token_rotated"] == (failure == 2)
    assert (load_auth_file(tmp_path).refresh_token == "changed") == (failure == 2)
    if failure == 1:
        assert "sign in" in str(exc.value).lower()


@pytest.mark.parametrize("responses,budget,expected", [([(503, 0), (429, 8)], 5, 429), ([(503, 120)], 40, 503)])
def test_retry_after_is_a_minimum_and_throttling_wins(tmp_path, responses, budget, expected):
    write_auth_json(tmp_path)
    calls = []

    def handler(request):
        status, delay = responses[min(len(calls), len(responses) - 1)]
        calls.append(status)
        return httpx.Response(status, headers={"Retry-After": str(delay)})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        api = DotsBackendClient(AuthManager(tmp_path), http_client=client, timeout=40, sleep_fn=lambda _: None)
        with pytest.raises(BridgeError) as raised:
            api.request_json("GET", "/test", deadline=time.monotonic() + budget)
    assert raised.value.status_code == expected
    assert raised.value.retry_after == responses[-1][1]
    assert len(calls) == len(responses)


def test_room_drift_batches_identical_replies(tmp_path, monkeypatch):
    api = FakeRoom(tmp_path)
    save = Mock(wraps=worker_plane.add_drift)
    monkeypatch.setattr(worker_plane, "add_drift", save)
    for _ in range(5):
        ws.parse_ws_frames('{"reply":{"type":"unfamiliar"}}', backend=api)
    assert save.call_count == 0
    ws.flush_room_drift(tmp_path)
    assert save.call_count == 1
    assert worker_plane.read_drift(tmp_path / ".dot_bridge" / "workers") == {"ws:reply": 5}


def test_worker_drift_is_scoped_and_flushed_once_per_home(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    client = SimpleNamespace(auth=AuthManager(a))
    driver = AsbTurnDriver(client, "test")
    driver._handle(notif("newScopedNotification"))
    label = "notification:newScopedNotification"

    def snapshot(home):
        return readiness(home, catalog_age=None, dot_limited=False, codex_credits=False)["drift"]

    assert snapshot(a)[label] == 1
    assert label not in snapshot(b)
    for home in (b, a, a):
        pool = worker_plane.WorkerPool(home, None, None, diagnostics_only=True)
        pool.flush_drift()
        assert worker_plane.read_drift(pool.root).get(label, 0) == int(home == a)


@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("chat,stream", [(True, False), (False, False), (True, True)])
def test_room_provenance_survives_nonempty_usage(tmp_path, project, chat, stream):
    h = Harness(tmp_path, force_plane="room")
    try:
        result = dict(
            status="completed",
            text="ok",
            plane="room",
            usage={"input_tokens": 13, "output_tokens": 7, "total_tokens": 20},
            estimated_tokens=True,
        )
        h.bundle.delegates.delegate.return_value = result
        h.bundle.sessions.run.return_value = result
        body = {"model": "dot:primary", "stream": stream}
        if project:
            body["project_id"] = "demo"
        if chat:
            body.update(messages=[dict(role="user", content="hi")], stream_options={"include_usage": True})
        else:
            body.update(input="hi")
        r = h.post("/v1/chat/completions" if chat else "/v1/responses", body)
        assert r.status_code == 200
        if stream:
            lines = [line[6:] for line in r.text.splitlines() if line.startswith("data: ")]
            usage = json.loads(lines[-2])["usage"]
        else:
            assert r.headers["x-dot-bridge-usage"] == "estimated"
            usage = r.json()["usage"]
        assert usage["estimated"] and usage["total_tokens"] == 20
    finally:
        h.stop()


@pytest.mark.parametrize("rpc", [True, False])
def test_refresh_wait_uses_caller_deadline(tmp_path, rpc):
    write_auth_json(tmp_path)
    mgr = AuthManager(tmp_path, codex_bin="", desktop_wait_seconds=0)
    lock = FileLock(str(tmp_path / "dot_bridge_refresh.lock"), thread_local=False)
    lock.acquire()
    release = Timer(1.5, lock.release)
    release.start()
    try:
        with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401))) as client:
            api = (AsbClient if rpc else DotsBackendClient)(mgr, http_client=client)
            start = time.monotonic()
            with pytest.raises(BridgeError):
                if rpc:
                    api.unary("ThreadService/List", deadline=start + 0.2)
                else:
                    api.request_json("GET", "/test", deadline=start + 0.2)
            assert time.monotonic() - start < 0.8
    finally:
        release.cancel()
        lock.release()


def test_self_alias_preserves_real_target(tmp_path):
    h = Harness(tmp_path)
    try:
        model = CATALOG[0]["slug"]
        configure(h.home, {model: {"model": model, "effort": "high"}})
        assert h.post("/v1/responses", {"model": model, "input": "hi"}).status_code == 200
        assert h.log(1)[-1]["effort"] == "high"
        write_catalog(h.home, CATALOG)
        assert validate_dots({"model": model, "name": "demo"}, h.home)[1] == "high"
    finally:
        h.stop()


def test_auto_reminder_allows_final_answer():
    data = {"input": "hi", "tools": [{"type": "function", "name": "read", "parameters": {"type": "object"}}]}

    def reminder(choice):
        turn = Turn.prepare(dict(data, tool_choice=choice), ResponseHistory(), ("test",), {})
        return json.loads(turn.prompt.splitlines()[-1])["reminder"]

    assert "final answer" in reminder("auto").lower()
    assert "final answer" not in reminder("required").lower()


def test_asb_visibility_hides_alias_source(tmp_path):
    from dot_bridge.analytics import discover_unified_models

    api = Mock()
    api.get_wham_models.return_value = {"models": []}
    rpc = Mock()
    rpc.list_models.return_value = {"models": [{"id": "hidden-model", "visibility": "hide"}]}
    assert discover_unified_models(api, rpc)["models"] == []


def test_proactive_failed_rotation_keeps_usable_access_and_warns(tmp_path, monkeypatch):
    write_auth_json(tmp_path, exp=int(time.time()) + 100)
    current = load_auth_file(tmp_path)
    monkeypatch.setattr(auth, "_atomic_write_json", Mock(side_effect=PermissionError()))
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"refresh_token": "changed"}))
    ) as c:
        mgr = AuthManager(tmp_path, codex_bin="", desktop_wait_seconds=0, allow_direct_refresh=True, http_client=c)
        assert mgr.read().access_token == current.access_token
        assert "sign in" in mgr.last_refresh["warning"].lower()


def test_request_can_time_out_during_active_rotation(tmp_path):
    import threading

    from dot_bridge.upstream import request_deadline

    write_auth_json(tmp_path)
    current = load_auth_file(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def handler(req):
        started.set()
        release.wait(3)
        return httpx.Response(
            200, json={"refresh_token": "changed", "access_token": make_test_jwt(exp=int(time.time() + 7200))}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        mgr = AuthManager(tmp_path, codex_bin="", desktop_wait_seconds=0, allow_direct_refresh=True, http_client=client)
        try:
            with request_deadline(time.monotonic() + 0.4), pytest.raises(BackendError) as error:
                mgr.refresh(previous_access_token=current.access_token)
            assert error.value.status_code == 504 and started.is_set()
        finally:
            release.set()
        fresh = mgr.refresh(previous_access_token=current.access_token)
        assert fresh.refresh_token == "changed" and fresh.access_token != current.access_token


def test_lookup_failure_after_uncertain_post_is_recorded(tmp_path):
    room = FakeRoom(tmp_path)
    room.send_message = Mock(side_effect=RoomSendUncertainError("uncertain"))
    room.find_message_by_request_id = Mock(side_effect=BackendError("expired", status_code=504))
    with pytest.raises(RoomSendUncertainError):
        room_turn(room)
    assert delegate.AbandonedRegistry(tmp_path).get(ROOM) is not None
    assert room.send_message.call_count == 1
