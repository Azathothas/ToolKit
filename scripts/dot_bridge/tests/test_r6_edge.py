# SPDX-License-Identifier: 0BSD
import gzip
import hashlib
import hmac
import json
import threading
import time
import tomllib
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from conftest import write_auth_json
from provider_harness import CATALOG, TOKEN, WORKER_CATALOG, Harness
from test_managed_gateway import _free_port

from dot_bridge import (
    acceptance,
    desktop,
    dots_workers,
    gateway,
    http_server,
    install_mcp,
    log_review,
    mcp_probe,
    remote_mcp,
    watch_codex,
)
from dot_bridge.catalog import ModelCatalog
from dot_bridge.errors import BridgeError, ValidationError
from dot_bridge.provider_bridge import RequestDefaults, parse_request
from dot_bridge.worker_plane import WorkerUnavailable


@pytest.fixture
def server(tmp_path):
    h = Harness(tmp_path, max_concurrent=1, instance="a" * 32)
    try:
        yield h
    finally:
        h.stop()


def test_reserved_challenge(server, monkeypatch):
    state = server.server.state
    monkeypatch.setattr(state.preauth_limiter, "allow", lambda *_: (False, 1))
    with state.concurrency_sem:
        assert server.get("/healthz", auth=False).status_code == 503
        assert gateway._probe(server.server.server_port, TOKEN, "a" * 32)
    assert server.get("/healthz", auth=False).status_code == 429


@pytest.mark.parametrize("code", [429, 503, None])
def test_busy_owner(tmp_path, monkeypatch, code):
    port = _free_port()
    desktop.use_backend(tmp_path, "dots", port=port, gateway_fetch=None)
    root = tmp_path / ".dot_bridge"
    credential = "b" * 64
    (root / "managed-token.txt").write_text(credential)
    instance = "a" * 32
    record = dict(mode="worker", port=port, instance=instance, code_version=gateway._code_version())
    (root / "managed.json").write_text(json.dumps(record))
    monkeypatch.setattr(gateway, "_active", lambda _: True)
    stop = Mock()
    monkeypatch.setattr(gateway, "_stop_managed", stop)
    attempts = []

    def health(request):
        attempts.append(1)
        assert "authorization" not in request.headers
        if code is None:
            raise httpx.ReadTimeout("busy")
        if len(attempts) == 1:
            return httpx.Response(code)
        challenge = request.headers["x-bridge-challenge"]
        proof = hmac.digest(
            hashlib.sha256(credential.encode()).digest(), f"health:{instance}:{challenge}".encode(), "sha256"
        ).hex()
        return httpx.Response(200, json=dict(status="ok", instance=instance, proof=proof))

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(health), **kw))
    if code is None:
        with pytest.raises(BridgeError, match="busy"):
            gateway.manage(tmp_path, "token")
    else:
        assert gateway.manage(tmp_path, "token")["token"] == credential
    assert len(attempts) >= 2
    stop.assert_not_called()


@pytest.mark.parametrize("proof", ["", "wrong"])
def test_foreign_listener(server, monkeypatch, proof):
    home = server.home
    root = home / ".dot_bridge"
    root.mkdir(exist_ok=True)
    (root / "managed-token.txt").write_text("b" * 64)
    (root / "managed.json").write_text(
        json.dumps(dict(mode="worker", instance="a" * 32, port=server.server.server_port))
    )
    monkeypatch.setattr(gateway, "_active", lambda _: True)
    conn = Mock()
    conn.getresponse.return_value.status = 200
    conn.getresponse.return_value.read.return_value = json.dumps(
        dict(status="ok", instance="a" * 32, proof=proof)
    ).encode()
    monkeypatch.setattr(gateway.http.client, "HTTPConnection", lambda *a, **kw: conn)
    base = server.base + "/v1"
    assert not gateway.verified_gateway(home, base)
    assert desktop._gateway_catalog(home, base, False) is None
    with pytest.raises(ValidationError):
        gateway.managed_request(home, base, "/codex/usage", timeout=1)
    assert conn.request.call_count == 2
    assert all(
        c.args[1] == "/healthz" and "Authorization" not in c.kwargs["headers"] for c in conn.request.call_args_list
    )


