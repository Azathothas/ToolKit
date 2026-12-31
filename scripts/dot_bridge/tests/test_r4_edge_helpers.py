# SPDX-License-Identifier: 0BSD
import ast
import http.client
import json
import os
import shutil
import subprocess
import time
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest
from provider_harness import WORKER_CATALOG, Harness
from test_operator_helpers import worker_result

from dot_bridge import acceptance, http_server, log_review, mcp_probe, remote_mcp, watch_codex
from dot_bridge.errors import ValidationError


@pytest.mark.parametrize("as_json", [True, False])
def test_normalized_previews(tmp_path, capsys, as_json):
    p = tmp_path / "one"
    q = tmp_path / "two"
    events = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Bearer\u00a0sampleHidden"}},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "token\u200b=sampleHidden"}},
        {"type": "error", "message": "Authorization: Bearer sampleHidden"},
        {"type": "error", "message": "a." * 20000 + "opaque" + "x" * 40},
    ]
    p.write_text("\n".join(map(json.dumps, events)))
    q.write_text(json.dumps({"type": "error", "message": "next stream"}))
    watch_codex.watch([p, q], once=True, as_json=as_json)
    out = capsys.readouterr().out
    assert "sampleHidden" not in out and "next stream" in out
    assert "opaque" not in watch_codex._short("prefix.opaque" + "x" * 40, 20)


def test_dotted_preview_scaling():
    """Compare work done by the preview thread across an eightfold increase in input."""
    if os.name == "nt":
        # Windows accounts thread time in ticks longer than a short preview. Count its CPU cycles instead.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentThread.restype = wintypes.HANDLE
        thread = kernel.GetCurrentThread()
        cycles = ctypes.c_ulonglong()
        query = kernel.QueryThreadCycleTime
        query.argtypes = (wintypes.HANDLE, ctypes.POINTER(ctypes.c_ulonglong))

        def clock():
            if not query(thread, ctypes.byref(cycles)):
                raise ctypes.WinError(ctypes.get_last_error())
            return cycles.value
    else:
        clock = time.thread_time_ns

    def spent(size):
        text = "a." * size
        start = clock()
        watch_codex._short(text)
        return clock() - start

    watch_codex._short("a.")  # Compile the patterns outside both measurements.
    short = spent(500)
    assert spent(4000) < 40 * short


def test_log_labels(tmp_path):
    secret = "ghp_" + "a" * 36
    path = tmp_path / "access"
    path.write_text(json.dumps({"error_code": secret}))
    assert log_review.gateway_summary(path, None)["errors"] == {"other": 1}
    assert log_review._warning_type(f"[{secret}] x") == "other"
    assert log_review._category("codex_core::session", tracing=True) == "codex_core::session"
    assert log_review._category("a/b") == "other"


def test_probe_reflection_and_version():
    def inspect(name):
        peer = Mock()
        peer.client.headers = {"Mcp-Session-Id": "sampleSession"}
        peer.request.side_effect = [
            {"protocolVersion": "2025-06-18", "serverInfo": {"name": name, "version": "0.1.0"}},
            {},
            {"tools": [{"name": "bridge_capabilities"}]},
        ]
        peer.tool.return_value = {"defaults": {"model": "ghp_" + "a" * 36}}
        return mcp_probe._inspect(peer, False)

    result = inspect("dot-bridge")
    assert result["version"] == "0.1.0" and result["capabilities"]["defaults"]["model"] is None
    with pytest.raises(ValidationError, match="reflected"):
        inspect("sampleSession")


@pytest.mark.parametrize("route", ["dot_worker", "dot_coordinator", "dot_worker_shared", "unknown"])
def test_probe_route_before_marker(route):
    marker = "REMOTE_OK"

    def tool(action, **args):
        if action == "worker_spawn":
            return dict(name=args["name"], turn=1, status="running", model="alpha", effort="high")
        if action == "worker_wait":
            return {"ready": [dict(name=args["names"][0], turn=1, status="completed")]}
        if action == "worker_result":
            assert args["verbose"] and args["turn"] == 1
            if route == "unknown":
                return dict(name=args["name"], turn=1, status="completed", text=marker)
            result = worker_result(args["name"], "alpha", "high", route=route, marker=marker)
            if route == "dot_coordinator":
                result.update(text="Room fallback warning\nREMOTE_OK", guarantees={"model": False, "effort": False})
            return result
        return {"status": "closed", "remote_archive": "confirmed"}

    peer = Mock(tool=tool, progress=0)
    summary = mcp_probe._spawn(peer)
    assert summary["archive"] == "confirmed"
    assert summary["verified"] == (route == "dot_worker")
    assert (summary["status"] == "degraded") == (route != "dot_worker")
    if route in ("dot_coordinator", "dot_worker_shared"):
        assert summary["fallback"] is True and summary["route"] == route
    if route == "dot_worker":
        marker = "wrong"
        with pytest.raises(ValidationError, match="marker"):
            mcp_probe._spawn(peer)


