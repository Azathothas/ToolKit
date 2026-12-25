# SPDX-License-Identifier: 0BSD
"""wire.json: validated, versioned overrides of backend wire names, honoured by every table."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from test_worker_plane import FakeAsb, notif

from dot_bridge import asb as asb_mod
from dot_bridge import wire
from dot_bridge.asb import RPC_METHODS, AsbClient, AsbTurnDriver
from dot_bridge.backend import BACKEND_PATHS, ROOM_HEADERS, DotsBackendClient
from dot_bridge.ws import canonical_event, parse_ws_frame


@pytest.fixture
def wire_file(tmp_path, monkeypatch):
    path = tmp_path / "wire.json"
    monkeypatch.setenv(wire.ENV_WIRE_FILE, str(path))

    def write(doc: Any) -> wire.Wire:
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
        return wire.reload()

    yield write
    monkeypatch.delenv(wire.ENV_WIRE_FILE)
    wire.reload()


def test_without_a_file_the_measured_defaults_are_active(wire_file):
    active = wire.reload()
    assert active.error is None and active.overrides == ()
    assert RPC_METHODS["FORK"] == "/oaiproto.codex_app_server_backend.ThreadService/Fork"
    assert BACKEND_PATHS["models"] == "/wham/models"


def test_a_valid_override_is_applied_and_listed(wire_file):
    active = wire_file(
        {
            "version": 1,
            "asb": {
                "methods": {"FORK": "ThreadService/ForkThread"},
                "notifications": {"turnFinished": "turn_completed"},
            },
            "backend": {"paths": {"models": "/wham/v2/models"}},
            "limits": {"extra_efforts": ["turbo"]},
        }
    )
    assert active.error is None
    assert active.overrides == (
        "asb.methods.FORK",
        "asb.notifications.turnFinished",
        "backend.paths.models",
        "limits.extra_efforts",
    )
    assert RPC_METHODS["FORK"].endswith("ThreadService/ForkThread")
    assert RPC_METHODS["RESUME"].endswith("ThreadService/Resume"), "untouched entries keep their default"
    assert "turbo" in asb_mod.known_efforts()
    assert active.describe()["active"] is True


@pytest.mark.parametrize(
    ("doc", "needle"),
    [
        ({"version": 1, "asb": {"methodz": {}}}, "asb.methodz: unknown key"),
        ({"version": 1, "asbb": {}}, "asbb: unknown section"),
        ({"version": 1, "asb": {"methods": {"NEW_RPC": "X/Y"}}}, "asb.methods.NEW_RPC: unknown key"),
        ({"asb": {"originator": "x"}}, "version: expected 1"),
        ({"version": 1, "asb": {"base_url": "https://evil.example/grpc"}}, "asb.base_url"),
        ({"version": 1, "backend": {"base_url": "http://chatgpt.com/backend-api"}}, "backend.base_url"),
        ({"version": 1, "backend": {"paths": {"dot_threads": "/tbo/threads"}}}, "placeholders"),
        ({"version": 1, "asb": {"notifications": {"x": "run_shell"}}}, "expected one of"),
        ({"version": 1, "asb": {"headers": {"originator": "bad header"}}}, "HTTP header"),
        ("{not json", "unreadable or not JSON"),
    ],
)
def test_a_bad_file_is_refused_whole_and_loudly(wire_file, caplog, doc, needle):
    merged = json.loads(json.dumps(doc)) if isinstance(doc, dict) else doc
    if isinstance(merged, dict):
        # One valid entry rides along: a refused file must not apply it either.
        section = merged.setdefault("asb", {})
        if isinstance(section, dict):
            section.setdefault("originator", "Changed")
    with caplog.at_level(logging.WARNING, logger="dot_bridge.wire"):
        active = wire_file(merged)
    assert active.error and needle in active.error
    assert active.overrides == (), "a refused file applies nothing, not even its valid entries"
    assert wire.value("asb.originator") == "Codex Desktop"
    assert any("REFUSED" in r.message for r in caplog.records)


def test_every_spec_has_a_reader():
    # A setting no code reads would mislead whoever sets it: each key must be referenced somewhere.
    src = Path(wire.__file__).parent
    text = "\n".join(p.read_text(encoding="utf-8") for p in src.glob("*.py") if p.name != "wire.py")
    views = {
        "asb.methods": "RPC_METHODS",
        "asb.method_prefix": "RPC_METHODS",
        "asb.notifications": "NOTIFICATION_HANDLERS",
        "asb.ignored_notifications": "IGNORED_NOTIFICATIONS",
        "asb.server_requests": "SERVER_REQUEST_HANDLERS",
        "asb.unsupported_server_requests": "UNSUPPORTED_SERVER_REQUESTS",
        "asb.admission_outcomes": "ADMISSION_OUTCOMES",
        "asb.turn_statuses": '"asb.turn_statuses"',
    }
    for key in wire.spec_keys():
        assert f'"{key}"' in text or views.get(key, "\0") in text, key


def test_asb_client_sends_overridden_method_header_and_enum(wire_file, tmp_path):
    wire_file(
        {
            "version": 1,
            "asb": {
                "method_prefix": "/oaiproto.codex_v2.",
                "methods": {"PREWARM": "ThreadService/Warm"},
                "headers": {"originator": "x-originator"},
                "enums": {"SANDBOX_MODE_READ_ONLY": "SANDBOX_READ_ONLY"},
            },
        }
    )
    seen: list[tuple[dict[str, Any], httpx.Headers]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((json.loads(request.content), request.headers))
        return httpx.Response(200, json={"thread": {"id": "t"}})

    creds = SimpleNamespace(
        access_token="tok", account_id="acct", claims=SimpleNamespace(chatgpt_account_is_fedramp=False)
    )
    auth = Mock()
    auth.read.return_value = creds
    client = AsbClient(auth, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    client.prewarm(model="m")
    body, headers = seen[0]
    assert body["method"] == "/oaiproto.codex_v2.ThreadService/Warm"
    assert body["request"]["sandbox"] == "SANDBOX_READ_ONLY"
    assert headers["x-originator"] == "Codex Desktop" and "originator" not in headers


def test_backend_reads_paths_and_room_headers_through_the_wire(wire_file, tmp_path):
    wire_file({"version": 1, "backend": {"paths": {"usage": "/wham/usage2"}}})
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    creds = SimpleNamespace(access_token="tok", account_id="acct")
    auth = Mock()
    auth.read.return_value = creds
    backend = DotsBackendClient(auth, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    backend.get_usage()
    assert seen == ["/backend-api/wham/usage2"]
    assert ROOM_HEADERS["expected_account"] == "X-OpenAI-Expected-Account-Id"


def test_driver_honours_notification_and_admission_aliases(wire_file):
    wire_file(
        {
            "version": 1,
            "asb": {
                "notifications": {"agentDelta": "text_delta"},
                "admission_outcomes": {"ADMISSION_OK": "started"},
            },
        }
    )
    asb = FakeAsb()
    original = asb.add_user_message
    asb.add_user_message = lambda tid, text, **kw: {**original(tid, text, **kw), "admissionOutcome": "ADMISSION_OK"}
    asb.script = lambda thread, turn, text: [
        notif("agentDelta", threadId=thread, turnId=turn, delta="renamed"),
        notif("turnCompleted", threadId=thread, turn={"id": turn, "status": "TURN_STATUS_COMPLETED"}),
    ]
    driver = AsbTurnDriver(asb, "t")
    driver.start("x", model="m", effort=None)
    assert driver.wait(5) == asb_mod.TURN_COMPLETED
    assert driver.text == "renamed"


def test_ws_event_alias_maps_a_renamed_event(wire_file):
    wire_file({"version": 1, "ws": {"event_aliases": {"calpico-message-added": "calpico-message-add"}}})
    assert canonical_event("calpico-message-added") == "calpico-message-add"
    frame = {"topic_id": "calpico-chatgpt-messaging", "payload": {"type": "calpico-message-added", "room_id": "r"}}
    ev = parse_ws_frame(json.dumps(frame))
    assert ev is not None and ev.event_type == "calpico-message-add"


def test_bound_home_is_used_when_no_explicit_file(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    (home / ".dot_bridge").mkdir(parents=True)
    (home / ".dot_bridge" / "wire.json").write_text(
        json.dumps({"version": 1, "asb": {"originator": "Probe"}}), encoding="utf-8"
    )
    wire.bind_home(home)
    assert wire.reload().value("asb.originator") == "Probe"


def test_doctor_reports_active_overrides_and_refusals(tmp_path, capsys):
    from dot_bridge.cli import main

    home = tmp_path / "codex"
    (home / ".dot_bridge").mkdir(parents=True)
    target = home / ".dot_bridge" / "wire.json"
    target.write_text(json.dumps({"version": 1, "asb": {"originator": "Probe"}}), encoding="utf-8")
    main(["--codex-home", str(home), "doctor", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert data["wire"]["overrides"] == ["asb.originator"]
    assert any("wire.json overrides active: asb.originator" in a for a in data["advisories"])
    target.write_text("{broken", encoding="utf-8")
    main(["--codex-home", str(home), "doctor", "--json"])
    data = json.loads(capsys.readouterr().out)
    assert "unreadable" in data["wire"]["error"]
    assert any(issue.startswith("wire.json refused") for issue in data["issues"])