@pytest.mark.parametrize("reverse", [True, False])
def test_principal_conflicts(tmp_path, reverse):
    digest = http_server.hash_token(TOKEN)
    file = tmp_path / "tokens"
    file.write_text("other=sha256:" + digest)
    raw = http_server.parse_token_specs([TOKEN])
    mapped = http_server.load_token_file(file)
    for other in [raw, http_server.parse_token_specs(["first=" + digest], already_hashed=True)]:
        with pytest.raises(ValidationError) as err:
            http_server.create_http_server(
                Mock(),
                http_server.HttpGatewayConfig(port=0, principals=(mapped + other if reverse else other + mapped)),
            )
        assert TOKEN not in str(err.value) and digest not in str(err.value)
    config = http_server.HttpGatewayConfig(
        port=0, principals=mapped + http_server.parse_token_specs(["other=" + TOKEN])
    )
    dispatcher = Mock()
    dispatcher.profile_ctx.discovered = ()  # The start looks for the profiles of the tokens. None is there.
    with http_server.create_http_server(dispatcher, config):
        assert config.principals == mapped


@pytest.mark.parametrize("encoding,encode", [("gzip", gzip.compress), ("deflate", zlib.compress)])
def test_malformed_frames(server, encoding, encode):
    data = encode(b'{"input":"hello"}')
    with httpx.Client(
        base_url=server.base, headers={"Authorization": "Bearer " + TOKEN, "Content-Encoding": encoding}
    ) as c:
        for path in ("/v1/responses", "/mcp"):
            for raw in (data[:-3], data + b"junk", data + data):
                # The server takes one request at a time here. The one before gives its place back after its answer.
                for _ in range(100):
                    response = c.post(path, content=raw)
                    if response.status_code != 503:
                        break
                    time.sleep(0.02)
                assert response.status_code == 400 and "invalid_compressed_body" in response.text
    server.dispatcher.handle_message.assert_not_called()
    server.bundle.delegates.delegate.assert_not_called()
    with pytest.raises(ValidationError, match="exceeds"):
        http_server._decompress_body_bounded(data, encoding, 2)


def test_picker_prunes_expired_versions(tmp_path):
    clock = [0]
    catalog = ModelCatalog(clock=lambda: clock[0], ttl_s=1, stale_max_s=2)
    backend = Mock()
    for stamp in range(3):
        clock[0] = stamp
        backend.get_wham_models.return_value = {"models": [dict(CATALOG[0], slug=str(stamp))]}
        catalog.rows(backend, tmp_path, str(stamp))
    assert [rows[0]["slug"] for rows in catalog.live_rows(tmp_path)] == ["2", "1"]
    assert len(catalog._rows) == 2


@pytest.mark.parametrize("chat", [True, False])
def test_tool_retry(tmp_path, chat):
    h = Harness(tmp_path, force_plane="room")
    tool = {"name": "lookup", "parameters": {"type": "object"}}
    data = {"model": CATALOG[0]["slug"], "prompt_cache_key": "room", "tool_choice": "required"}
    if chat:
        path = "/v1/chat/completions"
        data.update(messages=[{"role": "user", "content": "read"}], tools=[{"type": "function", "function": tool}])
    else:
        path = "/v1/responses"
        data.update(input="read", tools=[{"type": "function", **tool}])
    prompts = []
    barrier = threading.Barrier(2, timeout=5)

    def reply(prompt, **kwargs):
        prompts.append(prompt)
        if len(prompts) <= 2:
            barrier.wait()
        envelope = json.loads(prompts[0].splitlines()[-1])
        return dict(status="completed", text=json.dumps(dict(request=envelope["request"], tool="lookup", arguments={})))

    h.bundle.delegates.delegate.side_effect = reply
    try:
        with ThreadPoolExecutor(2) as pool:
            headers = {"Idempotency-Key": "retry"}
            responses = list(pool.map(lambda _: h.post(path, data, headers), range(2)))
        for res in [*responses, h.post(path, data, headers)]:
            assert res.status_code == 200 and "lookup" in res.text
        assert len(set(prompts)) == 1
        assert "invalid_tool_call" in h.post(path, data, {"Idempotency-Key": "different"}).text
    finally:
        h.stop()


