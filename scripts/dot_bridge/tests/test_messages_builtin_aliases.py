# SPDX-License-Identifier: 0BSD
import json

import pytest
from provider_harness import CATALOG, Harness
from test_fix34_h3b import invoke, services as services
from test_fix_f import server, tool
from test_qa_blind_fixes import make_bundle, write_catalog
from test_worker_plane import FakeAsb
from test_fix22_g4 import BODY, COUNT, MESSAGES, VERSION

from dot_bridge.model_health import worker_catalog


@pytest.fixture
def gateway(tmp_path):
    server = Harness(tmp_path, default_model=CATALOG[0]["slug"])
    try:
        yield server
    finally:
        server.stop()


def configure(server, data):
    path = server.home / ".dot_bridge" / "model-aliases.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8-sig")


@pytest.mark.parametrize("family,index,effort", [("haiku", 1, "low"), ("opus", 0, "high"), ("sonnet", 0, None)])
def test_fresh_messages(gateway, family, index, effort):
    name = f"claude-{family}-4-5"
    response = gateway.post(MESSAGES, dict(BODY, model=name), VERSION)
    assert response.status_code == 200, response.text
    target = CATALOG[index]["slug"]
    assert response.headers["x-dot-bridge-model-alias"] == f"{name}->{target}"
    assert gateway.asb.added[-1]["model"] == target
    if effort:
        assert gateway.asb.added[-1]["effort"] == effort
    assert gateway.post("/v1/responses", dict(model=name, input="hello")).status_code == 400


def test_discovery_and_disable(gateway):
    pattern = "claude-haiku*"
    model = CATALOG[1]["slug"]
    for patterns in (
        gateway.get("/v1/models").json().get("alias_patterns", {}),
        worker_catalog(gateway.home, CATALOG, default=CATALOG[0]["slug"])[1],
    ):
        rule = patterns[pattern]
        assert rule["source"] == "builtin" and rule["dot_bridge_alias"]
        assert rule["model"] == rule["alias_of"] == model
        assert rule["effort"] == "low" and rule["wire"] == "messages"
    configure(gateway, {"builtin": False, "custom": model})
    assert pattern not in gateway.get("/v1/models").json().get("alias_patterns", {})
    assert gateway.post(COUNT, dict(BODY, model="claude-haiku-4-5"), VERSION).status_code == 400
    assert gateway.post(COUNT, dict(BODY, model="custom"), VERSION).status_code == 200


def test_user_alias_precedence(gateway):
    main = CATALOG[0]["slug"]
    configure(gateway, {"claude-*": main})
    response = gateway.post(COUNT, dict(BODY, model="claude-haiku-4-5"), VERSION)
    assert response.headers["x-dot-bridge-model-alias"].endswith("->" + main)
    configure(gateway, {"claude-haiku": main})
    assert (
        gateway.post(COUNT, dict(BODY, model="claude-haiku"), VERSION)
        .headers["x-dot-bridge-model-alias"]
        .endswith("->" + main)
    )
    assert (
        gateway.post(COUNT, dict(BODY, model="claude-haiku-4-5"), VERSION)
        .headers["x-dot-bridge-model-alias"]
        .endswith("->" + CATALOG[1]["slug"])
    )


def test_no_distinct_fast_model(gateway):
    gateway.bundle.backend.get_wham_models.return_value = {"models": CATALOG[:1]}
    patterns = gateway.get("/v1/models").json().get("alias_patterns", {})
    assert "claude-opus*" in patterns and "claude-haiku*" not in patterns
    assert gateway.post(COUNT, dict(BODY, model="claude-haiku-4-5"), VERSION).status_code == 400


def test_cli_and_mcp_discovery(tmp_path, services, capsys):
    services[0].get_wham_models.return_value = {"models": CATALOG}
    services[1].list_models.return_value = {}
    code, view = invoke(tmp_path, capsys, "models")
    assert code == 0
    rules = view["alias_patterns"]
    assert rules["claude-haiku*"]["model"] == CATALOG[1]["slug"]
    write_catalog(tmp_path / "home", CATALOG)
    capabilities = tool(server(tmp_path, make_bundle(FakeAsb())), "capabilities")["structuredContent"]
    assert capabilities["alias_patterns"] == {
        name: {k: rule[k] for k in ("model", "effort") if rule[k]} for name, rule in rules.items()
    }


