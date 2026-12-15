# SPDX-License-Identifier: 0BSD
"""Offline tests for Plane 3 hardening: error attribution, fs paths, drift logging, guard modes,
binary passthrough, transport options, wrapper defaults, (session, process) keying and the
protocol-level kill control endpoint."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve as ws_serve

from dot_bridge import exec_proxy, exec_wrapper
from dot_bridge.errors import ValidationError
from dot_bridge.exec_proxy import (
    CONTROL_FILE_NAME,
    ExecWsProxy,
    control_request,
    read_control_file,
    short_hash,
)
from dot_bridge.exec_recorder import (
    DailyJsonlWriter,
    ExecPolicyGuard,
    ExecProtocolDecoder,
    classify_read_only_method,
)
from dot_bridge.exec_store import (
    find_and_kill_dot_processes,
    get_agent_activity,
    get_command_output,
    iter_exec_events,
    summarize_agents,
)
from dot_bridge.exec_wrapper import (
    ensure_concurrent_requests,
    passthrough_exec,
    split_exec_server_args,
    wrapper_start_info,
)

# Placeholder identifiers only; never real ids.
THREAD = "thr-0001-fixture"
ENV_ID = "env-fixture-0000"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _frame(obj: Any) -> str:
    return json.dumps(obj)


def _decode(dec: ExecProtocolDecoder, obj: Any, direction: str, conn_id: int = 1) -> list[dict[str, Any]]:
    return dec.decode_frame(_frame(obj), conn_id=conn_id, direction=direction)


def _init_session(dec: ExecProtocolDecoder, session: str, conn_id: int = 1) -> None:
    _decode(dec, {"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {}}, "c2u", conn_id)
    _decode(dec, {"jsonrpc": "2.0", "id": "init", "result": {"sessionId": session}}, "u2c", conn_id)


# ---------------------------------------------------------------------------
# Decoder: error attribution, noise, copy paths, drift
# ---------------------------------------------------------------------------


def test_every_request_id_keeps_its_method_for_error_attribution() -> None:
    dec = ExecProtocolDecoder()
    _init_session(dec, "s-1")

    # Known-but-undecoded method (fs/remove) and a method nobody knows both keep their names.
    _decode(dec, {"jsonrpc": "2.0", "id": 7, "method": "fs/remove", "params": {"path": "/tmp/x"}}, "c2u")
    _decode(dec, {"jsonrpc": "2.0", "id": 8, "method": "zzz/brandNew", "params": {}}, "c2u")
    _decode(dec, {"jsonrpc": "2.0", "id": 9, "method": "process/write", "params": {"processId": "p"}}, "c2u")
    err7 = _decode(dec, {"jsonrpc": "2.0", "id": 7, "error": {"code": -1, "message": "denied"}}, "u2c")
    err8 = _decode(dec, {"jsonrpc": "2.0", "id": 8, "error": {"code": -32601, "message": "no"}}, "u2c")
    err9 = _decode(dec, {"jsonrpc": "2.0", "id": 9, "error": {"code": -1, "message": "gone"}}, "u2c")
    assert [e["kind"] for e in err7] == ["error"] and err7[0]["method"] == "fs/remove"
    assert err7[0]["path"] == "/tmp/x"
    assert err8[0]["method"] == "zzz/brandNew"
    assert err9[0]["method"] == "process/write"
    assert all("untracked" not in e for e in (*err7, *err8, *err9))

    # A reply nobody asked for is still reported, but tagged rather than given a fake method.
    stray = _decode(dec, {"jsonrpc": "2.0", "id": 99, "error": {"code": -1, "message": "?"}}, "u2c")
    assert stray[0]["untracked"] is True and "method" not in stray[0]


def test_noise_probe_errors_are_dropped_and_ids_are_type_and_direction_exact() -> None:
    dec = ExecProtocolDecoder()
    _init_session(dec, "s-1")
    for method in ("fs/getMetadata", "fs/canonicalize", "fs/watchMissing"):
        assert _decode(dec, {"jsonrpc": "2.0", "id": 5, "method": method, "params": {"path": "/a"}}, "c2u") == []
        not_found = {"jsonrpc": "2.0", "id": 5, "error": {"code": -32000, "message": "not found"}}
        assert _decode(dec, not_found, "u2c") == []

    # id 1 (number) and "1" (string) are different requests.
    _decode(dec, {"jsonrpc": "2.0", "id": 1, "method": "fs/getMetadata", "params": {}}, "c2u")
    _decode(dec, {"jsonrpc": "2.0", "id": "1", "method": "fs/remove", "params": {"path": "/b"}}, "c2u")
    evs = _decode(dec, {"jsonrpc": "2.0", "id": "1", "error": {"code": -1, "message": "x"}}, "u2c")
    assert evs[0]["method"] == "fs/remove"
    assert _decode(dec, {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "x"}}, "u2c") == []

    # A server-initiated request (u2c) answered by the harness (c2u) is matched in its own direction.
    _decode(dec, {"jsonrpc": "2.0", "id": 3, "method": "zzz/serverAsks", "params": {}}, "u2c")
    _decode(dec, {"jsonrpc": "2.0", "id": 3, "method": "fs/remove", "params": {"path": "/c"}}, "c2u")
    harness_err = _decode(dec, {"jsonrpc": "2.0", "id": 3, "error": {"code": -1, "message": "x"}}, "c2u")
    assert harness_err[0]["method"] == "zzz/serverAsks"
    exec_err = _decode(dec, {"jsonrpc": "2.0", "id": 3, "error": {"code": -1, "message": "x"}}, "u2c")
    assert exec_err[0]["method"] == "fs/remove"


def test_fs_copy_records_source_and_destination_paths() -> None:
    dec = ExecProtocolDecoder()
    _init_session(dec, "s-1")
    params = {"sourcePath": "file:///tmp/a%20b.txt", "destinationPath": "file:///tmp/c.txt", "recursive": False}
    evs = _decode(dec, {"jsonrpc": "2.0", "id": 2, "method": "fs/copy", "params": params}, "c2u")
    assert len(evs) == 1
    ev = evs[0]
    assert ev["kind"] == "fs" and ev["method"] == "fs/copy"
    assert ev["path"].replace("\\", "/") == "/tmp/a b.txt"
    assert ev["dest"].replace("\\", "/") == "/tmp/c.txt"
    assert "->" in ev["summary_redacted"]

    # Denied copies keep both paths too.
    denied = dec.decode_frame(
        _frame({"jsonrpc": "2.0", "id": 3, "method": "fs/copy", "params": params}),
        conn_id=1,
        direction="c2u",
        denied=True,
        deny_reason="read_only_fs: blocked fs/copy",
    )
    assert denied[0]["kind"] == "denied"
    assert denied[0]["path"].replace("\\", "/") == "/tmp/a b.txt"
    assert denied[0]["dest"].replace("\\", "/") == "/tmp/c.txt"


def test_drift_logging_records_key_names_only_once_per_method() -> None:
    dec = ExecProtocolDecoder()
    secret_value = "sk-proj-" + "Z" * 40
    init_params = {"clientInfo": {"name": "harness", "token": secret_value}, "capabilities": {}}
    assert _decode(dec, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init_params}, "c2u") == []
    hs = _decode(
        dec,
        {"jsonrpc": "2.0", "id": 1, "result": {"sessionId": "s-9", "serverVersion": "9.9", "features": [secret_value]}},
        "u2c",
    )
    assert hs[0]["kind"] == "session"
    assert hs[0]["param_keys"] == ["capabilities", "clientInfo"]
    assert hs[0]["result_keys"] == ["features", "serverVersion", "sessionId"]

    unknown = {"jsonrpc": "2.0", "id": 2, "method": "fs/teleport", "params": {"where": secret_value, "path": "/x"}}
    first = _decode(dec, unknown, "c2u")
    drift = [e for e in first if e["kind"] == "rpc_unknown"]
    assert len(drift) == 1
    assert drift[0]["method"] == "fs/teleport" and drift[0]["param_keys"] == ["path", "where"]
    assert drift[0]["has_id"] is True
    again = _decode(dec, {**unknown, "id": 3}, "c2u")
    assert not [e for e in again if e["kind"] == "rpc_unknown"]

    # Unknown notifications from the executor are drift too; known methods never are.
    note = _decode(dec, {"jsonrpc": "2.0", "method": "process/teleported", "params": {"processId": "p"}}, "u2c")
    assert note[0]["kind"] == "rpc_unknown" and note[0]["has_id"] is False
    known = _decode(dec, {"jsonrpc": "2.0", "id": 4, "method": "fs/readDirectory", "params": {"path": "/"}}, "c2u")
    assert not [e for e in known if e["kind"] == "rpc_unknown"]

    everything = json.dumps([*hs, *first, *again, *note])
    assert secret_value not in everything
    assert "harness" not in everything  # nested values never logged either


# ---------------------------------------------------------------------------
# Policy guard modes
# ---------------------------------------------------------------------------


def test_read_only_guard_classification_and_modes() -> None:
    assert classify_read_only_method("fs/readFile") == "read"
    assert classify_read_only_method("fs/readFutureThing") == "read"
    assert classify_read_only_method("fs/getMetadataBatch") == "read"
    assert classify_read_only_method("fs/walk") == "read"
    assert classify_read_only_method("fs/open", {"mode": "read"}) == "read"
    assert classify_read_only_method("fs/open", {"mode": "replace"}) == "write"
    assert classify_read_only_method("fs/open", {}) == "write"
    for writer in ("fs/writeFile", "fs/writeBlock", "fs/remove", "fs/copy", "fs/rename", "fs/createDirectory"):
        assert classify_read_only_method(writer) == "write", writer
    assert classify_read_only_method("process/start") == "out_of_scope"
    assert classify_read_only_method("http/request") == "out_of_scope"
    assert classify_read_only_method("initialize") == "out_of_scope"
    assert classify_read_only_method("fs/frobnicate") == "unknown"
    assert classify_read_only_method("zzz/brandNew") == "unknown"

    strict = ExecPolicyGuard.from_options(read_only_fs=True)
    assert strict.read_only_mode == "strict"
    assert "strict" in (strict.check_request({"method": "fs/frobnicate", "params": {}}) or "")
    assert strict.check_request({"method": "fs/readFile", "params": {}}) is None
    assert "read_only_fs" in (strict.check_request({"method": "fs/copy", "params": {}}) or "")
    # Shell writes are out of scope for the read-only guard (documented as advisory).
    assert strict.check_request({"method": "process/start", "params": {"argv": ["cmd", "/c", "echo>f"]}}) is None

    advisory = ExecPolicyGuard.from_options(read_only_fs=True, read_only_mode="advisory")
    dec = advisory.evaluate({"method": "fs/frobnicate", "params": {}})
    assert dec.deny_reason is None and dec.advisory and "advisory" in dec.advisory
    assert advisory.evaluate({"method": "fs/writeFile", "params": {}}).deny_reason is not None
    assert advisory.evaluate({"method": "fs/readFile", "params": {}}).advisory is None

    # Responses (no method) are never judged.
    assert strict.evaluate({"id": 1, "result": {}}).deny_reason is None

    with pytest.raises(ValidationError) as exc_info:
        ExecPolicyGuard.from_options(read_only_fs=True, read_only_mode="lenient")
    assert exc_info.value.code == "invalid_read_only_mode"


# ---------------------------------------------------------------------------
# Live loopback proxy against a fake upstream exec-server
# ---------------------------------------------------------------------------


class FakeUpstream:
    """Tiny loopback exec-server double that records frames and handshake headers."""

    def __init__(self) -> None:
        self.received: list[Any] = []
        self.handshake_extensions: list[str | None] = []
        self.port = 0
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()), daemon=True)

    async def _handler(self, ws: Any) -> None:
        self.handshake_extensions.append(ws.request.headers.get("Sec-WebSocket-Extensions"))
        async for msg in ws:
            self.received.append(msg)
            if isinstance(msg, bytes):
                try:
                    msg = msg.decode("utf-8")
                except UnicodeDecodeError:
                    await ws.send(json.dumps({"jsonrpc": "2.0", "method": "zzz/binarySeen", "params": {}}))
                    continue
            try:
                req = json.loads(msg)
            except ValueError:
                continue
            if not isinstance(req, dict) or req.get("id") is None:
                continue
            rid, method = req["id"], req.get("method")
            params = req.get("params") or {}
            if method == "initialize":
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "s-fake"}}))
            elif method == "process/terminate":
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"running": True}}))
                exited = {"processId": params.get("processId"), "exitCode": 143}
                await ws.send(json.dumps({"jsonrpc": "2.0", "method": "process/exited", "params": exited}))
            elif isinstance(method, str) and method.startswith("zzz/"):
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "nope"}}))
            else:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}}))

    async def _run(self) -> None:
        async with ws_serve(self._handler, "127.0.0.1", 0) as srv:
            self.port = srv.sockets[0].getsockname()[1]
            self._ready.set()
            while not self._stop.is_set():
                await asyncio.sleep(0.05)

    def __enter__(self) -> FakeUpstream:
        self._thread.start()
        assert self._ready.wait(timeout=5.0)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=3.0)

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"


async def _recv_json(ws: Any, timeout: float = 3.0) -> Any:
    return json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))


def test_proxy_forwards_binary_under_policy_and_disables_keepalive_and_compression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[dict[str, Any]] = []
    real_connect = exec_proxy.ws_async_connect

    def _spy_connect(*args: Any, **kwargs: Any) -> Any:
        captured.append(dict(kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(exec_proxy, "ws_async_connect", _spy_connect)
    log_dir = tmp_path / "logs"
    policy = ExecPolicyGuard.from_options(read_only_fs=True, read_only_mode="advisory")
    with FakeUpstream() as up:
        proxy = ExecWsProxy(upstream_url=up.url, log_dir=log_dir, policy=policy)
        proxy.start_background()
        try:

            async def _flow() -> dict[str, Any]:
                out: dict[str, Any] = {}
                async with ws_connect(proxy.listen_url) as ws:
                    out["client_ext"] = ws.response.headers.get("Sec-WebSocket-Extensions")
                    await ws.send(_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
                    out["init"] = await _recv_json(ws)
                    opaque = b"\xff\xfe\x00\x01binary"
                    await ws.send(opaque)
                    out["binary_echo"] = await _recv_json(ws)
                    # The link survives: an unknown fs method under advisory mode is allowed and logged.
                    await ws.send(_frame({"jsonrpc": "2.0", "id": 2, "method": "fs/frobnicate", "params": {}}))
                    out["advisory_reply"] = await _recv_json(ws)
                    await ws.send(_frame({"jsonrpc": "2.0", "id": 3, "method": "fs/writeFile", "params": {}}))
                    out["denied_reply"] = await _recv_json(ws)
                    await ws.send(_frame({"jsonrpc": "2.0", "id": 4, "method": "zzz/brandNew", "params": {"k": 1}}))
                    out["unknown_err"] = await _recv_json(ws)
                return out

            out = asyncio.run(_flow())
        finally:
            proxy.stop()

    assert out["init"]["result"]["sessionId"] == "s-fake"
    assert out["binary_echo"]["method"] == "zzz/binarySeen"
    assert out["advisory_reply"]["result"]["ok"] is True
    assert out["denied_reply"]["error"]["code"] == -32000
    assert out["unknown_err"]["error"]["code"] == -32601
    assert b"\xff\xfe\x00\x01binary" in up.received

    # No permessage-deflate on either leg, no library keepalive on the upstream leg.
    assert out["client_ext"] is None
    assert up.handshake_extensions == [None]
    assert captured and captured[0]["ping_interval"] is None and captured[0]["compression"] is None
    assert captured[0]["proxy"] is None
    assert captured[0]["max_size"] >= 64 * 1024 * 1024

    evs = iter_exec_events(log_dir, days=1)
    kinds = [e["kind"] for e in evs]
    binary = [e for e in evs if e["kind"] == "binary"]
    assert binary and binary[0]["policy_active"] is True and binary[0]["direction"] == "c2u"
    assert "policy_advisory" in kinds and "denied" in kinds
    errors = [e for e in evs if e["kind"] == "error"]
    assert [e["method"] for e in errors] == ["zzz/brandNew"]
    drift = {e["method"] for e in evs if e["kind"] == "rpc_unknown"}
    assert {"fs/frobnicate", "zzz/brandNew"} <= drift
    assert summarize_agents(log_dir, days=1).get("unknown_methods")


def test_proxy_start_event_carries_start_info(tmp_path: Path) -> None:
    with FakeUpstream() as up:
        info = wrapper_start_info(
            ["--concurrent-requests", "32"], ["--remote", "https://example.test/api", "--environment-id", ENV_ID]
        )
        proxy = ExecWsProxy(upstream_url=up.url, log_dir=tmp_path, start_info=info, enable_control=False)
        proxy.start_background()
        proxy.stop()
    start = [e for e in iter_exec_events(tmp_path, days=1) if e["kind"] == "start"][0]
    assert start["role"] == "wrapper"
    assert start["environment_hash"] == short_hash(ENV_ID)
    assert ENV_ID not in json.dumps(start)
    assert start["concurrent_requests"] == "32"
    assert not (tmp_path / CONTROL_FILE_NAME).exists()


def test_protocol_kill_injects_terminate_and_swallows_reply(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    assert control_request(log_dir, "list", {"thread_id": THREAD}) is None  # no proxy yet
    with FakeUpstream() as up:
        proxy = ExecWsProxy(upstream_url=up.url, log_dir=log_dir)
        proxy.start_background()
        try:
            desc = read_control_file(log_dir)
            assert desc is not None and desc["url"].endswith("/dot-bridge/control")

            async def _unauthorized() -> None:
                async with ws_connect(desc["url"]):
                    pass

            async def _wrong_token() -> None:
                async with ws_connect(desc["url"], additional_headers={"Authorization": "Bearer nope"}):
                    pass

            from websockets.exceptions import InvalidStatus

            for attempt in (_unauthorized, _wrong_token):
                with pytest.raises(InvalidStatus) as exc_info:
                    asyncio.run(attempt())
                assert "401" in str(exc_info.value)

            harness_ready = threading.Event()
            harness_done = threading.Event()
            harness_msgs: list[Any] = []

            async def _harness() -> None:
                async with ws_connect(proxy.listen_url) as ws:
                    await ws.send(_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
                    await _recv_json(ws)
                    start = {
                        "processId": "p-7",
                        "argv": ["sleep", "100"],
                        "metadata": {"threadId": THREAD, "toolCallId": "tc-7"},
                    }
                    await ws.send(_frame({"jsonrpc": "2.0", "id": 2, "method": "process/start", "params": start}))
                    await _recv_json(ws)
                    harness_ready.set()
                    while not harness_done.is_set():
                        try:
                            harness_msgs.append(await _recv_json(ws, timeout=0.1))
                        except TimeoutError:
                            continue

            h_thread = threading.Thread(target=lambda: asyncio.run(_harness()), daemon=True)
            h_thread.start()
            assert harness_ready.wait(timeout=5.0)

            listed = control_request(log_dir, "list", {"thread_id": THREAD})
            assert listed is not None and [m["process"] for m in listed["matched"]] == ["p-7"]

            dry = find_and_kill_dot_processes(THREAD, dry_run=True, log_dir=log_dir)
            assert dry["protocol"]["available"] is True and dry["protocol"]["matched"][0]["process"] == "p-7"
            assert not any(isinstance(m, str) and "process/terminate" in m for m in up.received), (
                "dry run must not terminate"
            )

            res = control_request(log_dir, "terminate", {"thread_id": THREAD, "tool_call_id": "tc-7"})
            assert res is not None and res["matched"] == 1
            assert [t["process"] for t in res["terminated"]] == ["p-7"]

            # Unknown targets match nothing; bad requests get typed error codes.
            assert control_request(log_dir, "terminate", {"thread_id": "thr-none"})["matched"] == 0
            with pytest.raises(exec_proxy.ExecControlError) as exc_info:
                control_request(log_dir, "terminate", {})
            assert exc_info.value.code == "exec_control_missing_target"

            import time as _time

            deadline = _time.monotonic() + 3.0
            while _time.monotonic() < deadline and not any(m.get("method") == "process/exited" for m in harness_msgs):
                _time.sleep(0.05)
            harness_done.set()
            h_thread.join(timeout=3.0)
        finally:
            proxy.stop()

    # The harness saw the clean exit notification but never the injected request's reply.
    assert any(m.get("method") == "process/exited" for m in harness_msgs)
    assert not any(str(m.get("id") or "").startswith("dotbridge-ctl-") for m in harness_msgs)
    injected = [json.loads(m) for m in up.received if isinstance(m, str) and "process/terminate" in m]
    assert len(injected) == 1 and injected[0]["params"] == {"processId": "p-7"}

    evs = iter_exec_events(log_dir, days=1)
    sig = [e for e in evs if e["kind"] == "signal" and e.get("origin") == "dot_bridge_control"]
    assert len(sig) == 1 and sig[0]["ok"] is True and sig[0]["tool_call"] == "tc-7"
    exits = [e for e in evs if e["kind"] == "exit"]
    assert exits and exits[0]["exit_code"] == 143
    assert not (log_dir / CONTROL_FILE_NAME).exists()  # removed on stop
    assert find_and_kill_dot_processes(THREAD, dry_run=True, log_dir=log_dir)["protocol"] == {"available": False}


# ---------------------------------------------------------------------------
# Wrapper
# ---------------------------------------------------------------------------


def test_wrapper_concurrency_default_start_info_and_posix_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ensure_concurrent_requests([]) == ["--concurrent-requests", "32"]
    assert ensure_concurrent_requests(["--concurrent-requests", "4"]) == ["--concurrent-requests", "4"]
    assert ensure_concurrent_requests(["--concurrent-requests=8"]) == ["--concurrent-requests=8"]

    _prefix, listen, fwd = split_exec_server_args(
        ["-c", "x=1", "exec-server", "--remote=https://example.test/api", f"--environment-id={ENV_ID}"]
    )
    listen = ensure_concurrent_requests(listen)
    info = wrapper_start_info(listen, fwd)
    assert info["concurrent_requests"] == "32"
    assert info["environment_hash"] == short_hash(ENV_ID) and len(info["environment_hash"]) == 16
    assert ENV_ID not in json.dumps(info)
    assert info["remote"] == "https://example.test/api"
    assert wrapper_start_info([], [])["environment_hash"] is None

    calls: list[tuple[str, list[str], dict[str, str]]] = []

    def _fake_execve(path: str, args: list[str], env: dict[str, str]) -> None:
        calls.append((path, list(args), dict(env)))
        raise SystemExit(0)  # execve never returns

    monkeypatch.setattr(exec_wrapper.os, "execve", _fake_execve)
    with pytest.raises(SystemExit):
        passthrough_exec("/opt/codex", ["--version"], {"A": "1"}, posix=True)
    assert calls == [("/opt/codex", ["/opt/codex", "--version"], {"A": "1"})]

    class _Res:
        returncode = 7

    seen: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> _Res:
        seen.append(cmd)
        return _Res()

    monkeypatch.setattr(exec_wrapper.subprocess, "run", _fake_run)
    assert passthrough_exec("C:/codex.exe", ["--version"], {}, posix=False) == 7
    assert seen == [["C:/codex.exe", "--version"]]


# ---------------------------------------------------------------------------
# Store: (session, process) keying, output tail, prefix lookup
# ---------------------------------------------------------------------------


def _write_events(log_dir: Path, events: list[dict[str, Any]]) -> None:
    writer = DailyJsonlWriter(log_dir)
    for ev in events:
        writer.write(ev)


def test_store_keys_commands_by_session_and_process(tmp_path: Path) -> None:
    thr_a = "thr-aaaa-1111"
    thr_b = "thr-aaab-2222"
    _write_events(
        tmp_path,
        [
            {
                "kind": "exec",
                "session": "S1",
                "thread": thr_a,
                "process": "p1",
                "tool_call": "tc-1",
                "argv": ["echo", "one"],
            },
            {
                "kind": "exec",
                "session": "S2",
                "thread": thr_b,
                "process": "p1",
                "tool_call": "tc-2",
                "argv": ["echo", "two"],
            },
            {"kind": "output", "session": "S2", "thread": thr_b, "process": "p1", "stream": "stdout", "text": "two\n"},
            {"kind": "output", "session": "S1", "thread": thr_a, "process": "p1", "stream": "stdout", "text": "one\n"},
            {"kind": "exit", "session": "S2", "thread": thr_b, "process": "p1", "exit_code": 0},
            {"kind": "fs", "session": "S1", "thread": thr_a, "method": "fs/copy", "path": "/a", "dest": "/b"},
            # tool_call reuse: the LAST command with tc-1 wins.
            {
                "kind": "exec",
                "session": "S1",
                "thread": thr_a,
                "process": "p9",
                "tool_call": "tc-1",
                "argv": ["echo", "again"],
            },
            {
                "kind": "output",
                "session": "S1",
                "thread": thr_a,
                "process": "p9",
                "stream": "stdout",
                "text": "again\n",
            },
            {"kind": "exit", "session": "S1", "thread": thr_a, "process": "p9", "exit_code": 3},
            {"kind": "rpc_unknown", "session": "S1", "method": "fs/teleport", "param_keys": ["path"]},
        ],
    )

    # S2's exit must not mark S1's p1 as finished.
    by_thr = {a["thread_id"]: a for a in summarize_agents(tmp_path, days=1)["agents"]}
    assert by_thr[thr_a]["running"] == 1 and by_thr[thr_b]["running"] == 0
    assert summarize_agents(tmp_path, days=1)["unknown_methods"] == [{"method": "fs/teleport", "count": 1}]

    out_b = get_command_output(tmp_path, "tc-2", days=1)
    assert out_b["stdout"] == "two\n" and out_b["exit_code"] == 0
    out_a = get_command_output(tmp_path, "tc-1", days=1)
    assert out_a["command"] == "echo again" and out_a["stdout"] == "again\n" and out_a["exit_code"] == 3
    assert get_command_output(tmp_path, "tc-missing", days=1)["found"] is False

    act = get_agent_activity(tmp_path, "thr-aaaa", days=1)  # unique prefix
    assert act["thread_id"] == thr_a
    execs = [e for e in act["events"] if e["kind"] == "exec"]
    assert execs[0]["output_tail"] == "one\n" and execs[0]["exited"] is False
    assert execs[1]["output_tail"] == "again\n" and execs[1]["exit_code"] == 3 and execs[1]["exited"] is True
    fs = [e for e in act["events"] if e["kind"] == "fs"]
    assert fs[0]["dest"] == "/b"

    with pytest.raises(ValidationError) as exc_info:
        get_agent_activity(tmp_path, "thr-aaa", days=1)
    assert exc_info.value.code == "thread_prefix_ambiguous"
    assert get_agent_activity(tmp_path, "thr-zzz", days=1)["total"] == 0


def test_activity_output_tail_is_bounded(tmp_path: Path) -> None:
    events: list[dict[str, Any]] = [
        {"kind": "exec", "session": "S", "thread": THREAD, "process": "p", "tool_call": "t", "argv": ["x"]}
    ]
    events += [
        {"kind": "output", "session": "S", "thread": THREAD, "process": "p", "text": f"{i:04d}" * 100}
        for i in range(10)
    ]
    _write_events(tmp_path, events)
    act = get_agent_activity(tmp_path, THREAD, days=1, output_tail_chars=500)
    tail = act["events"][0]["output_tail"]
    assert len(tail) == 500 and tail.endswith("0009")


def test_rejected_process_start_is_not_live_or_running(tmp_path: Path) -> None:
    dec = ExecProtocolDecoder()
    _init_session(dec, "s-1")
    start = {"processId": "p-bad", "argv": ["x"], "metadata": {"threadId": THREAD, "toolCallId": "tc-bad"}}
    evs = _decode(dec, {"jsonrpc": "2.0", "id": 5, "method": "process/start", "params": start}, "c2u")
    assert dec.live_processes(thread_id=THREAD)[0]["process"] == "p-bad"
    err = _decode(dec, {"jsonrpc": "2.0", "id": 5, "error": {"code": -32602, "message": "bad id"}}, "u2c")
    assert err[0]["method"] == "process/start" and err[0]["process"] == "p-bad"
    assert dec.live_processes(thread_id=THREAD) == []

    _write_events(tmp_path, [*evs, *err])
    agent = summarize_agents(tmp_path, days=1)["agents"][0]
    assert agent["commands"] == 1 and agent["running"] == 0
    act = get_agent_activity(tmp_path, THREAD, days=1)
    assert [e for e in act["events"] if e["kind"] == "exec"][0]["start_error"] == "bad id"


def test_decoder_defect_never_stops_forwarding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError("decoder defect")

    with FakeUpstream() as up:
        proxy = ExecWsProxy(upstream_url=up.url, log_dir=tmp_path, enable_control=False)
        monkeypatch.setattr(proxy.decoder, "decode_parsed", _boom)
        monkeypatch.setattr(proxy.decoder, "decode_frame", _boom)
        proxy.start_background()
        try:

            async def _flow() -> list[Any]:
                async with ws_connect(proxy.listen_url) as ws:
                    await ws.send(_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
                    first = await _recv_json(ws)
                    await ws.send(_frame({"jsonrpc": "2.0", "id": 2, "method": "fs/readFile", "params": {}}))
                    return [first, await _recv_json(ws)]

            replies = asyncio.run(_flow())
        finally:
            proxy.stop()
    assert [r["id"] for r in replies] == [1, 2]
    errs = [e for e in iter_exec_events(tmp_path, days=1) if e["kind"] == "decode_error"]
    assert errs and {e["error"] for e in errs} == {"RuntimeError"}


def test_print_wiring_keeps_the_requested_read_only_mode():
    from dot_bridge.exec_wrapper import format_wiring_instructions

    text = format_wiring_instructions(read_only_fs=True, read_only_mode="strict")
    assert "--read-only-fs --read-only-mode strict" in text
    assert "--read-only-mode" not in format_wiring_instructions(read_only_fs=False, read_only_mode="strict")