@pytest.mark.parametrize("stream", [True, False])
def test_fallback_error_headers(tmp_path, stream, monkeypatch):
    h = Harness(tmp_path, fallback_plane="room")
    try:
        monkeypatch.setattr(h.server.state.bridge, "open", Mock(side_effect=WorkerUnavailable("busy", [])))
        h.bundle.delegates.delegate.side_effect = BridgeError("busy", code="room_busy")
        body = dict(model=CATALOG[0]["slug"], input="hi", stream=stream)
        res = h.post("/v1/responses", body)
        row = h.log(1)[-1]
        assert res.status_code == row["status"] == (200 if stream else 429)
        assert row["outcome"] == "failed" and row["error_code"] == "room_busy"
        for field, value in [("route", "room"), ("billing", "dot"), ("fallback-from", "worker")]:
            assert res.headers["x-dot-bridge-" + field] == value
        h.bundle.sessions.run.side_effect = ValidationError("bad")
        res = h.post("/v1/responses", dict(body, project_id="p"))
        assert res.status_code == h.log(2)[-1]["status"] == 400
        assert res.headers["x-dot-bridge-route"] == "project"
    finally:
        h.stop()


def test_routing_and_network(server, monkeypatch):
    bridge = server.server.state.bridge
    req = parse_request({"input": "hi"}, {}, wire="responses", defaults=RequestDefaults())
    bridge.environment = "managed"
    assert not bridge.environment_for(req).offline
    assert dots_workers.validate_environment(dict(backend="dots", environment="managed", network=False))["offline"]
    bridge.environment = "none"
    server.server.state.config.force_plane = "worker"
    reply = server.post("/v1/responses", dict(model=CATALOG[0]["slug"], input="hi"), {"x-dot-bridge-plane": "room"})
    assert reply.headers["x-dot-bridge-route"] == "room"
    server.server.state.config.force_plane = "room"
    opened = Mock(side_effect=WorkerUnavailable("blocked", []))
    monkeypatch.setattr(bridge, "open", opened)
    assert (
        server.post(
            "/v1/responses", dict(model=CATALOG[0]["slug"], input="hi"), {"x-dot-bridge-plane": "worker"}
        ).status_code
        == 503
    )
    opened.assert_called_once()
    assert (
        server.post(
            "/v1/responses", dict(model=CATALOG[0]["slug"], input="hi"), {"x-dot-bridge-plane": "subagent"}
        ).status_code
        == 403
    )


@pytest.mark.parametrize("invalid", ["config.toml", ".dot_bridge/gateway-settings.json"])
def test_stop_uses_active_lease(tmp_path, monkeypatch, invalid):
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    (tmp_path / invalid).write_text("[")
    lease = root / "managed.json"
    lease.write_text(json.dumps(dict(instance="a" * 32, mode="worker", port=19553)))
    monkeypatch.setattr(gateway, "_active", lambda _: True)
    stop = Mock(return_value=False)
    monkeypatch.setattr(gateway, "_stop_managed", stop)
    assert not gateway.manage(tmp_path, "stop")["running"]
    stop.assert_called_once()
    monkeypatch.setattr(gateway, "_active", lambda _: False)
    assert gateway.manage(tmp_path, "stop")["stale_cleaned"]
    stop.assert_called_once()


@pytest.mark.parametrize("module", ["provider_bridge.py", "credits.py", "policy.json"])
def test_runtime_version(tmp_path, monkeypatch, module):
    monkeypatch.setattr(gateway, "__file__", str(tmp_path / "gateway.py"))
    path = tmp_path / module
    path.write_text("before")
    version = gateway._code_version()
    path.write_text("after")
    assert version != gateway._code_version() == gateway._code_version()


@pytest.mark.parametrize("setup", [True, False])
def test_picker_start(tmp_path, setup):
    write_auth_json(tmp_path)
    port = _free_port()
    row = dict(CATALOG[0], supported_reasoning_levels=[{"effort": "max"}])
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [row]}))
    if setup:
        install_mcp.setup_profile(tmp_path, port=port, max_models=False)
    else:
        desktop.use_backend(tmp_path, "dots", max_models=False, port=port, gateway_fetch=None)
    try:
        gateway.manage(tmp_path, "token")
        record = gateway._read_record(tmp_path / ".dot_bridge/managed.json")
        assert record["settings"]["expose_max_models"] is False
        assert gateway.manage(tmp_path, "status")["settings_match"]
        assert not desktop.use_backend(tmp_path, "dots", max_models=False, gateway_fetch=None)["changed"]
    finally:
        gateway.manage(tmp_path, "stop")