@pytest.mark.parametrize("case", ["fork", "fallback", "failed", "wrong_model", "unverified"])
def test_mcp_cycle_requires_proof(tmp_path, monkeypatch, case):
    def request(method, params, **kwargs):
        if method == "initialize":
            return {"protocolVersion": "2025-06-18"}
        if method == "tools/list":
            return {"tools": [{"name": name} for name in mcp_probe._AGENT_TOOLS]}
        action = params["name"]
        args = params["arguments"]
        if action == "worker_spawn":
            assert args["model"] == "alpha" and args["effort"] == "high"
            return {
                "structuredContent": dict(name=args["name"], turn=1, status="running", model="alpha", effort="high")
            }
        if action == "worker_wait":
            status = "failed" if case == "failed" else "completed"
            return {"structuredContent": {"ready": [dict(name=args["names"][0], turn=1, status=status)]}}
        if action == "worker_result":
            assert args["verbose"] and args["turn"] == 1
            name = args["name"]
            marker = name.removeprefix("acceptance-")
            marker = f"=== FILE: probe.txt ===\n{marker}\n=== END FILE ==="
            route = "dot_coordinator" if case == "fallback" else "dot_worker"
            row = worker_result(name, "alpha", "high", route=route, marker=marker)
            worker = row["settings"]["confirmed"][name]
            if case == "fallback":
                row["guarantees"] = {"model": False, "effort": False}
            if case == "failed":
                row["status"] = "failed"
            if case == "wrong_model":
                worker["model"] = "other"
            if case == "unverified":
                worker["effort_evidence"] = "requested"
            return {"content": [{"text": marker}], "structuredContent": row}
        assert action == "worker_close"
        return {"structuredContent": {"status": "closed", "remote_archive": "confirmed"}}

    monkeypatch.setattr(acceptance, "StdioRpc", lambda *a, **kw: Mock(request=request))
    monkeypatch.setattr(acceptance, "ACCEPTANCE_ROOT", tmp_path / "acc")
    report = acceptance.Report()
    acceptance._mcp(report, tmp_path, live=True, model="alpha", effort="high", timeout=2)
    checks = {c.check: c for c in report.checks}
    assert checks["live_agent_cycle"].ok is (case == "fork")
    assert checks["worker_close"].ok
    if case == "fallback":
        assert "fallback=True" in checks["live_agent_cycle"].detail


@pytest.mark.skipif(not shutil.which("pwsh"), reason="PowerShell 7 required")
def test_remote_plan_powershell_arguments_round_trip(monkeypatch):
    monkeypatch.setattr(remote_mcp, "os", Mock(name="windows"))
    remote_mcp.os.name = "nt"
    paths = [f"C:\\O{quote}Brien\\a $name; # folder" for quote in "'\u2018\u2019\u201a\u201b"]
    # Without a console, pwsh writes stdout in the OEM code page, which turns curly quotes into
    # other characters; force UTF-8 so the test checks quoting rather than the caller's code page.
    script = "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
    script += "function Capture { ConvertTo-Json -Compress -InputObject $args }\nCapture "
    script += " ".join(remote_mcp._quote(path) for path in paths)
    proc = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, check=True
    )
    assert json.loads(proc.stdout.decode("utf-8")) == paths


