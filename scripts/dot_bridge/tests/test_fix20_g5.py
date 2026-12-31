# SPDX-License-Identifier: 0BSD
"""Offline regressions for the dot-wrapper review."""

import asyncio
import datetime as dt
import io
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import analytics, exec_store, exec_wrapper, usage_report, ws
from dot_bridge.backend import DotsBackendClient
from dot_bridge.exec_proxy import ExecWsProxy
from dot_bridge.exec_recorder import MAX_TEXT_PREVIEW_BYTES


@pytest.mark.parametrize("outcome", ["exception", "return", "child", "eof", "stubborn"])
def test_proxy_supervision(tmp_path, monkeypatch, capsys, outcome):
    proxy = ExecWsProxy(upstream_url="ws://127.0.0.1:1", log_dir=tmp_path, enable_control=False)
    launched = threading.Event()
    failed = outcome in ("exception", "return", "stubborn")

    async def serve():
        proxy._loop = asyncio.get_running_loop()
        proxy._stop_future = proxy._loop.create_future()
        proxy._ready_ev.set()
        if failed:
            assert launched.wait(2)
            if outcome == "exception":
                raise RuntimeError("private detail")
            return
        await proxy._stop_future

    monkeypatch.setattr(proxy, "_serve_async", serve)
    monkeypatch.setattr(exec_wrapper, "ExecWsProxy", Mock(return_value=proxy))
    monkeypatch.setattr(exec_wrapper, "find_codex_binary", lambda **kw: "codex")
    env = {"CODEX_EXEC_SERVER_EXIT_ON_STDIN_CLOSE": "true"} if outcome == "eof" else {}
    monkeypatch.setattr(exec_wrapper, "codex_child_env", lambda: env)
    monkeypatch.setattr(exec_wrapper.sys, "stdin", SimpleNamespace(buffer=io.BytesIO()))
    monkeypatch.setattr(exec_wrapper, "_parse_bound_ws_url", lambda *a, **kw: proxy.upstream_url)
    monkeypatch.setattr(exec_wrapper, "_Win32JobGuard", Mock())
    monkeypatch.setattr(exec_wrapper, "terminate_process_tree", Mock())
    listener, forward = Mock(pid=1), Mock(pid=2)
    listener.poll.return_value = None
    if outcome == "stubborn":
        forward.wait.side_effect = [TimeoutError(), 1]

    def poll():
        launched.set()
        assert forward.poll.call_count <= 15, "wrapper failed to notice a dead proxy"
        return 0 if outcome == "child" else None

    forward.poll.side_effect = poll
    # Both children write to inherited terminal handles when a person starts the wrapper.
    import ctypes
    from dot_bridge import windows_console

    monkeypatch.setitem(windows_console.BACKGROUND, "creationflags", 0x08000000)
    kernel = SimpleNamespace(GetConsoleCP=lambda: 65001)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    spawn = Mock(side_effect=[listener, forward])
    monkeypatch.setattr(exec_wrapper.subprocess, "Popen", spawn)
    rc = exec_wrapper.run_exec_wrapper(["exec-server", "--remote", "offline"], log_dir=tmp_path)
    assert spawn.call_count == 2
    assert all(not call.kwargs.get("creationflags", 0) & 0x08000000 for call in spawn.call_args_list)
    assert (rc != 0) == failed
    assert proxy.stopped.is_set()
    error = capsys.readouterr().err
    assert "private detail" not in error
    if failed:
        assert proxy.failure_category == ("runtime_error" if outcome == "exception" else "unexpected_exit")
        assert proxy.failure_category in error
    else:
        assert proxy.failure_category is None and not error
    for child in [listener] if outcome == "child" else [listener, forward]:
        child.terminate.assert_called_once()
        if child is forward and outcome == "stubborn":
            child.kill.assert_called_once()
            assert child.wait.call_count == 2
            child.wait.assert_called_with(timeout=2.0)
        else:
            child.wait.assert_called_once_with(timeout=2.0)