def test_managed_bulk_install(tmp_path, monkeypatch):
    profiles = [SimpleNamespace(name=name, codex_home=tmp_path / name) for name in ("one", "two")]
    monkeypatch.setattr(install_mcp, "discover_profiles", lambda *a, **kw: profiles)
    for profile in profiles:
        profile.codex_home.mkdir()
    install = install_mcp.install_provider_for_targets
    base = f"http://127.0.0.1:{_free_port()}/v1"
    with pytest.raises(ValidationError, match="distinct"):
        install(all_profiles=True, base_url=base)
    ports = []
    for profile in profiles:
        assert not (profile.codex_home / "config.toml").exists()
        ports.append(_free_port())
        gateway.manage(profile.codex_home, "configure", "worker", ports[-1])
    install(all_profiles=True, base_url=base, dry_run=True)
    assert not list(tmp_path.rglob("config.toml"))
    install(all_profiles=True, base_url=base, set_default=True)
    for profile, port in zip(profiles, ports, strict=True):
        assert gateway._wired(profile.codex_home, port)
    home = profiles[0].codex_home
    old = gateway._saved_settings(home)
    with monkeypatch.context() as patch:
        patch.setattr(install_mcp, "update_codex_provider_config", Mock(side_effect=OSError))
        with pytest.raises(OSError):
            install(codex_home=home, base_url=base)
        assert gateway._saved_settings(home) == old
    with monkeypatch.context() as patch:
        patch.setattr(gateway, "_active", lambda _: True)
        patch.setattr(gateway, "_read_record", lambda _: old)
        (home / ".dot_bridge/gateway.owner").touch()
        with pytest.raises(ValidationError, match="running"):
            install(codex_home=home, base_url=base)
    install(codex_home=home, base_url=base, set_default=True)
    port = gateway._saved_settings(home)["port"]
    assert base.endswith(f":{port}/v1") and gateway._wired(home, port)


@pytest.mark.parametrize(
    "case", ["ok", "echo", "failed", "missing", "404", "fallback", "reflect", "wrong_route", "infinite"]
)
def test_acceptance_wires(tmp_path, monkeypatch, case):
    token = "unique" + "Credential"

    def respond(req):
        path = req.url.path
        if path.endswith("healthz"):
            return httpx.Response(200)
        if path.endswith("models"):
            return httpx.Response(200, json={"models": CATALOG})
        if path.endswith("usage"):
            amount = {"reflect": token, "infinite": "Infinity"}.get(case, "1.25")
            return httpx.Response(
                200,
                json={
                    "reached": False,
                    "usage_periods": [dict(period="month", current_usage_amount=dict(unit="usd", amount=amount))],
                },
            )
        data = json.loads(req.content)
        headers = {
            "x-dot-bridge-route": {"reflect": token, "wrong_route": "room"}.get(case, "dot_worker"),
            "x-dot-bridge-billing": "dot",
            "x-dot-bridge-confirmed-effort": "high",
        }
        if case == "fallback":
            headers["x-dot-bridge-fallback-from"] = "worker"
        if path.endswith("responses"):
            marker = data["instructions"].split()[-1]
            assert marker not in data["input"]
            payload = dict(
                status="failed" if case == "failed" else "completed",
                input=marker,
                output=[
                    dict(
                        type="message",
                        role="assistant",
                        content=[dict(type="output_text", text="wrong" if case == "echo" else marker)],
                    )
                ],
            )
        else:
            marker = data["messages"][0]["content"].split()[-1]
            if case == "404":
                return httpx.Response(404)
            payload = dict(
                choices=[]
                if case == "missing"
                else [dict(finish_reason="stop", message=dict(role="assistant", content=marker))]
            )
        return httpx.Response(200, headers=headers, json=payload)

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    report = acceptance.Report()
    acceptance._openai(
        report,
        tmp_path,
        "http://127.0.0.1:19001/v1",
        token,
        live=True,
        model=CATALOG[0]["slug"],
        effort="high",
        timeout=2,
    )
    assert all(c.ok for c in report.checks) is (case == "ok")
    report.run("test", "reflection", lambda: (False, "." * 396 + token))
    assert "unique" not in json.dumps([c.to_dict() for c in report.checks])


