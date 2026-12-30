# SPDX-License-Identifier: 0BSD
"""Regressions from the Claude Code managed-worker exercise."""

import json
import threading
import time

import pytest
from test_agent_tools import long_waits
from test_cloud_worker_env import ready_config
from test_fix_f import server, tool, wait_ready
from test_worker_plane import notif
from test_zero_setup import managed as managed

from dot_bridge import cloud_worker_env, input_staging


def test_stale_config_never_enters_queue(tmp_path, managed, monkeypatch):
    stale = ready_config(install_script="old")
    monkeypatch.setattr(cloud_worker_env.ConfigService, "find_named", lambda *args: [stale])
    d = server(tmp_path, managed)
    try:
        result = tool(d, "spawn", name="ci", environment="managed", prompt="test")
        assert result["structuredContent"]["error_code"] == "cloud_env_config_error"
        assert "dot_bridge configuration update" in result["content"][0]["text"]
        assert not d.team._path("ci").exists() and not managed.asb.forks
    finally:
        d.close()


def test_wait_preview_and_early_export_validation(tmp_path, managed):
    d = server(tmp_path, managed, result_root=tmp_path)
    gate = threading.Event()
    script = managed.asb.script
    body = "short\n" + "omitted" * 1000

    def answer(thread, turn, text):
        gate.wait(5)
        messages = script(thread, turn, text)
        messages[0] = notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=body)
        return messages

    managed.asb.script = answer
    try:
        tool(d, "spawn", name="slow", prompt="test")
        for args in ({"save_to": "C:/outside"}, {"extract_files": True, "dest": "../outside"}):
            refusal = tool(d, "result", name="slow", **args)
            assert refusal["structuredContent"]["error_code"] == "result_file_refused"
        gate.set()
        with long_waits(d):
            result = tool(d, "wait", names=["slow"], timeout=30, include_text=False, verbose=True)
        page = result["structuredContent"]["ready"][0]
        assert "text" not in page and "settings" in page and page["text_omitted"]
        assert page["first_line"] == "short" and "omittedomitted" not in json.dumps(result)
        assert page["total_chars"] == page["total_bytes"] == len(body)
        assert not tool(d, "result", name="slow", save_to="answer.txt")["isError"]
        assert (tmp_path / "answer.txt").read_text() == body
    finally:
        gate.set()
        d.close()


@pytest.mark.parametrize("interrupt", [False, True])
def test_blocked_write_has_deadline_and_interrupt(tmp_path, managed, monkeypatch, interrupt):
    from test_cloud_env import computers_backend

    managed.backend = computers_backend({"environment_id": "pc-env"})
    managed.asb.script = lambda *_: []
    release = threading.Event()
    entered = threading.Event()
    original = managed.asb.unary

    def blocked(method, *args, **kwargs):
        if method.endswith("/WriteFile"):
            entered.set()
            release.wait(45)
        return original(method, *args, **kwargs)

    monkeypatch.setattr(managed.asb, "unary", blocked)
    if not interrupt:
        monkeypatch.setattr(input_staging, "STEP_S", 0.6)
    d = server(tmp_path, managed)
    try:
        tool(d, "spawn", name="ci", prompt="go", environment="managed", files=[{"path": "f", "content": "hi"}])
        # The transfer runs on a different thread from progress publication.
        assert entered.wait(10)
        deadline = time.monotonic() + 10
        while True:
            view = tool(d, "list", compact=True)["structuredContent"]["agents"][0]
            if view.get("staging", {}).get("phase") == "file 1/1" or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        assert view["staging"]["phase"] == "file 1/1"
        if interrupt:
            receipt = tool(d, "send", name="ci", message="next", interrupt=True)["structuredContent"]
            assert receipt["follow_up"] == "queued"
            cancelled, dropped = wait_ready(d, ["ci"], n=2)
            assert cancelled["error_code"] == cancelled["status"] == "cancelled"
            assert dropped["turn"] == 2 and dropped["follow_up"] == "dropped"
            assert dropped["error_code"] == "cancelled"
        else:
            page = wait_ready(d, ["ci"])[0]
            assert page["error_code"] == "input_upload_failed" and "file 1/1" in page["error"]
        assert managed.asb.interrupts
        # The cancellation receipt precedes retirement. Let the in-flight RPC
        # return before asking close to confirm that the container stopped.
        release.set()
        assert tool(d, "close", name="ci")["structuredContent"]["container"] == "stopped"
    finally:
        release.set()
        d.close()