def test_proxy_startup_failure(tmp_path, monkeypatch):
    proxy = ExecWsProxy(upstream_url="ws://127.0.0.1:1", log_dir=tmp_path, enable_control=False)

    async def fail():
        raise OSError("synthetic bind failure")

    monkeypatch.setattr(proxy, "_serve_async", fail)
    with pytest.raises(OSError):
        proxy.start_background(timeout=1)
    proxy.stop()
    assert proxy.stopped.is_set() and proxy.failure_category == "startup_error"


def test_proxy_disconnect_and_stop(tmp_path):
    from test_exec_plane3_hardening import FakeUpstream
    from websockets.sync.client import connect

    with FakeUpstream() as upstream:
        proxy = ExecWsProxy(upstream_url=upstream.url, log_dir=tmp_path, enable_control=False)
        try:
            with connect(proxy.start_background(), proxy=None, open_timeout=2):
                pass
            assert not proxy.stopped.wait(0.05)
        finally:
            proxy.stop()
        assert proxy.stopped.is_set() and proxy.failure_category is None


@pytest.mark.parametrize(
    "primary,secondary,labels",
    [
        ({"used_percent": 13}, {"used_percent": 78}, ["5-hour", "Weekly"]),
        ({"reset_after_seconds": 3600}, {}, ["5-hour"]),
        ({"limit_window_seconds": 0, "used_percent": 1}, {"reset_after_seconds": 0}, ["5-hour", "Weekly"]),
        ({"limit_window_seconds": 604800}, {"windowDurationMins": 300}, ["Weekly", "5-hour"]),
        ({"limit_window_seconds": -1, "window_minutes": 10080}, {"limitWindowSeconds": 18000}, ["Weekly", "5-hour"]),
    ],
)
def test_quota_matches_preflight(tmp_path, monkeypatch, primary, secondary, labels):
    now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    monkeypatch.setattr(analytics.time, "time", now.timestamp)
    raw = {"rate_limit": {"primary_window": primary, "secondary_window": secondary}}
    inspector = analytics.QuotaInspector(
        SimpleNamespace(get_usage=lambda: raw), Mock(), analytics.AnalyticsLedger(tmp_path)
    )
    snap = inspector.preflight()
    report = usage_report.summarize_quota(raw, now=now.timestamp())
    assert [w["name"] for w in report["windows"]] == labels
    for window in report["windows"]:
        key = "five_hour_window" if window["name"] == "5-hour" else "weekly_window"
        assert {k: v for k, v in window.items() if k != "name"} == snap[key]
    if "reset_after_seconds" in primary:
        for zone, clock in [(dt.UTC, "01:00"), (dt.timezone(dt.timedelta(hours=5, minutes=45)), "06:45")]:
            panel = usage_report.render_quota(report, usage_report.Style(), tz=zone, now=now)
            assert clock in panel and "in 1h 0m" in panel and "Codex quota" in panel


def test_unknown_meter_keeps_its_own_duration():
    raw = {
        "dot_hidden_quota_signals": {"used_percent": 99},
        "additional_rate_limits": [
            {
                "limit_name": "Compute",
                "rate_limit": {
                    "primary_window": {"used_percent": 8},
                    "secondary_window": {"limit_window_seconds": 3600},
                },
            }
        ],
    }
    report = usage_report.summarize_quota(raw)
    first, second = report["windows"]
    assert first["name"] == "Compute Primary" and first["window_seconds"] is None
    assert second["name"] == "Compute 1h" and second["window_seconds"] == 3600
    assert "99" not in str(report)
    assert raw["dot_hidden_quota_signals"] == {"used_percent": 99}


def test_zero_header_duration_uses_position():
    parsed = analytics.parse_codex_rate_limit_headers(
        {"x-codex-secondary-window-minutes": "0", "x-codex-secondary-used-percent": "43"}
    )
    assert parsed["slots"]["weekly"]["window_seconds"] is None


def _reply(key, order, **extra):
    return {"id": key, "role": "assistant", "created_at": str(order), "content": {"text": key}, **extra}