@pytest.mark.parametrize("as_json", [False, True])
def test_diagnostics(tmp_path, capsys, as_json):
    bad = "[" * 10000 + "]" * 10000 + "\n"
    path = tmp_path / "rollout"
    other = tmp_path / "other"
    events = [
        dict(type="error", message="Bearer demo\u200bSuffixHidden"),
        dict(type="item.completed", item=dict(type="reasoning", text="Bearer \x1b[32mSuffixHidden\x1b[0m")),
    ]
    path.write_text(bad + "\n".join(map(json.dumps, events)))
    other.write_text(json.dumps(dict(type="error", message="next stream")))
    watch_codex.watch([path, other], once=True, as_json=as_json)
    out = capsys.readouterr().out
    assert "SuffixHidden" not in out and "next stream" in out and "reasoning" in out
    path.write_text(
        bad
        + "\n".join(
            map(
                json.dumps,
                [
                    dict(status=200),
                    dict(error_code="ledger_OSError"),
                    dict(event="ledger_error", error_code="ledger_ValueError"),
                ],
            )
        )
    )
    summary = log_review.gateway_summary(path, None)
    assert summary["malformed_lines"] == summary["requests"] == 1
    assert summary["status"] == {"200": 1} and sum(summary["errors"].values()) == 2


@pytest.mark.parametrize("case", ["fork", "prewarm_orbit", "mismatch", "failed", "missing", "wrong_turn", "bad_reply"])
def test_probe_proof(monkeypatch, case):
    peer = mcp_probe.Peer(Mock(), "local")
    calls = []

    def request(method, params):
        action = params["name"]
        args = params["arguments"]
        calls.append((action, args))
        if action == "worker_spawn":
            if case == "bad_reply" and len(calls) == 1:
                return {"content": 42}
            data = dict(name=args["name"], turn=1, status="running", model="alpha", effort="high")
        elif action == "worker_wait":
            data = dict(
                ready=[dict(name=args["names"][0], turn=1, status="failed" if case == "failed" else "completed")]
            )
        elif action == "worker_result":
            assert args["turn"] == 1
            worker = dict(
                route="dot_worker",
                model="alpha",
                status="completed",
                model_accepted=True,
                effort="high",
                effort_evidence="thread_default",
                strategy="fork",
                billing_basis="forked_dot_thread",
            )
            if case == "prewarm_orbit":
                worker.update(strategy=case, billing_basis="client_service_label")
            if case == "missing":
                del worker["model_accepted"]
            key = "other" if case == "mismatch" else args["name"]
            data = dict(
                name=args["name"],
                turn=2 if case == "wrong_turn" else 1,
                status="completed",
                text="REMOTE_OK",
                route="dot_worker",
                fallback=False,
                settings=dict(confirmed={key: worker}, requested=dict(model="alpha", effort="high")),
            )
        else:
            data = dict(status="closed", remote_archive="confirmed")
        return {"structuredContent": data}

    monkeypatch.setattr(peer, "request", request)
    if case == "failed":
        with pytest.raises(ValidationError, match="worker_wait"):
            mcp_probe._spawn(peer)
    else:
        result = mcp_probe._spawn(peer)
        assert result["verified"] is (case in ("fork", "bad_reply"))
        if case == "prewarm_orbit":
            assert result["billing_basis"] == "client_service_label"
        if case == "bad_reply":
            assert calls[0] == calls[1]
    assert calls[-1][0] == "worker_close"


