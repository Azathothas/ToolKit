# SPDX-License-Identifier: 0BSD
from unittest.mock import Mock

import httpx
import pytest

from dot_bridge import backend, ws
from dot_bridge.errors import BackendError


@pytest.fixture
def api(monkeypatch, request):
    handler = Mock()
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=getattr(request, "param", False),
    ) as http:
        client = backend.DotsBackendClient(
            Mock(),
            base_url="https://offline.invalid",
            user_agent="test",
            http_client=http,
            sleep_fn=lambda _: None,
        )
        monkeypatch.setattr(client, "_headers", lambda **kwargs: ({}, "token"))
        monkeypatch.setattr(client, "resolve_dot", lambda name: ({"id": "dot"}, "room"))
        yield client, handler


@pytest.mark.parametrize("push", [False, True])
@pytest.mark.parametrize("root,other", [("A", "B"), ("B", "A")])
@pytest.mark.parametrize("scoped", [False, True])
def test_interleaved_replies(api, monkeypatch, push, root, other, scoped):
    client, handler = api
    monkeypatch.setattr(backend, "visible_messages", lambda page: page["items"])
    monkeypatch.setattr(ws, "is_from_dot", lambda m, *args: m["author"] == "dot")
    monkeypatch.setattr(ws, "normalize_message", lambda m, *args, **kwargs: m)

    wrong = {"id": "r" + other, "author": "dot", "reply_to": {"message_id": other}}
    right = {"id": "r" + root, "author": "dot", "reply_root_message_id": root}
    handler.side_effect = [
        httpx.Response(200, json={"items": []}),
        httpx.Response(200, json={"items": [wrong]}),
        httpx.Response(200, json={"items": [wrong], "next_cursor": "next"}),
        httpx.Response(200, json={"items": [right]}),
    ]
    socket = Mock()
    event = ws.PushEvent("topic", "calpico-message-add", "room", {})
    socket.stream_events.return_value = [event, event]
    sleep = Mock()
    after = "cursor" if scoped else root
    expected = root if scoped else None
    result = ws.wait_for_dot_reply(
        client,
        dot={"id": "dot"},
        room_id="room",
        after=after,
        reply_root_message_id=expected,
        names={},
        wait_seconds=5,
        use_websocket=push,
        ws_client=socket,
        sleep_fn=sleep,
    )
    assert result == [right]
    assert sleep.call_count == (0 if push else 2)
    assert socket.stream_events.call_count == int(push)
    params = [call.args[0].url.params for call in handler.call_args_list]
    assert [p["after"] for p in params] == [after, after, after, "next"]
    assert all(p.get("reply_root_message_id") == expected for p in params)


def test_legacy_wait_accepts_direct_reply_in_existing_thread(monkeypatch):
    client = Mock()
    wrong = {"id": "wrong", "reply_to": {"id": "other"}}
    right = {
        "id": "right",
        "reply_root_message_id": "older-root",
        "reply_to": {"message_id": "sent"},
    }
    client.read_all_after.return_value = [wrong, right]
    monkeypatch.setattr(ws, "is_from_dot", lambda *args: True)
    monkeypatch.setattr(ws, "normalize_message", lambda m, *args, **kwargs: m)
    assert ws.wait_for_dot_reply(
        client,
        dot={"id": "dot"},
        room_id="room",
        after="sent",
        names={},
        wait_seconds=1,
        use_websocket=False,
    ) == [right]


def test_scoped_wait_excludes_unrelated_results_on_timeout(monkeypatch):
    client = Mock()
    client.read_all_after.return_value = [
        {"id": "wrong", "reply_root_message_id": "A"},
        {"id": "unthreaded"},
    ]
    monkeypatch.setattr(ws, "is_from_dot", lambda *args: True)
    monkeypatch.setattr(ws, "normalize_message", lambda m, *args, **kwargs: m)
    assert (
        ws.wait_for_dot_reply(
            client,
            dot={"id": "dot"},
            room_id="room",
            after="B",
            reply_root_message_id="B",
            names={},
            wait_seconds=0,
        )
        == []
    )


@pytest.mark.parametrize("api", [True], indirect=True)
@pytest.mark.parametrize("failure", ["timeout", 307, 308, 408, 503])
def test_thread_creation_is_not_replayed(api, failure):
    client, handler = api
    created = []

    def create(request):
        assert request.method == "POST"
        assert request.url.path == "/tbo/start_dot_thread/dot"
        created.append(request.content)
        if failure == "timeout":
            raise httpx.ReadTimeout("response lost", request=request)
        if failure in (307, 308):
            return httpx.Response(failure, headers={"Location": request.url.path})
        return httpx.Response(failure)

    handler.side_effect = create
    with pytest.raises(BackendError, match="indeterminate"):
        client.start_dot_thread(body={"task": "once"})
    assert len(created) == 1


def test_get_still_retries(api):
    client, handler = api
    handler.side_effect = [httpx.ReadTimeout("lost"), httpx.Response(200, json={"ok": True})]
    assert client.request_json("GET", "/test") == {"ok": True}
    assert handler.call_count == 2


@pytest.mark.parametrize("status", [302, 204, 206])
def test_download_requires_complete_response(api, tmp_path, status):
    client, handler = api
    dest = tmp_path / "existing.txt"
    dest.write_bytes(b"original")
    handler.return_value = httpx.Response(
        status,
        headers={"Location": "/elsewhere"},
        content=b"partial" if status == 206 else b"",
    )
    with pytest.raises(BackendError, match=str(status)):
        client.download_file("file", dest, allowed_root=tmp_path)
    assert dest.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [dest]
    assert handler.call_count == 1
