# SPDX-License-Identifier: 0BSD
"""Exercise the Streamable HTTP boundary using only a scratch server and scripted workers."""

import gzip
import json
import threading

from provider_harness import sse_events
from test_mcp_remote import call, initialize, rpc
from test_mcp_remote import remote as remote
from test_worker_plane import done, notif

from dot_bridge import cloud_worker_env, mcp_probe


def test_get_mcp_distinguishes_unsupported_stream_from_expired_session(remote, tmp_path):
    client, _, _ = remote
    client.headers["Accept"] = "text/event-stream"
    fresh = client.get("/mcp")
    assert fresh.status_code == 405
    assert fresh.headers["Allow"] == "POST, DELETE"
    session = initialize(client, "probe")
    client.headers["Mcp-Session-Id"] = session
    active = client.get("/mcp")
    assert active.status_code == 405
    assert active.headers["Allow"] == "POST, DELETE"
    assert client.post("/mcp", json=rpc("tools/list")).status_code == 200
    expired = client.get("/mcp", headers={"Mcp-Session-Id": "expired-id"})
    assert expired.status_code == 404
    assert "expired-id" not in expired.text
    client.headers["Authorization"] = "Bearer another-token"
    assert client.get("/mcp").status_code == 404
    client.headers.pop("Authorization")
    assert client.get("/mcp").status_code == 401
    log = (tmp_path / "access.jsonl").read_text(encoding="utf-8")
    assert session not in log and "expired-id" not in log


def test_compressed_inline_input_stays_out_of_access_log_and_off_disk(remote, tmp_path):
    client, _, asb = remote
    client.headers["Mcp-Session-Id"] = initialize(client, "editor")
    content = "client-only text\r\nh\u00e9llo\n"
    files = [{"path": "pkg/note.txt", "content": content}]
    body = rpc("tools/call", name="worker_spawn", arguments={"name": "editor", "prompt": "read", "files": files})
    payload = gzip.compress(json.dumps(body, ensure_ascii=False).encode())
    reply = client.post("/mcp", content=payload, headers={"Content-Encoding": "gzip"})
    assert not reply.json()["result"]["isError"]
    assert call(client, "wait", names=["editor"], timeout=4)["ready"]
    text = asb.added[-1]["text"]
    assert "pkg/note.txt" in text and content in text
    log = (tmp_path / "access.jsonl").read_text(encoding="utf-8")
    assert "pkg/note.txt" not in log and "client-only text" not in log
    assert not (tmp_path / "pkg").exists()


def test_http_capabilities_predict_both_result_destinations(remote, tmp_path):
    client, dispatcher, asb = remote
    client.headers["Mcp-Session-Id"] = initialize(client, "writer")
    assert call(client, "capabilities")["workspace_roots"] == []
    root = tmp_path / "server root"
    root.mkdir()
    dispatcher.team.result_root = root
    caps = call(client, "capabilities")
    assert caps["workspace_roots"] == [str(root)]
    assert caps["result_root"] == str(root)
    answer = "=== FILE: note.txt ===\nchanges\n=== END FILE ==="
    asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=answer),
        done(thread, turn),
    ]
    call(client, "spawn", name="build", prompt="emit files")
    assert call(client, "wait", names=["build"], timeout=4)["ready"]
    for options, expected, text in (
        ({"extract_files": True, "dest": "out"}, "out/note.txt", "changes\n"),
        ({"save_to": "answer.txt"}, "answer.txt", answer),
    ):
        request = rpc(
            "tools/call", name="worker_result", arguments={"name": "build", **options}, _meta={"progressToken": "write"}
        )
        frames = sse_events(client.post("/mcp", json=request, headers={"Accept": "text/event-stream"}).text)
        assert frames[0]["method"] == "notifications/progress"
        assert caps["result_root"] in frames[0]["params"]["message"]
        reply = frames[-1]["result"]["structuredContent"]
        assert reply["result_root"] == caps["result_root"]
        assert reply["written"][0]["path"] == expected
        assert (root / expected).read_text(encoding="utf-8") == text


def test_compressed_inline_files_still_obey_http_body_limit(remote):
    client, _, asb = remote
    files = [{"path": "a.txt", "content": "x" * 4096}]
    body = rpc("tools/call", name="worker_spawn", arguments={"name": "a", "prompt": "read", "files": files})
    compressed = gzip.compress(json.dumps(body).encode())
    assert len(compressed) < 1024
    reply = client.post("/mcp", content=compressed, headers={"Content-Encoding": "gzip"})
    assert reply.status_code == 413 and reply.json()["error"]["code"] == "payload_too_large"
    assert not asb.added


def test_probe_marks_pending_remote_checks_and_reuses_them_across_sessions(remote, monkeypatch):
    client, _, _ = remote
    entered, release = threading.Event(), threading.Event()
    lookups = []

    def slow_configs(asb, home):
        lookups.append(home)
        entered.set()
        release.wait(4)
        return {"managed": True, "offline": False}

    monkeypatch.setattr(cloud_worker_env, "config_readiness", slow_configs)
    try:
        for _ in range(2):
            client.headers.pop("Mcp-Session-Id", None)
            report = mcp_probe._inspect(mcp_probe.Peer(client, "/mcp"), spawn=False)
            assert report["capabilities"]["refreshing"] is True
            assert report["capabilities"]["fork_sources"] is None
        assert entered.wait(1) and len(lookups) == 1
    finally:
        release.set()
