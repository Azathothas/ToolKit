# SPDX-License-Identifier: 0BSD
import ast
import json
import re
import sqlite3
import tomllib
from contextlib import closing

import httpx
import pytest

from dot_bridge import remote_mcp
from dot_bridge.agent_spec import worker_tool
from dot_bridge.cli import main
from dot_bridge.watch_codex import Stream


def test_watch_multiple_logs_and_redaction(tmp_path, capsys):
    first, second = tmp_path / "one.jsonl", tmp_path / "two.jsonl"
    events = [
        {"type": "item.started", "item": {"type": "command_execution", "command": "bridge --token hidden-value"}},
        {
            "type": "item.completed",
            "item": {"type": "command_execution", "exit_code": 0, "aggregated_output": "private"},
        },
        {
            "type": "item.completed",
            "item": {"type": "file_change", "changes": [{"kind": "add", "path": "private/code.py"}]},
        },
        {"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "worker_wait", "arguments": "private"}},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "checking dependencies"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "done", "id": "private"}},
        {"type": "turn.completed", "usage": {"input_tokens": 7, "cached_input_tokens": 2, "output_tokens": 4}},
    ]
    first.write_text("\n".join(map(json.dumps, events)))
    second.write_text('noise\nnull\n{"type":"turn.failed","error":{"message":"Bearer hidden-value"}}')
    assert main(["watch-codex", str(first), str(second), "--once"]) == 0
    out = capsys.readouterr().out
    assert "hidden-value" not in out and "private" not in out
    for phrase in (
        "one.jsonl",
        "two.jsonl",
        "exit 0",
        "add code.py",
        "worker_wait",
        "dependencies",
        "agent_message done",
        "input=7 cached=2 output=4",
        "ERROR",
    ):
        assert phrase in out


def test_watch_partial_utf8_and_truncate(tmp_path):
    file = tmp_path / "test.jsonl"
    source = Stream(file)
    assert list(source.read(False)) == []
    data = '{"type":"item.completed","item":{"type":"agent_message","text":"caf\u00c3\u00a9"}}\n'.encode()
    file.write_bytes(data[:-5])
    assert list(source.read(False)) == []
    with file.open("ab") as f:
        f.write(data[-5:])
    assert list(source.read(False)) == ["agent_message caf\u00c3\u00a9"]
    assert list(source.read(False)) == []
    file.write_bytes(b'{"type":"error","message":"oops"}\n')
    assert list(source.read(False)) == ["ERROR oops"]


def test_remote_plan_isolated_stable_and_loopback(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(remote_mcp, "_port_free", lambda port: port == 18444)
    args = ["--codex-home", str(tmp_path), "remote-mcp", "user@host", "--json"]
    assert main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["token_status"] == "preview" and plan["port"] == 18444
    assert not (tmp_path / ".dot_bridge").exists()
    assert "serve --host 127.0.0.1 --port 18444" in plan["serve"]
    assert "--mcp-tool-set workers" in plan["serve"] and "--token-file" in plan["serve"]
    assert "relay.py" in plan["tunnel"]
    assert "user@host 18444" in plan["tunnel"]
    shell = plan["remote_setup"]
    source = shell.split("<<'BRIDGE_SETUP' &&\n")[1].split("\nBRIDGE_SETUP")[0]
    install = ast.parse(source).body[-1].value
    assert install.func.id == "_install_remote"
    remote, stage, port, template, _, _, _, digest, _, _ = map(ast.literal_eval, install.args)
    assert digest == plan["documentation_sha256"]
    assert port == 18444 and re.fullmatch(r"\.dot-bridge-remote-18444-[0-9a-f]{24}", remote)
    assert f"user@host:{remote}/{stage}/token" in plan["transfer"]
    assert f'export CODEX_HOME="$HOME/{remote}"' in shell
    cfg = tomllib.loads(template.replace("$HOME", "/home/user"))
    provider = cfg["model_providers"]["dot_bridge"]
    assert provider["auth"]["command"] == "cat" and "env_key" not in provider
    assert provider["auth"]["args"] == [f"/home/user/{remote}/token"]
    assert cfg["model_catalog_json"] == f"/home/user/{remote}/catalog.json"
    assert provider["base_url"] == "https://127.0.0.1:18444/v1"
    mcp = cfg["mcp_servers"]["dot_bridge"]
    assert mcp["required"] and mcp["url"] == "https://127.0.0.1:18444/mcp"
    assert mcp["http_headers_helper"] == f"/home/user/{remote}/mcp-headers.sh"
    assert "bearer_token_env_var" not in mcp and "DOT_BRIDGE_HTTP_TOKEN" not in shell
    for status in ("created", "no change"):
        assert main(args + ["--prepare"]) == 0
        out = capsys.readouterr().out
        prepared = json.loads(out)
        assert prepared["token_status"] == status
        assert f'export CODEX_HOME="$HOME/{remote}"' in prepared["remote_setup"]
        path = next((tmp_path / ".dot_bridge").glob("*.token"))
        private = path.read_text()
        assert len(private) == 64 and private not in out
        if status == "created":
            stamp = path.stat().st_mtime_ns
        else:
            assert path.stat().st_mtime_ns == stamp
    assert main(args + ["--port", "18443"]) == 1
    assert main(["--codex-home", str(tmp_path), "remote-mcp", "bad;hostname"]) == 1


def test_logs_review_filters_each_source_and_hides_payloads(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    root = tmp_path / ".dot_bridge"
    root.mkdir()
    old, now = "2024-11-01T01:00:00Z", "2024-11-02T01:00:00Z"
    rows = [
        {"ts": old, "status": 401},
        {"ts": now, "status": 200, "route": "dot_worker", "billing": "dot", "req_id": "gateway-payload-canary"},
        {"ts": now, "status": 503, "error_code": "quota_error", "confirmed_effort": "unconfirmed"},
    ]
    (root / "gateway-access.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\nbroken\n")
    folder = tmp_path / "Packages/OpenAI.Codex_test/LocalCache/Local/Codex/Logs/2024/11/02"
    folder.mkdir(parents=True)
    (folder / "desktop.log").write_text(
        f"{old} warning [old] desktop-payload-canary\n{now} warning [git] desktop-payload-canary\n"
        f"{now} info Composer send blocked reasons=loading-local-config,caller-disabled desktop-payload-canary\n"
        f"{now} error ResizeObserver desktop-payload-canary\n"
    )
    with closing(sqlite3.connect(tmp_path / "logs_2.sqlite")) as db:
        db.execute("CREATE TABLE logs(ts INTEGER, level TEXT, target TEXT, feedback_log_body TEXT)")
        for stamp, level in ((old, "WARN"), (now, "WARN"), (now, "ERROR"), (now, "INFO")):
            db.execute(
                "INSERT INTO logs VALUES(unixepoch(?),?,'codex_core::session','database-payload-canary')",
                (stamp, level),
            )
        db.commit()
    assert main(["--codex-home", str(tmp_path), "logs", "review", "--since", "2024-11-02", "--json"]) == 0
    out = capsys.readouterr().out
    assert all(
        value not in out for value in ("gateway-payload-canary", "desktop-payload-canary", "database-payload-canary")
    )
    result = json.loads(out)
    gateway = result["gateway"]
    assert gateway["status"] == {"200": 1, "503": 1}
    assert gateway["errors"] == {"quota_error": 1}
    assert gateway["unconfirmed"] == 1 and gateway["malformed_lines"] == 1
    assert gateway["route"]["dot_worker"] == gateway["billing"]["dot"] == 1
    assert result["desktop"]["composer_blocks"] == {"caller-disabled,loading-local-config": 1}
    assert result["desktop"]["warnings"] == {"git": 1}
    assert result["desktop"]["errors"] == {"ResizeObserver": 1}
    assert result["codex"] == {k: {"codex_core::session": 1} for k in ("WARN", "ERROR")}


def test_missing_logs_do_not_create_database(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert main(["--codex-home", str(tmp_path), "logs", "review", "--since", "30m"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert all(data[key]["unavailable"] for key in ("gateway", "desktop", "codex"))
    assert not list(tmp_path.iterdir())


def worker_result(name, model, effort, *, route="dot_worker", marker="REMOTE_OK"):
    worker = {
        "route": route,
        "model": model,
        "model_accepted": True,
        "effort": effort,
        "effort_evidence": "thread_default",
        "status": "completed",
        "strategy": "fork",
        "billing_basis": "forked_dot_thread",
    }
    return {
        "name": name,
        "turn": 1,
        "status": "completed",
        "text": marker,
        "route": route,
        "fallback": route != "dot_worker",
        "settings": {"route": route, "confirmed": {name: worker}},
    }


@pytest.mark.parametrize("mode", ["inspect", "spawn", "failed"])
def test_mcp_probe_json_sse_cleanup(tmp_path, monkeypatch, capsys, mode):
    token = tmp_path / "token"
    token.write_text("synthetic-bearer\n")
    calls = []
    name = None

    def respond(request):
        nonlocal name
        data = json.loads(request.content)
        method, params = data["method"], data["params"]
        action = params.get("name", method)
        calls.append(action)
        assert request.headers["authorization"] == "Bearer synthetic-bearer"
        if method != "initialize":
            assert request.headers["Mcp-Session-Id"] == "private-session"
        if method == "notifications/initialized":
            assert "id" not in data
            return httpx.Response(202)

        def response(result):
            return {"jsonrpc": "2.0", "id": data["id"], "result": result}

        if method == "initialize":
            return httpx.Response(
                200,
                json=response({"protocolVersion": "2025-06-18", "serverInfo": {"name": "test"}}),
                headers={"Mcp-Session-Id": "private-session"},
            )
        if method == "tools/list":
            tools = [worker_tool(s) for s in ("capabilities", "spawn", "wait", "result", "close")]
            return httpx.Response(200, json=response({"tools": [{"name": t} for t in tools]}))
        args = params["arguments"]
        if action == "bridge_capabilities":
            result = {
                "defaults": {"model": "demo", "effort": {"value": "xhigh", "source": "server --default-effort"}},
                "fork_sources": 2,
                "private": "synthetic-bearer",
            }
        elif action == "worker_spawn":
            name = args["name"]
            result = {"name": name, "turn": 1, "status": "running", "model": "demo", "effort": "xhigh"}
        elif action == "worker_wait":
            assert args["names"] == [name] and params["_meta"]["progressToken"]
            ready = {"name": name, "turn": 1, "status": "completed"}
            final = response({"structuredContent": {"ready": [ready]}})
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text='data: {"method":"notifications/progress"}\n\ndata: ' + json.dumps(final) + "\n\n",
            )
        elif action == "worker_result":
            assert args["name"] == name and args["turn"] == 1 and args["verbose"]
            if mode == "failed":
                return httpx.Response(200, json=response({"isError": True, "content": [{"text": "synthetic-bearer"}]}))
            result = worker_result(name, "demo", "xhigh")
            result["settings"]["confirmed"][name]["private"] = "synthetic-bearer"
        else:
            assert action == "worker_close" and args["name"] == name
            result = {"status": "closed", "remote_archive": "confirmed"}
        return httpx.Response(200, json=response({"structuredContent": result}))

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    args = ["mcp-probe", "--url", "http://127.0.0.1:18000/mcp", "--token-file", str(token), "--json"]
    code = main(args + ([] if mode == "inspect" else ["--spawn"]))
    out = capsys.readouterr().out
    assert "synthetic-bearer" not in out and "private" not in out
    assert code == (1 if mode == "failed" else 0)
    assert calls[:4] == ["initialize", "notifications/initialized", "tools/list", "bridge_capabilities"]
    assert calls[4:] == ([] if mode == "inspect" else ["worker_spawn", "worker_wait", "worker_result", "worker_close"])
    if mode != "failed":
        defaults = json.loads(out)["capabilities"]["defaults"]
        assert defaults["effort"] == "xhigh" and defaults["effort_source"] == "server --default-effort"
    if mode == "spawn":
        worker = json.loads(out)["worker"]
        assert worker["verified"] is True
        assert worker["progress_notifications"] == 1 and worker["archive"] == "confirmed"
        assert (worker["route"], worker["model"], worker["effort"]) == ("dot_worker", "demo", "xhigh")
