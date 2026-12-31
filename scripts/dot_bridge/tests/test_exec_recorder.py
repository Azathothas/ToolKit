# SPDX-License-Identifier: 0BSD
"""Offline tests for Plane 3 exec-server recorder, loopback WS proxy, wrapper, store, CLI, and MCP."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import write_auth_json
from ports import free_port
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve as ws_serve

from dot_bridge.cli import main as cli_main
from dot_bridge.errors import ValidationError
from dot_bridge.exec_proxy import ExecWsProxy, validate_loopback_ws_url
from dot_bridge.exec_recorder import (
    DailyJsonlWriter,
    ExecPolicyGuard,
    ExecProtocolDecoder,
    b64_decoded_byte_len,
    decode_file_uri,
)
from dot_bridge.exec_store import (
    find_and_kill_dot_processes,
    get_agent_activity,
    get_command_output,
    iter_exec_events,
    render_argv,
    summarize_agents,
    watch_exec_events,
)
from dot_bridge.exec_wrapper import (
    format_wiring_instructions,
    should_intercept_exec_server,
    split_exec_server_args,
)
from dot_bridge.mcp_stdio import DESTRUCTIVE_GATED_TOOLS, McpDispatcher
from dot_bridge.profiles import resolve_profile


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def test_decode_file_uri_and_base64_length() -> None:
    win = decode_file_uri("file:///C:/Apps/demo/my%20repo")
    assert win is not None
    assert win.endswith("demo\\my repo") or win.endswith("demo/my repo")
    unix_path = decode_file_uri("file:///tmp/my%20dir")
    assert unix_path is not None and unix_path.replace("\\", "/") == "/tmp/my dir"
    assert decode_file_uri("/plain/path") == "/plain/path"
    assert decode_file_uri("") is None

    for sample in ("", "a", "ab", "abc", "abcd", "hello world!"):
        encoded = _b64(sample)
        assert b64_decoded_byte_len(encoded) == len(sample.encode("utf-8"))


def test_decoder_protocol_fixes_and_redaction() -> None:
    dec = ExecProtocolDecoder()

    # 1. initialize handshake establishes sessionId.
    assert (
        dec.decode_frame(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            conn_id=1,
            direction="c2u",
        )
        == []
    )
    sess_evs = dec.decode_frame(
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"sessionId": "sess-1"}}),
        conn_id=1,
        direction="u2c",
    )
    assert len(sess_evs) == 1
    assert sess_evs[0]["kind"] == "session"
    assert sess_evs[0]["session"] == "sess-1"

    # 2. Noise probes are filtered silently.
    assert (
        dec.decode_frame(
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "fs/getMetadata", "params": {"path": "/a"}}),
            conn_id=1,
            direction="c2u",
        )
        == []
    )

    # 3. process/start decodes file:// URI and redacts secrets & emails in argv.
    secret_key = "sk-proj-" + "A" * 44
    start_evs = dec.decode_frame(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "process/start",
                "params": {
                    "processId": "p-1",
                    "argv": ["sh", "-c", f"echo {secret_key} alice@example.com"],
                    "cwd": "file:///C:/work/my%20proj",
                    "metadata": {"threadId": "thr-A", "toolCallId": "call-1"},
                },
            }
        ),
        conn_id=1,
        direction="c2u",
    )
    assert len(start_evs) == 1
    ev = start_evs[0]
    assert ev["kind"] == "exec"
    assert ev["thread"] == "thr-A"
    assert ev["tool_call"] == "call-1"
    assert secret_key not in " ".join(ev["argv"])
    assert "alice@example.com" not in " ".join(ev["argv"])
    assert "my proj" in ev["cwd"]

    # 4. Missing seq on output chunk MUST NOT poison last_seq with MAX_INT (subsequent seq=1 must still emit!).
    no_seq_evs = dec.decode_frame(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "process/output",
                "params": {"processId": "p-1", "stream": "stdout", "chunk": _b64("first\n")},
            }
        ),
        conn_id=1,
        direction="u2c",
    )
    assert len(no_seq_evs) == 1 and no_seq_evs[0]["text"] == "first\n"

    seq1_evs = dec.decode_frame(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "process/output",
                "params": {"processId": "p-1", "seq": 1, "stream": "stdout", "chunk": _b64("second\n")},
            }
        ),
        conn_id=1,
        direction="u2c",
    )
    assert len(seq1_evs) == 1 and seq1_evs[0]["text"] == "second\n"

    # Duplicate seq=1 is deduplicated!
    dup_evs = dec.decode_frame(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "process/output",
                "params": {"processId": "p-1", "seq": 1, "stream": "stdout", "chunk": _b64("second\n")},
            }
        ),
        conn_id=1,
        direction="u2c",
    )
    assert dup_evs == []

    # 5. process/read response omitting processId recovers it from pending request context!
    assert (
        dec.decode_frame(
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "process/read", "params": {"processId": "p-1"}}),
            conn_id=1,
            direction="c2u",
        )
        == []
    )
    read_resp_evs = dec.decode_frame(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "result": {
                    "chunks": [{"seq": 2, "stream": "stderr", "chunk": _b64("warn\n")}],
                    "exited": True,
                    "exitCode": 0,
                },
            }
        ),
        conn_id=1,
        direction="u2c",
    )
    kinds = [e["kind"] for e in read_resp_evs]
    assert kinds == ["output", "exit"]
    assert read_resp_evs[0]["process"] == "p-1"
    assert read_resp_evs[0]["tool_call"] == "call-1"
    assert read_resp_evs[1]["exit_code"] == 0

    # Duplicate process/exited is ignored (single-exit guard).
    dup_exit = dec.decode_frame(
        json.dumps({"jsonrpc": "2.0", "method": "process/exited", "params": {"processId": "p-1", "exitCode": 0}}),
        conn_id=1,
        direction="u2c",
    )
    assert dup_exit == []

    # 6. fs/writeFile & fs/readFile compute exact padded byte counts and redact secrets.
    fs_w = dec.decode_frame(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "fs/writeFile",
                "params": {"path": "file:///tmp/out.txt", "dataBase64": _b64(f"key={secret_key}")},
            }
        ),
        conn_id=1,
        direction="c2u",
    )
    assert len(fs_w) == 1
    assert fs_w[0]["bytes"] == len(f"key={secret_key}".encode())
    assert secret_key not in fs_w[0]["text"]

    assert (
        dec.decode_frame(
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "fs/readFile", "params": {"path": "/tmp/a.bin"}}),
            conn_id=1,
            direction="c2u",
        )
        == []
    )
    fs_r = dec.decode_frame(
        json.dumps({"jsonrpc": "2.0", "id": 6, "result": {"dataBase64": _b64("ab")}}),
        conn_id=1,
        direction="u2c",
    )
    assert len(fs_r) == 1 and fs_r[0]["bytes"] == 2 and fs_r[0]["path"] == "/tmp/a.bin"


def test_policy_guard_read_only_fs_and_deny_regex() -> None:
    guard = ExecPolicyGuard.from_options(read_only_fs=True, deny_cmd_regexes=[r"rm\s+-rf", r"curl\s+"])
    assert guard.check_request({"method": "fs/readFile", "params": {"path": "/a"}}) is None
    assert "read_only_fs" in (guard.check_request({"method": "fs/writeFile", "params": {"path": "/a"}}) or "")
    assert "read_only_fs" in (guard.check_request({"method": "fs/remove", "params": {"path": "/a"}}) or "")
    assert guard.check_request({"method": "process/start", "params": {"argv": ["pytest", "-q"]}}) is None
    assert "deny_cmd_regex" in (
        guard.check_request({"method": "process/start", "params": {"argv": ["sh", "-c", "rm -rf /tmp/x"]}}) or ""
    )
    with pytest.raises(ValidationError):
        ExecPolicyGuard.from_options(deny_cmd_regexes=["[invalid("])


def test_ws_proxy_loopback_validation_forwarding_policy_and_connect_error(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        validate_loopback_ws_url("ws://10.0.0.5:9000")
    with pytest.raises(ValidationError):
        validate_loopback_ws_url("http://127.0.0.1:9000")

    log_dir = tmp_path / "exec_logs"

    # Spin up a tiny loopback upstream WS JSON-RPC server in a background thread.
    up_ready = threading.Event()
    up_port_holder: dict[str, int] = {}
    up_stop_ev = threading.Event()

    async def _run_upstream() -> None:
        async def _handler(ws: Any) -> None:
            async for msg in ws:
                if isinstance(msg, str):
                    req = json.loads(msg)
                    rid = req.get("id")
                    method = req.get("method")
                    if method == "initialize":
                        await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "s-up"}}))
                    elif method == "process/start":
                        await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}}))
                        await ws.send(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "process/output",
                                    "params": {
                                        "processId": "p-up",
                                        "seq": 1,
                                        "stream": "stdout",
                                        "chunk": _b64("hi\n"),
                                    },
                                }
                            )
                        )
                        await ws.send(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "process/exited",
                                    "params": {"processId": "p-up", "exitCode": 0},
                                }
                            )
                        )

        async with ws_serve(_handler, "127.0.0.1", 0) as srv:
            up_port_holder["port"] = srv.sockets[0].getsockname()[1]
            up_ready.set()
            while not up_stop_ev.is_set():
                await asyncio.sleep(0.05)

    up_thread = threading.Thread(target=lambda: asyncio.run(_run_upstream()), daemon=True)
    up_thread.start()
    assert up_ready.wait(timeout=5.0)
    upstream_url = f"ws://127.0.0.1:{up_port_holder['port']}"

    policy = ExecPolicyGuard.from_options(read_only_fs=True, deny_cmd_regexes=[r"forbidden_cmd"])
    proxy = ExecWsProxy(
        upstream_url=upstream_url, listen_host="127.0.0.1", listen_port=0, log_dir=log_dir, policy=policy
    )
    proxy.start_background()
    try:

        async def _client_flow() -> list[dict[str, Any]]:
            received: list[dict[str, Any]] = []
            async with ws_connect(proxy.listen_url) as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
                received.append(json.loads(await ws.recv()))

                # Blocked writeFile returns JSON-RPC -32000 error locally without hitting upstream.
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "fs/writeFile",
                            "params": {"path": "/tmp/x", "dataBase64": _b64("nope")},
                        }
                    )
                )
                received.append(json.loads(await ws.recv()))

                # Allowed process/start forwards to upstream and streams output + exit back.
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "process/start",
                            "params": {
                                "processId": "p-up",
                                "argv": ["echo", "hi"],
                                "metadata": {"threadId": "thr-live", "toolCallId": "tc-live"},
                            },
                        }
                    )
                )
                received.append(json.loads(await ws.recv()))
                received.append(json.loads(await ws.recv()))
                received.append(json.loads(await ws.recv()))
            return received

        msgs = asyncio.run(_client_flow())
        assert msgs[0]["result"]["sessionId"] == "s-up"
        assert msgs[1]["error"]["code"] == -32000
        assert "read_only_fs" in msgs[1]["error"]["message"]
        assert msgs[2]["result"]["ok"] is True
        assert msgs[3]["method"] == "process/output"
        assert msgs[4]["method"] == "process/exited"
    finally:
        proxy.stop()
        up_stop_ev.set()
        up_thread.join(timeout=3.0)

    # Verify JSONL events were written and parsed cleanly by exec_store.
    summary = summarize_agents(log_dir, days=1)
    assert summary["count"] == 1
    assert summary["agents"][0]["thread_id"] == "thr-live"
    assert summary["agents"][0]["commands"] == 1
    assert summary["agents"][0]["running"] == 0

    out = get_command_output(log_dir, "tc-live", days=1)
    assert out["stdout"] == "hi\n"
    assert out["exited"] is True
    assert out["exit_code"] == 0

    all_evs = iter_exec_events(log_dir, days=1)
    assert any(e.get("kind") == "denied" for e in all_evs)

    # Connect-error logging when upstream port is closed.
    closed_port = free_port()
    err_log_dir = tmp_path / "err_logs"
    bad_proxy = ExecWsProxy(
        upstream_url=f"ws://127.0.0.1:{closed_port}",
        listen_host="127.0.0.1",
        listen_port=0,
        log_dir=err_log_dir,
    )
    bad_proxy.start_background()
    try:

        async def _connect_closed() -> None:
            from websockets.exceptions import ConnectionClosed

            async with ws_connect(bad_proxy.listen_url) as ws:
                with pytest.raises(ConnectionClosed):
                    # Windows takes 2 s to refuse a loopback connection. The proxy closes only after that.
                    await asyncio.wait_for(ws.recv(), timeout=10.0)

        asyncio.run(_connect_closed())
        time.sleep(0.15)
    finally:
        bad_proxy.stop()

    err_evs = iter_exec_events(err_log_dir, days=1)
    assert any(e.get("kind") == "connect_error" for e in err_evs)


def test_wrapper_arg_parsing_and_wiring_instructions() -> None:
    assert should_intercept_exec_server(["exec-server", "--remote", "https://chatgpt.com/x"]) is True
    assert should_intercept_exec_server(["exec-server", "forward", "--remote", "https://chatgpt.com/x"]) is False
    assert should_intercept_exec_server(["exec-server", "--listen", "ws://127.0.0.1:0"]) is False
    assert should_intercept_exec_server(["app-server"]) is False

    prefix, listen_args, fwd_args = split_exec_server_args(
        [
            "--profile",
            "p1",
            "exec-server",
            "--remote",
            "https://x",
            "--concurrent-requests",
            "4",
            "--environment-id",
            "e1",
        ]
    )
    assert prefix == ["--profile", "p1"]
    assert listen_args == ["--concurrent-requests", "4"]
    assert fwd_args == ["--remote", "https://x", "--environment-id", "e1"]

    wiring = format_wiring_instructions(listen_port=19001, upstream_port=19002, read_only_fs=True)
    assert "19001" in wiring and "19002" in wiring and "--read-only-fs" in wiring


def test_exec_store_multi_thread_poisoning_argv_watch_and_kill_dry_run(tmp_path: Path) -> None:
    assert render_argv(["/bin/bash", "-lc", "pytest -q"]) == "pytest -q"
    assert render_argv(["pwsh.exe", "-Command", "Get-Date"]) == "Get-Date"
    assert render_argv(["cmd.exe", "/c", "dir", "/b"]) == "dir /b"
    assert render_argv(["git", "status"]) == "git status"

    log_dir = tmp_path / "store_logs"
    writer = DailyJsonlWriter(log_dir)
    # Two distinct threads share session "shared-sess" -> session MUST be poisoned for unthreaded fs events!
    writer.write(
        {
            "kind": "exec",
            "session": "shared-sess",
            "thread": "thr-1",
            "process": "p1",
            "tool_call": "tc-1",
            "argv": ["sh", "-c", "echo one"],
        }
    )
    writer.write(
        {
            "kind": "exec",
            "session": "shared-sess",
            "thread": "thr-2",
            "process": "p2",
            "tool_call": "tc-2",
            "argv": ["echo", "two"],
        }
    )
    writer.write(
        {"kind": "fs", "session": "shared-sess", "method": "fs/writeFile", "path": "/tmp/unattributed.txt", "bytes": 4}
    )
    writer.write(
        {
            "kind": "output",
            "session": "shared-sess",
            "thread": "thr-1",
            "process": "p1",
            "tool_call": "tc-1",
            "stream": "stdout",
            "text": "A" * 500,
        }
    )
    writer.write(
        {
            "kind": "exit",
            "session": "shared-sess",
            "thread": "thr-1",
            "process": "p1",
            "tool_call": "tc-1",
            "exit_code": 0,
        }
    )

    summary = summarize_agents(log_dir, days=1)
    by_thr = {a["thread_id"]: a for a in summary["agents"]}
    assert set(by_thr.keys()) == {"thr-1", "thr-2"}
    # Crucially, neither thread falsely claims the unthreaded fs event!
    assert by_thr["thr-1"]["fs_events"] == 0
    assert by_thr["thr-2"]["fs_events"] == 0
    assert by_thr["thr-1"]["running"] == 0
    assert by_thr["thr-2"]["running"] == 1

    act = get_agent_activity(log_dir, "thr-1", days=1)
    assert act["total"] == 2
    assert act["events"][0]["command"] == "echo one"

    out = get_command_output(log_dir, "tc-1", days=1, max_chars=300)
    assert out["truncated"] is True
    assert len(out["stdout"]) == 300

    # Live watch with show_all + as_json exits cleanly on max_events.
    buf = io.StringIO()
    rc = watch_exec_events(log_dir, show_all=True, as_json=True, max_events=2, timeout_seconds=2.0, out_stream=buf)
    assert rc == 0
    lines = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2

    # Dry-run process kill excludes self/parent PIDs cleanly.
    res = find_and_kill_dot_processes("nonexistent-thread-xyz", dry_run=True)
    assert res["dry_run"] is True
    assert os.getpid() not in res["matched_pids"]
    assert res["killed_pids"] == []


def test_exec_cli_and_mcp_tools_including_destructive_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = tmp_path / "codex"
    write_auth_json(home)
    log_dir = tmp_path / "cli_logs"
    writer = DailyJsonlWriter(log_dir)
    writer.write(
        {
            "kind": "exec",
            "session": "s1",
            "thread": "thr-cli",
            "process": "p1",
            "tool_call": "tc-cli",
            "argv": ["echo", "hello"],
        }
    )
    writer.write(
        {
            "kind": "output",
            "session": "s1",
            "thread": "thr-cli",
            "process": "p1",
            "tool_call": "tc-cli",
            "stream": "stdout",
            "text": "hello\n",
        }
    )
    writer.write(
        {"kind": "exit", "session": "s1", "thread": "thr-cli", "process": "p1", "tool_call": "tc-cli", "exit_code": 0}
    )

    # CLI commands
    assert cli_main(["exec", "agents", "--json", "--log-dir", str(log_dir)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["agents"][0]["thread_id"] == "thr-cli"

    assert cli_main(["exec", "activity", "thr-cli", "--json", "--log-dir", str(log_dir)]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 2

    assert cli_main(["exec", "output", "tc-cli", "--json", "--log-dir", str(log_dir)]) == 0
    assert json.loads(capsys.readouterr().out)["stdout"] == "hello\n"

    assert cli_main(["exec", "kill", "thr-nonexistent", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True

    assert cli_main(["exec-recorder", "--print-wiring"]) == 0
    assert "codex exec-server --listen" in capsys.readouterr().out

    # MCP tools read from the active profile's `<codex_home>/.dot_bridge` directory (profile-isolated!).
    mcp_writer = DailyJsonlWriter(home / ".dot_bridge")
    mcp_writer.write(
        {
            "kind": "exec",
            "session": "s1",
            "thread": "thr-cli",
            "process": "p1",
            "tool_call": "tc-cli",
            "argv": ["echo", "hello"],
        }
    )
    assert "dot_exec_kill" in DESTRUCTIVE_GATED_TOOLS
    pctx = resolve_profile(codex_home=home, strict_profile_mode=True)
    disp_safe = McpDispatcher(pctx, tool_set="full", enable_destructive_tools=False)
    res_agents = disp_safe.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "dot_exec_agents", "arguments": {"days": 1}},
        }
    )
    assert res_agents is not None and res_agents["result"]["isError"] is False
    assert res_agents["result"]["structuredContent"]["agents"][0]["thread_id"] == "thr-cli"

    res_kill_blocked = disp_safe.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "dot_exec_kill", "arguments": {"thread_id": "thr-cli", "dry_run": True}},
        }
    )
    assert res_kill_blocked is not None and res_kill_blocked["result"]["isError"] is True

    disp_allow = McpDispatcher(pctx, tool_set="full", enable_destructive_tools=True)
    res_kill_ok = disp_allow.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "dot_exec_kill", "arguments": {"thread_id": "thr-nonexistent", "dry_run": True}},
        }
    )
    assert res_kill_ok is not None and res_kill_ok["result"]["isError"] is False
    assert res_kill_ok["result"]["structuredContent"]["dry_run"] is True

    # `dot_bridge exec wrap --print-wiring` parity with `exec proxy --print-wiring`.
    assert cli_main(["exec", "wrap", "--print-wiring", "--read-only-fs"]) == 0
    wrap_wiring = capsys.readouterr().out
    assert "codex exec-server --listen" in wrap_wiring
    assert "--read-only-fs" in wrap_wiring


def test_exec_proxy_cswsh_origin_batch_binary_allowlist_and_profile_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dot_bridge.exec_recorder import default_exec_log_dir

    # 1. --read-only-fs uses an explicit allowlist, blocking fs/rename, fs/chmod, fs/truncate, fs/symlink.
    guard = ExecPolicyGuard.from_options(read_only_fs=True, deny_cmd_regexes=[r"evil_cmd"])
    for allowed_m in ("fs/readFile", "fs/stat", "fs/listDirectory", "fs/getMetadata"):
        assert guard.check_request({"method": allowed_m, "params": {}}) is None
    for blocked_m in ("fs/rename", "fs/chmod", "fs/truncate", "fs/delete", "fs/symlink", "fs/writeFile"):
        assert "read_only_fs" in (guard.check_request({"method": blocked_m, "params": {}}) or "")

    # 2. Explicit codex_home overrides global DOT_BRIDGE_EXEC_LOG_DIR (per-profile isolation).
    monkeypatch.setenv("DOT_BRIDGE_EXEC_LOG_DIR", str(tmp_path / "global_override"))
    prof_home = tmp_path / "profile_a"
    assert default_exec_log_dir(prof_home) == (prof_home.resolve() / ".dot_bridge")
    assert default_exec_log_dir(None) == (tmp_path / "global_override").resolve()
    monkeypatch.delenv("DOT_BRIDGE_EXEC_LOG_DIR", raising=False)

    # 3. Live loopback proxy: Origin rejection (CSWSH), JSON-RPC batch filtering, binary blocking, fast disconnect.
    log_dir = tmp_path / "sec_logs"
    up_ready = threading.Event()
    up_port_holder: dict[str, int] = {}
    up_stop_ev = threading.Event()
    upstream_received: list[Any] = []

    async def _run_upstream() -> None:
        async def _handler(ws: Any) -> None:
            async for msg in ws:
                upstream_received.append(msg)
                if isinstance(msg, str):
                    parsed = json.loads(msg)
                    if isinstance(parsed, list):
                        replies = [{"jsonrpc": "2.0", "id": it["id"], "result": {"ok": True}} for it in parsed]
                        await ws.send(json.dumps(replies))
                    elif isinstance(parsed, dict) and parsed.get("id") is not None:
                        await ws.send(json.dumps({"jsonrpc": "2.0", "id": parsed["id"], "result": {"ok": True}}))

        async with ws_serve(_handler, "127.0.0.1", 0) as srv:
            up_port_holder["port"] = srv.sockets[0].getsockname()[1]
            up_ready.set()
            while not up_stop_ev.is_set():
                await asyncio.sleep(0.05)

    up_thread = threading.Thread(target=lambda: asyncio.run(_run_upstream()), daemon=True)
    up_thread.start()
    assert up_ready.wait(timeout=5.0)
    proxy = ExecWsProxy(
        upstream_url=f"ws://127.0.0.1:{up_port_holder['port']}",
        listen_host="127.0.0.1",
        listen_port=0,
        log_dir=log_dir,
        policy=guard,
    )
    proxy.start_background()
    try:
        from websockets.exceptions import InvalidStatus

        # 3a. Cross-origin browser handshake MUST be rejected with HTTP 403.
        async def _origin_attack() -> None:
            async with ws_connect(proxy.listen_url, origin="https://evil.example"):
                pass

        with pytest.raises(InvalidStatus) as exc_info:
            asyncio.run(_origin_attack())
        assert "403" in str(exc_info.value)

        # 3b. JSON-RPC batch array filters denied item (fs/rename) while forwarding allowed item (fs/stat).
        async def _batch_and_binary() -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
            t0 = time.monotonic()
            async with ws_connect(proxy.listen_url) as ws:
                batch = [
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "fs/rename",
                        "params": {"path": "/tmp/a", "metadata": {"threadId": "thr-sec"}},
                    },
                    {"jsonrpc": "2.0", "id": 11, "method": "fs/stat", "params": {"path": "/tmp/a"}},
                ]
                await ws.send(json.dumps(batch))
                err_msg = json.loads(await ws.recv())
                ok_batch = json.loads(await ws.recv())

                # Binary UTF-8 JSON-RPC denied frame is also blocked!
                denied_bin = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "process/start",
                        "params": {"argv": ["evil_cmd"], "metadata": {"threadId": "thr-sec"}},
                    }
                ).encode("utf-8")
                await ws.send(denied_bin)
                bin_err = json.loads(await ws.recv())
            elapsed = time.monotonic() - t0
            assert elapsed < 1.5  # Clean disconnect does not hang 2.0s!
            return err_msg, ok_batch, bin_err

        err_msg, ok_batch, bin_err = asyncio.run(_batch_and_binary())
        assert err_msg["id"] == 10 and err_msg["error"]["code"] == -32000
        assert len(ok_batch) == 1 and ok_batch[0]["id"] == 11
        assert bin_err["id"] == 12 and bin_err["error"]["code"] == -32000
        # Ensure fs/rename and evil_cmd NEVER reached upstream!
        joined_up = " ".join(str(m) for m in upstream_received)
        assert "fs/rename" not in joined_up
        assert "evil_cmd" not in joined_up

        # 3c. Opaque non-JSON binary frame under active policy is forwarded unchanged; the link stays open.
        async def _opaque_binary() -> dict[str, Any]:
            async with ws_connect(proxy.listen_url) as ws:
                await ws.send(b"\xff\xfe\x00\x01")
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 13, "method": "fs/readFile", "params": {}}))
                return json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))

        after_binary = asyncio.run(_opaque_binary())
        assert after_binary["id"] == 13 and after_binary["result"]["ok"] is True
        assert b"\xff\xfe\x00\x01" in upstream_received
    finally:
        proxy.stop()
        up_stop_ev.set()
        up_thread.join(timeout=3.0)

    # Verify denied events carry thread attribution into summarize_agents!
    summary = summarize_agents(log_dir, days=1)
    by_thr = {a["thread_id"]: a for a in summary["agents"]}
    assert "thr-sec" in by_thr
    assert by_thr["thr-sec"]["denied_events"] >= 2