@pytest.mark.parametrize(
    "rows", [[], [dict(CATALOG[0], slug="other")], [dict(CATALOG[0], supported_reasoning_levels=["low"])]]
)
def test_remote_retry(tmp_path, monkeypatch, rows):
    key = "a" * 64
    h = Harness(tmp_path, principals=http_server.parse_token_specs([key]))
    import ssl

    tls_dir = tmp_path / "tls"
    remote_mcp._prepare_tls(tls_dir)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tls_dir / "server.pem", tls_dir / "server.key")
    h.server.socket = context.wrap_socket(h.server.socket, server_side=True)

    monkeypatch.setattr("os.umask", lambda _: 0)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    home = tmp_path / "client"
    stage = home / "incoming"
    stage.mkdir(parents=True)
    source = remote_mcp.SKILL_PATH.read_bytes()
    (stage / "SKILL.md").write_bytes(source)
    (stage / "ca.pem").write_bytes((tls_dir / "ca.pem").read_bytes())
    (stage / "token").write_text(key)
    catalog = home / "catalog.json"
    catalog.write_bytes(b"prior")

    def setup():
        remote_mcp._install_remote(
            "client",
            "incoming",
            h.server.server_port,
            "model=1",
            hashlib.sha256(source).hexdigest(),
            "stamp",
            *remote_mcp.documentation_payload(),
            model=CATALOG[0]["slug"],
            effort="high",
        )

    try:
        with monkeypatch.context() as patch:
            # An older gateway can immediately refuse a second challenge.
            slot = h.server.state.health_slot
            acquire = slot.acquire
            attempts = []

            def once_busy(*args, **kwargs):
                attempts.append(True)
                return len(attempts) > 1 and acquire(*args, **kwargs)

            patch.setattr(slot, "acquire", once_busy)
            patch.setattr(h.server.state.catalog, "rows", lambda *a, **kw: (rows, "live"))
            with pytest.raises(SystemExit, match="catalog"):
                setup()
        assert catalog.read_bytes() == b"prior" and not (home / "token").exists()
        (stage / "SKILL.md").unlink()
        with pytest.raises(SystemExit, match="transfer"):
            setup()
        (stage / "SKILL.md").write_bytes(source)
        setup()
        assert not stage.exists()
        committed = home / "incoming.installed"
        for remaining in [["token", "SKILL.md"], ["token"], []]:
            committed.mkdir()
            for name in remaining:
                (committed / name).write_text("unused")
            setup()
            assert not committed.exists()
        assert tomllib.loads((home / "config.toml").read_text())["model"] == 1
    finally:
        h.stop()


def test_roster_and_usage_counts():
    def render(tool, data):
        result = dict(structuredContent=data)
        output = watch_codex.render(
            dict(type="item.completed", item=dict(type="mcp_tool_call", tool=tool, result=result))
        )
        assert "private" not in output
        return output

    assert "workers=1 running=1" in render("worker_list", dict(agents=[dict(name="private", status="running")]))
    assert "ready=0 pending=1" in render("worker_wait", dict(ready=[], pending=["private"]))
    assert "worker_tokens=65" in render("worker_result", dict(text="private", usage=dict(total_tokens=65)))
    usage = dict(input_tokens=100, cached_input_tokens=70, output_tokens=20)
    assert "excluding_cached_input=50" in watch_codex.render(dict(type="turn.completed", usage=usage))


def test_startup_lease_contention(tmp_path, monkeypatch):
    from filelock import FileLock

    root = tmp_path / ".dot_bridge"
    root.mkdir()
    monkeypatch.setattr(gateway, "_supervise", lambda *args: 0)
    monkeypatch.setenv("DOT_BRIDGE_MANAGED_INSTANCE", "")
    lease = FileLock(root / "gateway.owner")
    started = threading.Event()

    def start():
        started.set()
        return gateway._child(["--codex-home", str(tmp_path), "--instance", "a" * 32, "--"])

    with ThreadPoolExecutor(1) as pool:
        with lease:
            future = pool.submit(start)
            assert started.wait(2)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)
        assert future.result(timeout=2) == 0