def test_version_first_and_malformed_config(gateway):
    name = "claude-3-5-haiku-20241022"
    response = gateway.post(COUNT, dict(BODY, model=name), VERSION)
    assert response.status_code == 200 and response.headers["x-dot-bridge-model-alias"].endswith(
        "->" + CATALOG[1]["slug"]
    )
    configure(gateway, {"builtin": False, "broken": 1})
    assert gateway.post(COUNT, dict(BODY, model=name), VERSION).status_code == 400
    assert gateway.post(COUNT, BODY, VERSION).status_code == 200


def test_native_model_keeps_its_name(gateway):
    name = "claude-sonnet-native"
    gateway.bundle.backend.get_wham_models.return_value = {"models": [*CATALOG, dict(CATALOG[0], slug=name)]}
    response = gateway.post(COUNT, dict(BODY, model=name), VERSION)
    assert response.status_code == 200 and "x-dot-bridge-model-alias" not in response.headers


@pytest.mark.parametrize("stream", [False, True])
def test_answer_names_counted_target(gateway, stream):
    from provider_harness import sse_events

    name = "claude-haiku-4-5"
    body = dict(BODY, model=name)
    target = CATALOG[1]["slug"]
    count = gateway.post(COUNT, body, VERSION)
    assert count.status_code == 200 and count.headers["x-dot-bridge-model-alias"] == f"{name}->{target}"
    assert count.headers["x-dot-bridge-effective-model"] == target
    assert not gateway.asb.added
    reply = gateway.post(MESSAGES, dict(body, stream=stream), VERSION)
    assert reply.status_code == 200
    message = (
        next(e["message"] for e in sse_events(reply.text) if e["type"] == "message_start") if stream else reply.json()
    )
    assert message["model"] == gateway.asb.added[-1]["model"] == target


@pytest.mark.parametrize("live,cache", [(CATALOG[:1], CATALOG), ([], CATALOG), ([], [])])
def test_builtin_needs_a_target_in_the_live_catalog(gateway, live, cache):
    gateway.bundle.backend.get_wham_models.return_value = {"models": live}
    write_catalog(gateway.home, cache)
    for path in (COUNT, MESSAGES):
        reply = gateway.post(path, dict(BODY, model="claude-haiku-4-5"), VERSION)
        assert reply.status_code == 400, (reply.headers.get("x-dot-bridge-model-alias"), reply.text)
        assert "claude-haiku-4-5" in reply.json()["error"]["message"]
        assert not gateway.asb.added


@pytest.mark.parametrize("path", ["/v1/models", COUNT, MESSAGES])
def test_builtin_skips_a_recorded_refusal(gateway, path):
    from conftest import write_auth_json

    from dot_bridge import dot_limits, model_health

    main, alternate = (row["slug"] for row in CATALOG)
    write_auth_json(gateway.home)
    model_health.observe(gateway.home, dot_limits.scope(gateway.home), main, accepted=False)
    if path == "/v1/models":
        patterns = gateway.get(path).json()["alias_patterns"]
        assert patterns["claude-sonnet*"]["model"] == alternate
        assert "claude-haiku*" not in patterns
    else:
        reply = gateway.post(path, dict(BODY, model="claude-sonnet-4"), VERSION)
        assert reply.status_code == 200 and reply.headers["x-dot-bridge-model-alias"].endswith("->" + alternate)
        if path == MESSAGES:
            assert gateway.asb.added[-1]["model"] == alternate


@pytest.mark.parametrize("family", ["opus", "haiku"])
def test_pinned_family_effort_requires_catalog_evidence(gateway, family):
    catalog = [{**row, "supported_reasoning_levels": []} for row in CATALOG]
    gateway.bundle.backend.get_wham_models.return_value = {"models": catalog}
    patterns = gateway.get("/v1/models").json()["alias_patterns"]
    assert "claude-sonnet*" in patterns
    assert f"claude-{family}*" not in patterns
    for path in (COUNT, MESSAGES):
        reply = gateway.post(path, dict(BODY, model=f"claude-{family}-4"), VERSION)
        assert reply.status_code == 400
    assert not gateway.asb.added


def test_existing_preset_keeps_exact_family_override(gateway):
    gateway.config["claude_aliases"] = "recommended"
    gateway.restart()
    configure(gateway, {"claude-haiku": CATALOG[0]["slug"]})
    rules = gateway.get("/v1/models").json()["alias_patterns"]
    assert "claude-haiku*" not in rules
    reply = gateway.post("/v1/responses", {"model": "claude-haiku-4", "input": "hello"})
    assert reply.status_code == 400 and not gateway.asb.added
    exact = gateway.post(COUNT, dict(BODY, model="claude-haiku"), VERSION)
    assert exact.headers["x-dot-bridge-model-alias"].endswith("->" + CATALOG[0]["slug"])