def _read_pages(mode, first, second):
    client = Mock(spec=DotsBackendClient)
    client.read_all_after = DotsBackendClient.read_all_after.__get__(client)
    client.read_messages_raw.side_effect = [{"items": first, "next_cursor": "next"}, {"items": second}]
    if mode == "collect":
        rows, unknown = ws.collect_dot_replies(client, room_id="room", after="root", author_map={}, dot_name="Dot")
        assert unknown == 0
        result = [row["content"]["text"] for row in rows]
    else:
        root = "root" if mode == "scoped" else None
        rows = ws.wait_for_dot_reply(
            client,
            room_id="room",
            after="cursor" if root else "root",
            reply_root_message_id=root,
            dot={},
            names={},
            wait_seconds=0,
        )
        result = [row["text"] for row in rows]
    assert client.read_messages_raw.call_count == 2
    return result


@pytest.mark.parametrize("mode", ["collect", "scoped", "legacy"])
def test_nested_across_pages(mode):
    direct = _reply("direct", 1, reply_to="root", updated_at="1")
    edited = {**direct, "content": {"text": "edited"}, "updated_at": "2"}
    nested = _reply("nested", 2, reply_to={"message_id": "direct", "root_message_id": "root"})
    deep = _reply("deep", 3, reply_to_message_id="nested", reply_root_message_id="root")
    assert _read_pages(mode, [direct], [deep, nested, edited]) == ["edited", "nested", "deep"]


@pytest.mark.parametrize("mode", ["collect", "scoped", "legacy"])
def test_deleted_parent_cannot_authorize_chain(mode):
    direct = _reply("direct", 1, reply_to="root")
    nested = _reply("nested", 2, reply_to="direct", reply_root_message_id="root")
    assert _read_pages(mode, [direct], [{**direct, "deleted_at": "2"}, nested]) == []


@pytest.mark.parametrize("mode", ["collect", "scoped", "legacy"])
@pytest.mark.parametrize(
    "boundary",
    [
        {"role": "user"},
        {"reply_to": "direct"},
        {"reply_to": "unknown", "reply_root_message_id": "root"},
        {"reply_to": "direct", "reply_root_message_id": "other"},
        {"reply_to": {"id": "direct", "root_message_id": "other"}, "reply_root_message_id": "root"},
        {"reply_to": "direct", "reply_to_message_id": "root", "reply_root_message_id": "root"},
    ],
)
def test_reply_boundary(mode, boundary):
    direct = _reply("direct", 1, reply_to_message_id="root")
    later = _reply("later", 3, reply_to="direct", reply_root_message_id="root")
    assert _read_pages(mode, [direct], [_reply("boundary", 2, **boundary), later]) == ["direct"]


def test_direct_conflicting_root_stops_collection():
    bad = _reply("wrong", 1, reply_to_message_id="root", reply_root_message_id="other")
    assert _read_pages("collect", [bad], [_reply("later", 2, reply_to="root")]) == []


@pytest.mark.parametrize("mode", ["collect", "scoped", "legacy"])
def test_room_timestamps_preserve_boundaries(mode):
    direct = _reply("direct", "2026-01-01T00:00:00Z", reply_to="root", updated_at="2026-01-01T00:00:00Z")
    edit = {**direct, "content": {"text": "edited"}, "updated_at": "2026-01-01T00:00:00.001Z"}
    user = _reply("user", "2026-01-01T05:45:01+05:45", role="user")
    late = _reply("late", "2026-01-01T00:00:02Z", reply_to="direct", reply_root_message_id="root")
    assert _read_pages(mode, [direct, user], [edit, late]) == ["edited"]


