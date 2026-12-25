# SPDX-License-Identifier: 0BSD
import io
import subprocess
from concurrent.futures import CancelledError
from threading import Event
from time import sleep
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from test_w3_b import Wire
from test_worker_plane import tool_req

from dot_bridge import supervise, workspace_exec, workspace_turn
from dot_bridge.errors import BridgeError
from dot_bridge.workspace import workspace_tools


@pytest.mark.parametrize("status", [None, "running", "cancelled"])
def test_checkpoint_and_resume(monkeypatch, tmp_path, status):
    saved = Event()
    dispatched = []
    resume = False
    state = dict(
        phase="work",
        root=str(tmp_path),
        project_ids=["A", "B"],
        pending=[{"project_id": p} for p in ("A", "B")],
        results=[],
        usage={},
        round=0,
        job_id="job",
    )
    monkeypatch.setattr(supervise, "worker_prompt", lambda s, t: "work")
    monkeypatch.setattr(supervise, "lead_prompt", lambda s: "review")
    monkeypatch.setattr(supervise, "decide", lambda s, text: ([], "done"))
    monkeypatch.setattr(supervise, "evidence", lambda text: dict(ok=True, summary="done", tests="passed"))

    def save():
        if [r["project_id"] for r in state["results"]] == ["A"]:
            assert state["pending"] == [{"project_id": "B"}]
            saved.set()

    def fanout(batch, *, workspace_base, workspace, max_workers, default_model, default_effort, cancel_event):
        (task,) = batch
        pid = task["project_id"]
        dispatched.append(pid)
        if pid == "B" and not resume:
            assert saved.wait(3)
            if status is None:
                return {"results": []}
            return {"results": [dict(project_id=pid, status=status)]}
        return {"results": [dict(project_id=pid, status="completed", text="ok")]}

    lead = Mock(return_value=dict(status="completed", text="done"))
    sessions = SimpleNamespace(fanout=fanout, run=lead)
    expected = CancelledError if status == "cancelled" else RuntimeError
    with pytest.raises(expected):
        supervise.execute(sessions, state, save, None)
    assert saved.is_set()
    assert state["phase"] == "work"
    assert state["pending"] == [{"project_id": "B"}]
    lead.assert_not_called()
    resume = True
    dispatched.clear()
    supervise.execute(sessions, state, save, None)
    assert dispatched == ["B"]
    assert state["phase"] == "done"
    assert [r["project_id"] for r in state["results"]] == ["A", "B"]


@pytest.mark.parametrize("cancelled", [True, False])
def test_interrupt_command(monkeypatch, tmp_path, cancelled):
    event = Event()
    clock = [0.0]
    monkeypatch.setattr(workspace_turn, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(workspace_exec, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("SYSTEMROOT", "C:/Windows")
    monkeypatch.setenv("DOT_BRIDGE_PODMAN", "1")
    specs, handler = workspace_tools(tmp_path, True)
    process = MagicMock(stdout=io.BytesIO(b"drained"))
    process.__enter__.return_value = process
    process.poll.return_value = None

    def wait(timeout=None):
        if timeout is None:
            return -9
        assert 0 < timeout <= 0.05
        if cancelled:
            event.set()
        else:
            clock[0] = 1.0
        raise subprocess.TimeoutExpired("wsl", timeout)

    process.wait.side_effect = wait
    launch = Mock(return_value=process)
    stop = Mock(side_effect=[subprocess.CalledProcessError(1, "podman"), None])
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(subprocess, "run", stop)
    client = Mock()

    def execute(prompt, *, on_thread_ready, tool_handler, **kwargs):
        on_thread_ready("thread")
        tool_handler("workspace_exec", {"command": "sleep 30"})
        pytest.fail("workspace_exec was not interrupted")

    client.run_turn.side_effect = execute
    with pytest.raises(CancelledError if cancelled else TimeoutError):
        workspace_turn.run_workspace_turn(
            client,
            "test",
            dynamic_tools=specs,
            tool_handler=handler,
            timeout=0.05,
            cancel_event=event,
        )
    client.run_turn.assert_called_once()
    client.archive_thread.assert_called_once_with("thread")
    process.kill.assert_called_once()
    process.wait.assert_called_with()
    assert process.stdout.tell() == len(b"drained")
    argv = launch.call_args.args[0]
    assert argv[-1] == "sleep 30"
    name = argv[-2]
    assert name.startswith("dot-")
    assert '--name "$0"' in argv[-3]
    assert stop.call_count == 2
    for call in stop.call_args_list:
        assert call.args[0] == [*argv[:-3], workspace_exec._KILL_SCRIPT, "sh", name]
        assert call.kwargs["shell"] is False
        assert "sleep 30" not in call.args[0]
    assert workspace_turn._command_remaining.get() is None


@pytest.mark.parametrize("cancelled", [True, False])
@pytest.mark.parametrize("delivers", [True, False])
def test_interrupted_command_ends_the_real_turn(monkeypatch, tmp_path, cancelled, delivers):
    """The stopped command is not answered: a reply resumes the model and its failure hides the outcome."""
    rpc = Wire()
    if not delivers:
        monkeypatch.setattr(rpc, "respond_server_request", Mock(side_effect=BridgeError("Turn is not active.")))
    rpc.script = lambda thread, turn, _: [tool_req(thread, turn, "r", "workspace_list", {})]
    specs, _ = workspace_tools(tmp_path, False)
    event = Event()

    def handler(name, args):
        if cancelled:
            event.set()
        # workspace_exec polls the same budget while its command runs.
        while True:
            workspace_turn._command_remaining.get()()
            sleep(0.01)

    with pytest.raises(CancelledError if cancelled else TimeoutError):
        workspace_turn.run_workspace_turn(
            rpc,
            "test",
            dynamic_tools=specs,
            tool_handler=handler,
            timeout=30 if cancelled else 0.5,
            cancel_event=event,
        )
    assert rpc.responses == []
    if not delivers:
        rpc.respond_server_request.assert_not_called()
    assert len(rpc.interrupts) == 1
