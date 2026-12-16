"""Tests for message normalization (all 3 shapes) and Plane 1 backend client.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from conftest import write_auth_json

from dot_bridge.auth import AuthManager
from dot_bridge.backend import DotsBackendClient
from dot_bridge.errors import BackendError, ValidationError
from dot_bridge.messages import normalize_message, visible_messages


def test_normalize_all_three_message_shapes_and_filter_message_error() -> None:
    names = {"u-me": "me", "u-dot": "Intern"}
    page = {
        "items": [
            {
                "id": "m-user",
                "created_at": "2026-01-01T00:00:00Z",
                "role": "user",
                "account_user_id": "u-me",
                "content": {
                    "text": "Check the report",
                    "attachments": [{"type": "file", "file_id": "f-1", "name": "report.txt"}],
                },
                "reactions": [{"reaction": "thumbs_up", "count": 1}],
                "reply_to": {"message_id": "m-0"},
            },
            {
                "id": "m-asst",
                "created_at": "2026-01-01T00:00:05Z",
                "role": "assistant",
                "account_user_id": "u-dot",
                "raw_messages": [
                    {"author": {"role": "tool"}, "content": {"content_type": "text", "text": "hidden tool output"}},
                    {"author": {"role": "assistant"}, "content": {"content_type": "thoughts", "text": "internal"}},
                    {
                        "author": {"role": "assistant"},
                        "content": {"content_type": "text", "parts": ["All checks passed."]},
                    },
                ],
                "attachments": [
                    {"type": "thread", "thread_id": "thr-42"},
                    {"type": "file", "file_id": "f-out", "name": "summary.md"},
                ],
                "elicitation": {"id": "el-1", "kind": "approval", "status": "pending"},
            },
            {
                "id": "m-sys-err",
                "created_at": "2026-01-01T00:00:06Z",
                "role": "system",
                "content": {"type": "message_error", "text": "transient"},
            },
            {
                "id": "m-sys-ok",
                "created_at": "2026-01-01T00:00:07Z",
                "role": "system",
                "content": {"type": "notice", "text": "Device connected"},
            },
            {
                "id": "m-deleted",
                "created_at": "2026-01-01T00:00:08Z",
                "role": "user",
                "deleted_at": "2026-01-01T00:01:00Z",
                "content": {"text": "removed"},
            },
        ]
    }
    vis = visible_messages(page)
    assert [m["id"] for m in vis] == ["m-user", "m-asst", "m-sys-ok"]

    n_user = normalize_message(vis[0], names, dot_name="Intern")
    assert n_user["from"] == "me"
    assert n_user["text"] == "Check the report"
    assert n_user["files"][0]["file_id"] == "f-1"
    assert n_user["reactions"][0]["reaction"] == "thumbs_up"
    assert n_user["reply_to"]["message_id"] == "m-0"

    n_asst = normalize_message(vis[1], names, dot_name="Intern")
    assert n_asst["from"] == "Intern"
    assert n_asst["text"] == "All checks passed."
    assert n_asst["codex_threads"] == ["thr-42"]
    assert n_asst["files"][0]["file_id"] == "f-out"
    assert n_asst["elicitation"]["id"] == "el-1"

    n_sys = normalize_message(vis[2], names, dot_name="Intern")
    assert n_sys["role"] == "system"
    assert n_sys["text"] == "Device connected"
    assert n_sys["system_type"] == "notice"


def test_backend_retries_on_429_with_retry_after_and_caches_dots(tmp_path: Path) -> None:
    home = tmp_path / "codex"
    write_auth_json(home, account_id="acct-1")
    tbo_hits = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tbo_hits
        if request.url.path == "/backend-api/tbo":
            tbo_hits += 1
            if tbo_hits == 1:
                return httpx.Response(429, headers={"Retry-After": "2"}, text="rate limited")
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": "dot-1", "display_name": "Intern", "is_primary": True, "messaging_room_id": "room-1"},
                        {"id": "dot-del", "display_name": "Old", "status": "deleting"},
                    ],
                    "cursor": None,
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    backend = DotsBackendClient(
        AuthManager(home),
        base_url="https://chatgpt.example.com/backend-api",
        http_client=client,
        sleep_fn=sleeps.append,
    )
    dots = backend.list_dots()
    assert len(dots) == 1
    assert dots[0]["display_name"] == "Intern"
    assert sleeps == [2.0]
    assert tbo_hits == 2

    # Second call uses TTL cache (no new HTTP hit).
    dots_cached = backend.list_dots()
    assert len(dots_cached) == 1
    assert tbo_hits == 2
    client.close()


@pytest.fixture
def computer_inventory():
    # Recorded list shape from the attach experiment, with synthetic identifiers.
    return {
        "dot": "Intern",
        "dot_id": "dot-1",
        "thread_id": "thread-current",
        "next_cursor": None,
        "computers": [
            {
                "environment_id": "env-1",
                "computer_type": "app_connection",
                "kind": "user",
                "status": "connected",
                "is_attached": False,
                "can_connect": True,
                "can_use_for_tasks": False,
                "selected_capability_roots": [],
            }
        ],
    }


def test_backend_full_messaging_files_elicitations_and_orchestration(tmp_path: Path, computer_inventory) -> None:
    home = tmp_path / "codex"
    write_auth_json(home, account_id="acct-1")
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        if path == "/backend-api/tbo":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"id": "dot-1", "display_name": "Intern", "is_primary": True, "messaging_room_id": "room-1"},
                        {"id": "dot-shared", "display_name": "TeamDot", "scope": "shared"},
                    ]
                },
            )
        if path == "/backend-api/messaging/dots/dot-shared/dm":
            return httpx.Response(200, json={"id": "room-shared"})
        if path == "/backend-api/messaging/rooms/room-1":
            return httpx.Response(
                200,
                json={
                    "id": "room-1",
                    "members": [{"account_user_id": "u-dot", "aeon_id": "ae-1"}, {"account_user_id": "u-me"}],
                },
            )
        if path == "/backend-api/messaging/rooms/room-1/messages" and request.method == "POST":
            body = json.loads(request.content.decode())
            assert body["idempotency_token"] == "idem-1"
            assert "timezone_offset_min" in body
            return httpx.Response(200, json={"id": "msg-sent", "created_at": "2026-01-01T00:00:00Z"})
        if path == "/backend-api/messaging/rooms/room-1/read":
            return httpx.Response(200, json={"ok": True})
        if path == "/backend-api/messaging/rooms/room-1/messages/msg-1/reactions":
            return httpx.Response(200, json={"ok": True})
        if path == "/backend-api/messaging/rooms/room-1/files/uploads":
            return httpx.Response(200, json={"upload_id": "up-1"})
        if path == "/backend-api/messaging/rooms/room-1/files/uploads/up-1/complete":
            return httpx.Response(200, json={"file_id": "file-99"})
        if path == "/backend-api/messaging/rooms/room-1/files/file-99":
            return httpx.Response(200, content=b"hello-dot-file", headers={"Content-Type": "text/plain"})
        if path == "/backend-api/messaging/rooms/room-1/messages/msg-1/elicitation":
            return httpx.Response(200, json={"status": "pending", "kind": "approval"})
        if path == "/backend-api/messaging/rooms/room-1/messages/msg-1/elicitation/response":
            return httpx.Response(200, json={"accepted": True})
        if path == "/backend-api/tbo/dot-1/threads":
            return httpx.Response(200, json={"items": [{"id": "thr-1"}]})
        if path == "/backend-api/tbo/start_dot_thread/dot-1":
            return httpx.Response(200, json={"thread_id": "thr-new"})
        if path == "/backend-api/tbo/dot-1/computers":
            assert request.method == "GET"
            assert request.url.params["include_shareable_computers"] == "true"
            return httpx.Response(200, json=computer_inventory)
        if path == "/backend-api/tbo/dot-1/computers/env-1/connect":
            assert request.method == "POST"
            assert dict(request.url.params) == {"expected_thread_id": "thread-current"}
            assert json.loads(request.content) == {}
            return httpx.Response(204)
        if path == "/backend-api/tbo/dot-1/environment/status":
            return httpx.Response(200, json={"status": "running"})
        if path == "/backend-api/tbo/dot-1/environment/wake":
            return httpx.Response(200, json={"waking": True})
        if path == "/backend-api/tbo/dot-1/runtime/pause":
            return httpx.Response(200, json={"paused": True})
        if path == "/backend-api/tbo/dot-1/automations":
            return httpx.Response(200, json={"items": [{"id": "auto-1"}]})
        if path == "/backend-api/tbo/dot-1/automations/set_status":
            return httpx.Response(200, json={"updated": True})
        if path == "/backend-api/tbo/dot-1/activity/topics":
            return httpx.Response(200, json={"items": [{"id": "top-1"}]})
        if path == "/backend-api/tbo/dot-1/activity/topics/top-1/items":
            return httpx.Response(200, json={"items": [{"id": "act-1"}]})
        if path == "/backend-api/ps/plugins/installed":
            return httpx.Response(200, json={"plugins": [{"name": "plug-1"}], "pagination": {"next_page_token": None}})
        if path == "/backend-api/wham/usage":
            return httpx.Response(200, json={"plan_type": "plus", "rate_limit": {"allowed": True}})
        return httpx.Response(404, text=f"unhandled {path}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    backend = DotsBackendClient(
        AuthManager(home), base_url="https://chatgpt.example.com/backend-api", http_client=client
    )

    # Shared Dot DM lookup.
    _, shared_room = backend.resolve_dot("TeamDot")
    assert shared_room == "room-shared"

    sent = backend.send_message("hello", idempotency_token="idem-1")
    assert sent["message_id"] == "msg-sent"
    assert backend.mark_read()["room_id"] == "room-1"
    assert backend.add_reaction("msg-1", "thumbs_up")["reaction"] == "thumbs_up"
    assert backend.remove_reaction("msg-1", "thumbs_up")["removed"] is True

    # File upload & download + size cap check.
    src_file = tmp_path / "sample.txt"
    src_file.write_text("payload", encoding="utf-8")
    up = backend.upload_file(src_file)
    assert up["file_id"] == "file-99"

    dest_file = tmp_path / "downloaded.txt"
    dl = backend.download_file("file-99", dest_file, allowed_root=tmp_path)
    assert dl["bytes"] == len(b"hello-dot-file")
    assert dest_file.read_bytes() == b"hello-dot-file"

    # Size cap aborts oversized downloads.
    with pytest.raises(ValidationError, match="exceeds max download size|exceeded max download size"):
        backend.download_file("file-99", tmp_path / "too_big.txt", max_bytes=4)

    # Path traversal outside allowed_root is refused.
    with pytest.raises(ValidationError, match="outside allowed directory"):
        backend.download_file("file-99", tmp_path.parent / "escape.txt", allowed_root=tmp_path)

    # Elicitations & orchestration.
    assert backend.get_elicitation("msg-1")["elicitation"]["kind"] == "approval"
    assert backend.respond_elicitation("msg-1", {"approve": True})["result"]["accepted"] is True
    assert backend.list_threads()["items"][0]["id"] == "thr-1"
    assert backend.start_dot_thread()["thread_id"] == "thr-new"
    assert backend.list_computers()["computers"][0]["environment_id"] == "env-1"
    thread_id = computer_inventory.pop("thread_id")
    with pytest.raises(BackendError, match="thread_id"):
        backend.computer_action("env-1", "connect")
    assert calls[-1] == ("GET", "/backend-api/tbo/dot-1/computers")
    computer_inventory["thread_id"] = thread_id
    assert backend.computer_action("env-1", "connect")["result"] == {}
    assert backend.environment_status()["status"] == "running"
    assert backend.environment_action("wake")["result"]["waking"] is True
    assert backend.runtime_action("pause")["result"]["paused"] is True
    assert backend.list_automations()["items"][0]["id"] == "auto-1"
    assert backend.automation_action("set_status", {"id": "auto-1", "enabled": False})["result"]["updated"] is True
    assert backend.list_activity_topics()["items"][0]["id"] == "top-1"
    assert backend.list_activity_items("top-1")["items"][0]["id"] == "act-1"
    assert backend.list_plugins()["plugins"][0]["name"] == "plug-1"
    assert backend.get_usage()["plan_type"] == "plus"

    # Invalid action raises typed ValidationError.
    with pytest.raises(ValidationError):
        backend.runtime_action("destroy")

    # Unknown dot raises BackendError.
    with pytest.raises(BackendError, match="No Dot matching"):
        backend.resolve_dot("NonexistentDot")
    client.close()