def test_command_tail_is_bounded_and_keeps_streams(tmp_path, monkeypatch):
    def event(kind, **extra):
        return {"kind": kind, "process": "p", "session": "s", **extra}

    events = [
        event("exec", tool_call="first"),
        event("output", text="\U0001f600" * 400),
        event("output", stream="stderr", text="\u8b66\u544a"),
        event("output", session="other", text="unrelated"),
        event("output", text="end"),
        event("output", stream="stderr", text="error"),
        event("exit", exit_code=0),
        event("exec", tool_call="failed"),
        event("error", method="process/start", error="failed"),
        event("denied", method="process/start", tool_call="denied"),
        event("exec", tool_call="last"),
        event("output", text="new"),
    ]
    monkeypatch.setattr(exec_store, "iter_exec_events", lambda *a, **kw: events)
    prefix = exec_store.get_command_output(tmp_path, "first", max_chars=256)
    assert prefix["stdout"] == "\U0001f600" * 256 and prefix["stderr"] == "" and prefix["truncated"]
    tail = exec_store.get_command_output(tmp_path, "first", max_chars=256, tail=True)
    assert tail["stdout"] == "\U0001f600" * 246 + "end" and tail["stderr"] == "\u8b66\u544aerror"
    assert tail["truncated"] and tail["omitted_chars"] == 154 and tail["exit_code"] == 0
    assert exec_store.get_command_output(tmp_path, "failed", tail=True)["stdout"] == ""
    assert not exec_store.get_command_output(tmp_path, "denied", tail=True)["found"]
    assert exec_store.get_command_output(tmp_path, "p", tail=True)["stdout"] == "new"


def test_tail_marks_recorder_preview_loss(tmp_path, monkeypatch):
    events = [
        {"kind": "exec", "process": "p"},
        {"kind": "output", "process": "p", "bytes": MAX_TEXT_PREVIEW_BYTES + 1, "text": "preview"},
    ]
    monkeypatch.setattr(exec_store, "iter_exec_events", lambda *a, **kw: events)
    tail = exec_store.get_command_output(tmp_path, "p", tail=True)
    assert tail["truncated"] and tail["recorder_truncated"] and tail["omitted_chars"] == 0


def test_watch_exit_denials_partial_and_rotation(tmp_path, monkeypatch):
    today = dt.datetime(2026, 1, 1, 23, 59, 59, tzinfo=dt.UTC)
    clock = Mock()
    clock.datetime.now.side_effect = lambda tz: today
    monkeypatch.setattr(exec_store, "dt", clock)
    first = tmp_path / "exec-events-2026-01-01.jsonl"
    first.write_text(json.dumps({"kind": "exit", "exit_code": 0}), encoding="utf-8")
    rows = [
        {"kind": "denied", "summary_redacted": "process/start", "deny_reason": "deny_cmd_regex: private"},
        {"kind": "denied", "deny_reason": "read_only_fs(strict): private"},
        {"kind": "denied", "deny_reason": "private: private"},
        {"kind": "error", "method": "process/start", "error": "failed"},
    ]
    (tmp_path / "exec-events-2026-01-02.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )

    def advance(seconds):
        nonlocal today
        if seconds == 0.05:
            with first.open("a", encoding="utf-8") as out:
                out.write("\n")
        else:
            today += dt.timedelta(seconds=1)

    monkeypatch.setattr(exec_store.time, "sleep", advance)
    out = io.StringIO()
    assert exec_store.watch_exec_events(tmp_path, show_all=True, out_stream=out, timeout_seconds=1, max_events=5) == 0
    lines = out.getvalue().splitlines()
    assert len(lines) == 5 and lines[0].endswith("exit_code=0")
    assert "deny_cmd_regex" in lines[1] and "process/start" in lines[1]
    assert "read_only_fs(strict)" in lines[2] and "policy" in lines[3]
    assert "private" not in out.getvalue() and "failed" in lines[4]


def test_watch_json_denial_category(tmp_path):
    path = tmp_path / f"exec-events-{dt.datetime.now(dt.UTC).date()}.jsonl"
    row = {"kind": "denied", "deny_reason": "deny_cmd_regex: private", "method": "process/start"}
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    out = io.StringIO()
    exec_store.watch_exec_events(tmp_path, show_all=True, as_json=True, out_stream=out, max_events=1, timeout_seconds=1)
    assert json.loads(out.getvalue()) == {**row, "deny_reason": "deny_cmd_regex"}