@pytest.mark.parametrize("stream", [False, True])
def test_messages_names_upstream_reroute(gateway, stream):
    from provider_harness import sse_events
    from test_model_return import service

    target = CATALOG[1]["slug"]
    service(gateway.asb, target)
    response = gateway.post(MESSAGES, dict(BODY, model="claude-sonnet-4", stream=stream), VERSION)
    assert response.status_code == 200
    assert gateway.asb.added[-1]["model"] != target
    message = (
        next(e["message"] for e in sse_events(response.text) if e["type"] == "message_start")
        if stream
        else response.json()
    )
    assert message["model"] == target


def test_family_tracks_account_change_in_the_same_profile(gateway):
    from conftest import write_auth_json

    body = dict(BODY, model="claude-haiku-4")
    write_auth_json(gateway.home, account_id="first")
    gateway.bundle.backend.auth.read.return_value.account_id = "first"
    assert gateway.post(COUNT, body, VERSION).status_code == 200

    write_auth_json(gateway.home, account_id="second")
    gateway.bundle.backend.auth.read.return_value.account_id = "second"
    gateway.bundle.backend.get_wham_models.return_value = {"models": CATALOG[:1]}
    assert "claude-haiku*" not in gateway.get("/v1/models").json()["alias_patterns"]
    assert gateway.post(COUNT, body, VERSION).status_code == 400
    assert gateway.post(MESSAGES, body, VERSION).status_code == 400 and not gateway.asb.added


def test_account_change_during_catalog_fetch_discards_result(gateway):
    from conftest import write_auth_json
    from dot_bridge.catalog import ModelCatalog
    from dot_bridge.errors import BridgeError

    catalog = ModelCatalog()
    backend = gateway.bundle.backend
    write_auth_json(gateway.home, account_id="first")

    def switch(**kwargs):
        write_auth_json(gateway.home, account_id="second")
        return {"models": CATALOG}

    backend.get_wham_models.side_effect = switch
    with pytest.raises(BridgeError) as exc:
        catalog.rows(backend, gateway.home, None)
    assert exc.value.code == "catalog_busy"
    assert not catalog.live_rows(gateway.home)


def test_family_refreshes_after_catalog_expiry(gateway):
    from test_runtime_hardening import FakeClock

    clock = FakeClock()
    catalog = gateway.server.state.catalog
    catalog.clock = clock
    body = dict(BODY, model="claude-sonnet-4")
    assert gateway.post(COUNT, body, VERSION).status_code == 200
    clock.t += catalog.ttl_s + 1
    gateway.bundle.backend.get_wham_models.return_value = {"models": CATALOG[1:]}
    reply = gateway.post(COUNT, body, VERSION)
    assert reply.status_code == 200
    assert reply.headers["x-dot-bridge-model-alias"].endswith("->" + CATALOG[1]["slug"])


def test_models_lists_catalog_with_unreadable_desktop_settings(tmp_path, services, capsys):
    services[0].get_wham_models.return_value = {"models": CATALOG}
    services[1].list_models.return_value = {}
    (tmp_path / "config.toml").write_text("model = [", encoding="utf-8")
    code, result = invoke(tmp_path, capsys, "models")
    assert code == 0 and result["status"] == "complete"
    assert result["alias_patterns"]["claude-sonnet*"]["model"] in {row["slug"] for row in CATALOG}


def test_native_model_keeps_its_picker_suffix(gateway):
    name = "claude-haiku-native"
    native = dict(CATALOG[0], slug=name, supported_reasoning_levels=[{"effort": "max"}])
    gateway.bundle.backend.get_wham_models.return_value = {"models": [*CATALOG, native]}
    body = dict(BODY, model=name + "-max")
    count = gateway.post(COUNT, body, VERSION)
    assert count.status_code == 200 and "x-dot-bridge-model-alias" not in count.headers
    reply = gateway.post(MESSAGES, body, VERSION)
    assert reply.status_code == 200
    assert gateway.asb.added[-1]["model"] == name and gateway.asb.added[-1]["effort"] == "max"


def test_preset_help_names_client_settings_and_http_apis():
    from dot_bridge import doc_spec, reference

    commands = doc_spec.commands()
    use = commands["use"].parser._option_string_actions["--claude-aliases"].help
    serve = commands["serve"].parser._option_string_actions["--claude-aliases"].help
    assert "client settings" in use and "gateway routes" not in use
    assert all(api in serve for api in ("Messages", "Responses", "Chat Completions"))
    assert "x-dot-bridge-effective-model" in reference.CLAUDE_GUIDE