def test_remote_install_tunnel_repeat_and_conflict(tmp_path, monkeypatch, capsys):
    from dot_bridge.agent_spec import SKILL_PATH, skill_stamp

    token = "a" * 64
    h = Harness(tmp_path, principals=http_server.parse_token_specs([token]))
    h.bundle.backend.get_wham_models.return_value = {"models": WORKER_CATALOG}
    import ssl

    tls_dir = tmp_path / "tls"
    remote_mcp._prepare_tls(tls_dir)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tls_dir / "server.pem", tls_dir / "server.key")
    h.server.socket = context.wrap_socket(h.server.socket, server_side=True)

    monkeypatch.setattr(remote_mcp, "_port_free", lambda _: True)
    # The generated program normally runs in its own process.
    monkeypatch.setattr("os.umask", lambda _mask: 0)
    machine = tmp_path / "remote user's home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: machine))

    def script(home):
        plan = remote_mcp.plan(tmp_path / home, "a@host", h.server.server_port, prepare=False)
        assert token not in json.dumps(plan)
        assert "SKILL.md" in plan["transfer"] and "relay.py" in plan["tunnel"]
        source = plan["remote_setup"].split("<<'BRIDGE_SETUP' &&\n")[1].split("\nBRIDGE_SETUP")[0]
        args = ast.literal_eval(ast.parse(source).body[-1].value.args[0])
        stage = ast.literal_eval(ast.parse(source).body[-1].value.args[1])
        return machine / args, stage, source

    def stage(directory, name, credential):
        path = directory / name
        path.mkdir(parents=True)
        (path / "ca.pem").write_bytes((tls_dir / "ca.pem").read_bytes())
        (path / "token").write_text(credential)
        (path / "SKILL.md").write_bytes(SKILL_PATH.read_bytes())

    try:
        a, s, code = script("a")
        b, other, wrong = script("b")
        assert a != b
        stage(a, s, token)
        exec(code, {})
        skill = a / "skills/dot-bridge/SKILL.md"
        assert skill_stamp([skill]) == skill_stamp()
        cfg = tomllib.loads((a / "config.toml").read_text())
        assert cfg["model_providers"]["dot_bridge"]["auth"]["args"] == [f"{machine}/{a.name}/token"]
        assert cfg["mcp_servers"]["dot_bridge"]["required"]
        helper = a / "mcp-headers.sh"
        assert Path(cfg["mcp_servers"]["dot_bridge"]["http_headers_helper"]) == helper
        assert token.encode() not in helper.read_bytes()
        # Upgrade an installed home without another transfer.
        (a / "config.toml").write_text('[mcp_servers.dot_bridge]\nbearer_token_env_var = "DOT_BRIDGE_HTTP_TOKEN"\n')
        helper.write_text("obsolete")
        helper.chmod(0o600)
        exec(code, {})
        assert tomllib.loads((a / "config.toml").read_text()) == cfg
        if os.name == "posix":
            assert helper.stat().st_mode & 0o7777 == 0o700
        if os.name == "posix" or shutil.which("sh"):
            command = [str(helper)] if os.name == "posix" else ["sh", str(helper)]
            for current in ("b" * 64, token):
                (a / "token").write_text(current)
                result = subprocess.run(command, capture_output=True, check=True)
                assert json.loads(result.stdout) == {"Authorization": "Bearer " + current}
                assert not result.stderr
        before = {p: p.stat().st_mtime_ns for p in (a / "token", a / "catalog.json", a / "config.toml", skill, helper)}
        exec(code, {})
        repeat, new_stage, again = script("a")
        assert repeat == a and new_stage != s
        stage(a, new_stage, token)
        exec(again, {})
        assert before == {p: p.stat().st_mtime_ns for p in before}
        # Replace the checked entry after the tunnel challenge, before install.
        outside = tmp_path / "outside"
        outside.write_bytes(helper.read_bytes())
        outside.chmod(0o600)
        outside_mode = outside.stat().st_mode
        close = http.client.HTTPConnection.close
        swapped = False

        def swap_on_close(conn):
            nonlocal swapped
            close(conn)
            if conn.port == h.server.server_port and not swapped:
                swapped = True
                helper.unlink()
                try:
                    helper.symlink_to(outside)
                except OSError as exc:
                    if getattr(exc, "winerror", None) != 1314:
                        raise
                    os.link(outside, helper)  # Windows without symbolic link privileges

        with monkeypatch.context() as patch:
            patch.setattr(http.client.HTTPConnection, "close", swap_on_close)
            exec(code, {})
        assert swapped and not helper.is_symlink() and not helper.samefile(outside)
        assert outside.stat().st_mode == outside_mode and outside.read_bytes() == helper.read_bytes()
        if os.name == "posix":
            assert helper.stat().st_mode & 0o7777 == 0o700
        stage(b, other, "b" * 64)
        with pytest.raises(SystemExit, match="mismatch"):
            exec(wrong, {})
        assert not (b / "token").exists() and not (b / "config.toml").exists()
        skill.write_text("owned")
        stage(a, s, token)
        with pytest.raises(SystemExit, match="differs"):
            exec(code, {})
        assert skill.read_text() == "owned" and token not in capsys.readouterr().out
    finally:
        h.stop()