def test_managed_catalog_proof(tmp_path, monkeypatch):
    raw = "a" * 64
    h = Harness(tmp_path, instance="c" * 32, principals=http_server.parse_token_specs([raw]))
    h.bundle.backend.get_wham_models.return_value = {"models": WORKER_CATALOG}
    try:
        root = h.home / ".dot_bridge"
        root.mkdir(exist_ok=True)
        (root / "managed-token.txt").write_text(raw)
        lease = dict(mode="worker", port=h.server.server_port, instance="c" * 32)
        (root / "managed.json").write_text(json.dumps(lease))
        monkeypatch.setattr(gateway, "_active", lambda _: True)
        rows = desktop._gateway_catalog(h.home, h.base + "/v1", False)
        assert rows and rows[0]["slug"] == WORKER_CATALOG[0]["slug"]
        output = acceptance.run_acceptance(h.home, clients="openai", port=h.server.server_port)
        assert output["ok"]
        assert raw not in json.dumps(output)
    finally:
        h.stop()


@pytest.mark.parametrize("strategy", ["fork", "prewarm_orbit"])
def test_acceptance_fork(tmp_path, monkeypatch, strategy):
    def rpc(method, params, **kwargs):
        if method == "initialize":
            return {"protocolVersion": "2025-06-18"}
        if method == "tools/list":
            return {"tools": [{"name": t} for t in mcp_probe._AGENT_TOOLS]}
        args = params["arguments"]
        tool = params["name"]
        if tool == "worker_spawn":
            return {
                "structuredContent": dict(name=args["name"], turn=1, status="running", model="alpha", effort="high")
            }
        if tool == "worker_wait":
            return {"structuredContent": {"ready": [dict(name=args["names"][0], turn=1, status="completed")]}}
        if tool == "worker_close":
            return {"structuredContent": {"status": "closed", "remote_archive": "confirmed"}}
        assert args["turn"] == 1 and tool == "worker_result"
        name = args["name"]
        marker = name.removeprefix("acceptance-")
        marker = f"=== FILE: probe.txt ===\n{marker}\n=== END FILE ==="
        worker = dict(
            route="dot_worker",
            strategy=strategy,
            status="completed",
            model="alpha",
            model_accepted=True,
            effort="high",
            effort_evidence="thread_default",
            billing_basis="forked_dot_thread" if strategy == "fork" else "client_service_label",
        )
        result = dict(
            text=marker,
            name=name,
            turn=1,
            status="completed",
            route="dot_worker",
            fallback=False,
            settings={"confirmed": {name: worker}},
        )
        return dict(content=[{"text": marker}], structuredContent=result)

    monkeypatch.setattr(acceptance, "StdioRpc", lambda *a, **kw: Mock(request=rpc))
    monkeypatch.setattr(acceptance, "ACCEPTANCE_ROOT", tmp_path / "scratch")
    report = acceptance.Report()
    acceptance._mcp(report, tmp_path, live=True, model="alpha", effort="high", timeout=2)
    checks = {c.check: c for c in report.checks}
    assert checks["live_agent_cycle"].ok is (strategy == "fork")
    assert checks["worker_close"].ok


def test_contending_challenge_waits_for_its_slot(server, monkeypatch):
    slot = server.server.state.health_slot
    acquire = slot.acquire
    acquire()
    entered = threading.Event()

    def contend(*args, **kwargs):
        entered.set()
        return acquire(*args, **kwargs)

    monkeypatch.setattr(slot, "acquire", contend)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(httpx.get, server.base + "/healthz", headers={"X-Bridge-Challenge": "a" * 64})
        try:
            assert entered.wait(3)
            time.sleep(0.025)
        finally:
            slot.release()
        response = future.result(3)
    assert response.status_code == 200 and response.json()["proof"]


@pytest.mark.parametrize("status", [429, 503])
def test_verified_socket_retries_one_busy_challenge(server, monkeypatch, status):
    from dot_bridge import gateway_client

    real = gateway_client.http.client.HTTPConnection
    busy = Mock()
    busy.getresponse.return_value.status = status
    attempts = []

    def connection(*args, **kwargs):
        attempts.append(True)
        return busy if len(attempts) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(gateway_client.http.client, "HTTPConnection", connection)
    conn = gateway_client.verified_connection(dict(port=server.server.server_port, instance="a" * 32), TOKEN, 3)
    try:
        assert len(attempts) == 2 and conn.auto_open is False
        busy.close.assert_called_once()
        assert "Authorization" not in busy.request.call_args.kwargs["headers"]
    finally:
        conn.close()
