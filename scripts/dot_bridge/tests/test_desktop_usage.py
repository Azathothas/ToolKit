# SPDX-License-Identifier: 0BSD
"""Real loopback gateway, offline Desktop upstream and scripted worker."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from provider_harness import CATALOG, Harness
from test_cloud_env import harness as cloud_harness
from test_desktop_acceptance import MODEL_LIST, FakeRpc, _run_desktop
from test_worker_plane import done, notif

from dot_bridge import desktop, gateway
from dot_bridge.catalog import ModelCatalog, local_catalog_path, read_local_catalog
from dot_bridge.desktop_proxy import USAGE, upstream_base
from dot_bridge.desktop_usage import CREDIT_PLANS, blocked
from dot_bridge.errors import ValidationError
from dot_bridge.install_mcp import catalog_rows_for_home, update_codex_provider_config

EXHAUSTED = {
    "plan_type": "enterprise_cbp_usage_based",
    "rate_limit_name": "codex",
    "rate_limit_reached_type": {},
    "credits": {"has_credits": False, "unlimited": False, "other": 9},
    "rate_limit": {"allowed": False, "limit_reached": True, "secondary_window": {"used_percent": 100}},
    "spend_control": {"reached": True},
    "additional_rate_limits": [
        {"limit_name": "other", "rate_limit": {"allowed": False}},
        {"limit_name": "Codex", "rate_limit": {"allowed": False}},
    ],
    "unrelated": [1, 2],
}


@pytest.mark.parametrize("plan", CREDIT_PLANS)
def test_credit_plans_and_strict_ui_flags(plan):
    credits = {"has_credits": False, "unlimited": False}
    assert blocked({"plan_type": plan, "credits": credits})
    assert not blocked({"plan_type": plan, "credits": {"has_credits": False}})
    assert not blocked({"plan_type": "plus", "credits": credits})
    assert not blocked({"rate_limit": {"primary_window": {"used_percent": 100}, "allowed": 0}})
    assert blocked({"rate_limit_reached_type": ""})
    assert blocked({"rate_limit": {"allowed": False}})
    assert blocked({"rate_limit": {"limit_reached": True}})
    assert blocked({"spend_control": {"reached": True}})


@pytest.fixture
def relay(tmp_path):
    received = []
    resume = threading.Event()

    class Upstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            received.append((self.path, self.headers))
            if self.path.endswith("/events"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"9\r\ndata: 1\n\n\r\n")
                resume.wait(4)
                self.wfile.write(b"9\r\ndata: 2\n\n\r\n0\r\n\r\n")
                return
            raw = json.dumps(EXHAUSTED).encode()
            self.send_response(503 if self.path.endswith("?fail") else 200)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Test", "retained")
            self.send_header("ETag", "original")
            self.end_headers()
            self.wfile.write(raw)

        def do_PATCH(self):
            received.append((self.path, self.headers))
            if self.headers.get("Transfer-Encoding") == "chunked":
                body = bytearray()
                while size := int(self.rfile.readline(), 16):
                    body.extend(self.rfile.read(size))
                    self.rfile.read(2)
                self.rfile.readline()
            else:
                body = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(202)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "X-Local")
            self.send_header("X-Local", "omit")
            self.send_header("X-Test", "first")
            self.send_header("X-Test", "second")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as upstream:
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        origin = f"127.0.0.1:{upstream.server_port}"
        h = Harness(
            tmp_path, usage_passthrough=True, instance="a" * 32, desktop_upstream=f"http://{origin}/backend-api"
        )
        try:
            (h.home / "models_cache.json").write_text(json.dumps({"models": CATALOG}))
            update_codex_provider_config(h.home, base_url=h.base + "/v1", set_default=True, requires_openai_auth=True)
            record = {
                "instance": "a" * 32,
                "port": h.server.server_port,
                "mode": "worker",
                "settings": {"usage_passthrough": True},
            }
            (h.home / ".dot_bridge" / "managed.json").write_text(json.dumps(record))
            with httpx.Client(base_url=h.base, trust_env=False, timeout=3) as client:
                yield h, client, received, origin, resume
        finally:
            resume.set()
            h.stop()
            upstream.shutdown()


def test_usage_only_and_dot_refusals(relay):
    h, client, received, _, _ = relay
    response = client.get(USAGE + "?q=hidden")
    assert response.headers["X-Test"] == "retained" and "ETag" not in response.headers
    usage = response.json()
    assert received[0][0] == USAGE + "?q=hidden"
    assert not blocked(usage)
    assert usage["credits"]["current_month_usage"] == "0.00" and usage["credits"]["other"] == 9
    assert usage["rate_limit"]["secondary_window"] is None
    assert usage["rate_limit"]["primary_window"]["used_percent"] == 0
    assert usage["additional_rate_limits"][0] == EXHAUSTED["additional_rate_limits"][0]
    assert usage["additional_rate_limits"][1]["rate_limit"]["allowed"]
    assert usage["unrelated"] == [1, 2]
    history = client.get(USAGE + "/plan_limit_history")
    assert history.json() == EXHAUSTED and history.headers["ETag"] == "original"
    assert not blocked(client.get(USAGE + "?fail").json())
    h.server.state.note_generation({"error_code": "dot_worker_limit"})
    assert not blocked(client.get(USAGE).json())
    assert not blocked(client.get(USAGE + "?fail").json())


def test_streamed_upload_headers_and_safe_log(relay):
    h, client, received, origin, _ = relay
    path = "/backend-api/threads/opaque?value=hidden"
    raw = b"abc" * 100000
    for body in (raw, iter([raw[:2], raw[2:]])):
        r = client.patch(path, content=body, headers={"Connection": "X-Local", "X-Local": "omit", "X-Test": "kept"})
        assert r.status_code == 202 and r.content == raw
        assert r.headers.get_list("X-Test") == ["first", "second"] and "X-Local" not in r.headers
        target, headers = received[-1]
        assert target == path and headers["Host"] == origin and headers["X-Test"] == "kept"
        assert "X-Local" not in headers and "Authorization" not in headers
    # The relay writes its access line after the response is sent; allow for a busy machine.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not (h.log_path.is_file() and h.log_path.read_text().count("\n") >= 2):
        time.sleep(0.05)
    log = h.log_path.read_text()
    assert "/backend-api/threads/{id}" in log
    assert all(set(json.loads(line)) == {"method", "path", "status", "wall_ms", "ts"} for line in log.splitlines())
    assert all(json.loads(line)["ts"].endswith("Z") for line in log.splitlines())
    assert all(value not in log for value in ("opaque", "hidden", "kept", "abc"))


def test_empty_app_headers_pass_through_without_substitution(relay):
    _, client, received, _, _ = relay
    names = ("Authorization", "ChatGPT-Account-Id")
    response = client.get(USAGE, headers=dict.fromkeys(names, ""))
    assert response.status_code == 200
    assert all(received[-1][1].get_all(name) == [""] for name in names)


def test_first_event_arrives_before_upstream_finishes(relay):
    _, client, _, _, resume = relay
    with client.stream("GET", "/backend-api/events") as response:
        data = response.iter_bytes()
        assert next(data) == b"data: 1\n\n"
        resume.set()
        assert b"".join(data) == b"data: 2\n\n"


def test_switch_host_origin_and_upgrade_guards(relay):
    h, client, received, _, _ = relay
    assert client.get(USAGE, headers={"Host": "invalid.example"}).status_code == 403
    assert client.get(USAGE, headers={"Origin": "https://example.org"}).status_code == 403
    refused = client.get(USAGE, headers={"Upgrade": "websocket"})
    assert refused.status_code == 502 and refused.json()["error"]["code"] == "unsupported_upgrade"
    assert client.get("/v1/codex/usage").status_code == 401
    desktop.use_backend(h.home, "codex")
    assert client.get(USAGE).status_code == 404
    assert not received
    with pytest.raises(ValidationError):
        upstream_base("http://example.org/backend-api")


def test_managed_defaults_require_signed_in_dots(tmp_path):
    port = 18537
    update_codex_provider_config(
        tmp_path, base_url=f"http://127.0.0.1:{port}/v1", set_default=True, requires_openai_auth=True
    )

    def status(**options):
        return gateway.manage(tmp_path, "status", "worker", port, environ={}, **options)

    assert not status()["usage_passthrough"]
    assert status(usage_passthrough=True)["usage_passthrough"]
    assert not status(usage_passthrough=False)["usage_passthrough"]
    assert not status()["passthrough_healthy"]
    settings, _ = gateway.gateway_settings("worker", port, usage_passthrough=True, expose_max_models=False)
    argv = gateway.serve_argv(settings, tmp_path)
    assert "--usage-passthrough" in argv and "--no-max-models" in argv
    desktop.use_backend(tmp_path, "dots", gateway_fetch=None)
    assert not status(usage_passthrough=True)["usage_passthrough"]
    desktop.use_backend(tmp_path, "codex")
    assert not status(usage_passthrough=True)["usage_passthrough"]


def test_doctor_and_acceptance_use_matching_gateway(relay, tmp_path, monkeypatch):
    from provider_harness import TOKEN

    h, _, received, _, _ = relay
    # Provide the missing lease and key for the real loopback challenge.
    monkeypatch.setattr(gateway, "_active", lambda root: root == h.home / ".dot_bridge")
    monkeypatch.setattr(gateway, "_reusable_token", lambda _: TOKEN)
    section, issues, notes = desktop.doctor_section(h.home, {"allowed": False})
    assert not issues and notes and section["send"]["send_enabled"]
    assert not gateway.passthrough_health(h.server.server_port, "b" * 32)["healthy"]
    rpc = FakeRpc({"initialize": {}, "model/list": MODEL_LIST, "account/read": {"account": {}}})
    checks = _run_desktop(monkeypatch, tmp_path, h.home, rpc)
    assert checks["usage_passthrough"].ok and checks["send_enabled"].ok
    assert received[-1][0] == USAGE
    assert all(name != "account/rateLimits/read" for name, _ in rpc.sent)
    h.server.state.note_generation({"error_code": "dot_worker_limit"})
    section, issues, _ = desktop.doctor_section(h.home, {"allowed": False})
    assert section["send"]["send_enabled"]
    assert _run_desktop(monkeypatch, tmp_path, h.home, rpc)["send_enabled"].ok


ROW = dict(
    CATALOG[0],
    display_name="Example",
    supported_reasoning_levels=[{"effort": "low"}, {"effort": "max", "description": "full"}],
)


def test_max_entry_file_route_cache_and_switch(tmp_path):
    h = Harness(tmp_path, expose_cloud_models=True)
    try:
        h.bundle.backend.get_wham_models.return_value = {"models": [ROW, CATALOG[1]]}
        update_codex_provider_config(h.home, set_default=True, catalog_models=[ROW])
        models = h.get("/v1/codex/models").json()["models"]
        assert read_local_catalog(local_catalog_path(h.home)) == models
        alias = models[2]
        assert alias == dict(
            models[0],
            slug=ROW["slug"] + "-max",
            dot_bridge_alias=True,
            display_name="Example Max",
            default_reasoning_level="max",
            supported_reasoning_levels=ROW["supported_reasoning_levels"][1:],
        )
        assert models[-1]["slug"] == ROW["slug"] + "-max-cloud"
        assert len(models) == 6
        (h.home / "models_cache.json").write_text(json.dumps({"models": models}))
        settings = {"expose_cloud_models": True, "expose_max_models": False}
        (h.home / ".dot_bridge" / "managed.json").write_text(json.dumps({"settings": settings}))
        assert len(catalog_rows_for_home(h.home)) == 4
        assert ModelCatalog.validate_any([[ROW]], alias["slug"], "low") == ROW
        with pytest.raises(ValidationError):
            ModelCatalog.validate_any([[ROW]], ROW["slug"] + "@high", None)
    finally:
        h.stop()


def test_startup_rebuilds_installed_aliases_even_when_offline(tmp_path):
    h = Harness(tmp_path, expose_max_models=False)
    try:
        (h.home / "models_cache.json").write_text(json.dumps({"models": [ROW]}))
        update_codex_provider_config(h.home, set_default=True)
        path = local_catalog_path(h.home)
        assert read_local_catalog(path)[1]["slug"] == ROW["slug"] + "-max"
        h.bundle.backend.get_wham_models.return_value = {}
        thread = h.server.prime_local_catalog()
        assert len(read_local_catalog(path)) == 1
        thread.join(5)
        assert not thread.is_alive()
        assert read_local_catalog(path) == h.get("/v1/codex/models").json()["models"]
    finally:
        h.stop()


@pytest.mark.parametrize(("path", "effort"), [("/v1/responses", "max"), ("/v1/chat/completions", "low")])
def test_alias_reaches_worker_and_confirmed_log(tmp_path, path, effort):
    h = Harness(tmp_path, expose_max_models=False)
    try:
        h.bundle.backend.get_wham_models.return_value = {"models": [ROW]}
        assert len(h.get("/v1/codex/models").json()["models"]) == 1
        h.asb.script = lambda thread, turn, text: [
            notif(
                "rawResponseItemCompleted",
                threadId=thread,
                turnId=turn,
                item={"configurationUpdate": {"reasoning": {"effort": effort}}},
            ),
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="ok"),
            done(thread, turn),
        ]
        body = (
            {"input": "hello"} if path.endswith("responses") else {"messages": [{"role": "user", "content": "hello"}]}
        )
        body.update(model=ROW["slug"] + "@" + effort, reasoning_effort="medium")
        assert h.post(path, body).status_code == 200
        assert h.asb.added[-1]["model"] == ROW["slug"] and h.asb.added[-1]["effort"] == effort
        row = h.log(1)[0]
        assert row["model"] == ROW["slug"] and row["confirmed_effort"] == row["effort"] == effort
    finally:
        h.stop()


@pytest.mark.parametrize("suffix", ["@low@cloud", "@cloud@low"])
def test_effort_cloud_orders(tmp_path, suffix):
    h = cloud_harness(tmp_path, expose_cloud_models=True)
    try:
        r = h.post("/v1/responses", {"model": ROW["slug"] + suffix, "input": "hi"})
        assert r.status_code == 200 and r.headers["x-dot-bridge-environment"] == "managed"
        assert h.asb.added[-1]["model"] == ROW["slug"] and h.asb.added[-1]["effort"] == "low"
    finally:
        h.stop()
