# SPDX-License-Identifier: 0BSD
"""Conversation controls and local supervisor tests without a gateway."""

import json
import sys
import time
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest
from test_fix_f import server, tool, wait_ready
from test_qa_blind_fixes import make_bundle
from test_worker_plane import FakeAsb, done, notif

from dot_bridge import fleet
from dot_bridge.activity import Changes, LiveActivity
from dot_bridge.agents import wait_delivery
from dot_bridge.errors import ValidationError
from dot_bridge.sessions import _atomic_write_json


def response(thread, turn, text):
    return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=text), done(thread, turn)]


def test_question_keeps_history_and_cannot_match_incidental_text(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = FakeAsb()
    asb.script = lambda t, n, p: response(
        t, n, "[[NEEDS_INPUT]] Color?" if p == "ask" else "quote [[NEEDS_INPUT]] done"
    )
    d = server(tmp_path, make_bundle(asb))
    try:
        tool(d, "spawn", name="docs", prompt="ask", expect_input=True)
        row = wait_ready(d, ["docs"], include_text=False)[0]
        assert row["status"] == "needs_input" and row["question"] == "Color?"
        from dot_bridge.events import read

        assert [r["kind"] for r in read(tmp_path / "home", None)] == ["worker.question"]
        assert tool(d, "result", name="docs")["structuredContent"]["question"] == "Color?"
        assert len(asb.added) == 1
        assert not tool(d, "send", name="docs", message="blue")["isError"]
        assert wait_ready(d, ["docs"])[0]["status"] == "completed"
        assert len(asb.added) == 2 and asb.added[0]["thread"] == asb.added[1]["thread"]
    finally:
        tool(d, "close", name="docs", discard_unread=True)
        d.close()


def test_steer_native_receipt_activity_delivery_and_wakeup(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = FakeAsb()
    asb.script = lambda *_: []
    d = server(tmp_path, make_bundle(asb))
    try:
        tool(d, "spawn", name="live", prompt="go")
        for _ in range(20):
            with wait_delivery():
                result = tool(d, "wait", activity=True, timeout=0.25)["structuredContent"]
            if any(e["message"] == "running" for e in result["activity"]):
                break
            time.sleep(0.05)
        else:
            pytest.fail("No active handle")
        events = tool(d, "wait", activity=True, timeout=0)["structuredContent"]
        assert events["activity"]
        assert not tool(d, "wait", activity=True, timeout=0)["structuredContent"]["activity"]
        first = asb.added[0]
        thread, turn = first["thread"], first["turn"]
        calls = []

        def steer(tid, text, **kw):
            assert tid == thread and text == "hint"
            calls.append(kw["mode"])
            return {"turn": {"id": turn}, "admissionOutcome": "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STEERED"}

        asb.add_user_message = steer
        # Another worker can hit the account limit after this turn has already started.
        from conftest import write_auth_json
        from dot_bridge import dot_limits

        home = d.team.root.parent.parent
        write_auth_json(home)
        dot_limits._record(home, dot_limits.WORKER, dot_limits.scope(home), time.time(), source="worker")
        args = dict(name="live", message="hint", steer=True, request_key="once")
        assert tool(d, "send", **args)["structuredContent"]["mode"] == "steered"
        assert tool(d, "send", **args)["structuredContent"]["replayed"]
        assert calls == ["steer"]
        assert tool(d, "send", **args, interrupt=True)["isError"]
        output = []
        observer = Thread(
            target=lambda: output.append(tool(d, "wait", cursor=events["next_cursor"], activity=True, timeout=2))
        )
        observer.start()
        asb.feed(thread).put(notif("itemReasoningSummaryTextDelta", threadId=thread, turnId=turn, delta="Reading"))
        observer.join(1)
        assert output[0]["structuredContent"]["activity"][0]["message"] == "Reading"
        for item in response(thread, turn, "ok"):
            asb.feed(thread).put(item)
        assert wait_ready(d, ["live"])[0]["turn"] == 1
    finally:
        tool(d, "close", name="live", discard_unread=True)
        d.close()


def test_bounded_activity():
    activity = LiveActivity(Changes())
    for _ in range(100):
        activity.add("a", "status", "busy")
    activity.add("a", "summary", "password=")
    activity.add("a", "summary", "hidden")
    activity.add("b", "usage", "1234")
    assert len(activity.read(0, None)) == 64
    assert "hidden" not in str(activity.read(0, {"a"}))
    assert activity.read(0, {"b"})[0]["tokens"] == 1234


def config(home, port):
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text(
        f'[model_providers.dot_bridge]\nbase_url="http://127.0.0.1:{port}/v1"\n'
        '[model_providers.dot_bridge.auth]\ncommand="fixture"\nargs=["private"]\n'
    )
    return home


def record(tmp_path):
    folder = tmp_path / ".dot_bridge" / "fleet" / "test"
    folder.mkdir(parents=True)
    row = dict(
        name="test",
        prompt="go",
        retries=1,
        sequence=0,
        events=[],
        status="starting",
        command_seconds=60,
        idle_seconds=10,
        account=str(config(tmp_path, 1234)),
        binary="codex",
        model="model",
        effort="xhigh",
        report=str(tmp_path / "report.md"),
        checkpoint=str(tmp_path / "progress.md"),
        cwd=str(tmp_path),
    )
    _atomic_write_json(folder / "state.json", row)
    return folder, row


def test_provider_selection(tmp_path):
    _, row = record(tmp_path)
    first = fleet.command(row)
    row.update(account=str(config(tmp_path / "other", 4321)), thread="fixture")
    second = fleet.command(row)
    for argv in first, second:
        assert 'model_provider="dot_bridge"' in argv
        assert 'model_providers.dot_bridge.auth.command="fixture"' in argv
        assert "context_window" not in str(argv) and "compact" not in str(argv)
        assert argv[-2:] == ["--", "-"] and row["checkpoint"] not in str(argv)
    assert "resume" in second and "fixture" in second and "4321" in str(second) and "1234" in str(first)
    assert "1234" not in str(second)
    with pytest.raises(ValidationError):
        fleet.directory(tmp_path, "../outside")


def test_command_watchdog_ignores_other_traffic(tmp_path):
    _, row = record(tmp_path)
    row.update(commands={}, status="running")
    item = dict(type="command_execution", id="one", command="pytest --private")
    fleet.event(row, dict(type="item.started", item=item), 0)
    fleet.event(row, dict(type="item.completed", item=dict(item, id="two")), 59)
    assert fleet.stall(row, 60) == "command limit"
    assert "private" not in str(row["events"])
    fleet.event(row, dict(type="item.completed", item=item), 60)
    assert not fleet.stall(row, 61)
    assert fleet.stall(row, 70) == "no events"


def test_watch_sanitizes_checkpoints(tmp_path, capsys):
    folder, row = record(tmp_path)
    Path(row["checkpoint"]).write_text("saved\npassword=hidden\n")
    row.update(status="completed", last_activity="complete", thread="private")
    _atomic_write_json(folder / "state.json", row)
    fleet.watch([folder], SimpleNamespace(once=True, as_json=True))
    output = capsys.readouterr().out
    assert "saved" in output and "hidden" not in output and "private" not in output


@pytest.mark.parametrize("failure", ["exit", "stream", "normal", "stall"])
def test_real_supervisor(tmp_path, monkeypatch, failure):
    folder, row = record(tmp_path)
    row.update(idle_seconds=1 if failure == "stall" else 20)
    _atomic_write_json(folder / "state.json", row)
    calls = []

    original = fleet._input

    def capture(data, prompt):
        calls.append(prompt)
        return original(data, prompt)

    monkeypatch.setattr(fleet, "_input", capture)

    def command(data):
        lines = [
            {"type": "thread.started", "thread_id": "fixture"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "blocked transport error"}},
        ]
        if len(calls) > 1 or failure == "normal":
            lines.append({"type": "turn.completed"})
        elif failure == "stream":
            lines.append({"type": "error"})
        code = (
            "import time,sys;assert b'Append short progress' in sys.stdin.buffer.read();print("
            + repr("\n".join(map(json.dumps, lines)))
            + ",flush=True)"
        )
        if len(calls) > 1 or failure == "normal":
            code += f";from pathlib import Path;Path({data['pending_report']!r}).write_text('done')"
        if len(calls) == 1 and failure == "exit":
            code += ";sys.exit(1)"
        if len(calls) == 1 and failure == "stall":
            code += ";time.sleep(60)"
        return [sys.executable, "-I", "-c", code]

    idle = fleet.stall
    # A program that starts slowly is not silent. Only the first one falls silent, after its answer.
    monkeypatch.setattr(
        fleet, "stall", lambda row, now: idle(row, now) if len(calls) == 1 and row.get("thread") else None
    )
    monkeypatch.setattr(fleet, "command", command)
    fleet.supervise(folder)
    result = fleet.load(folder)
    assert result["status"] == "completed"
    assert Path(result["report"]).read_text() == "done"
    assert calls == (["go"] if failure == "normal" else ["go", fleet.NOTE])
    assert result["thread"] == "fixture"
    if failure == "stall":
        assert result["last_stall"] == "no events"


def test_fleet_launch_send_once_and_stop_orphan(tmp_path, monkeypatch):
    import subprocess

    from dot_bridge import desktop, gateway
    from dot_bridge.cli import _build_parser

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gateway, "_port_free", lambda p: True)
    desktop.use_backend(tmp_path, "dots", gateway_fetch=None)
    # The detached supervisor starts a fresh interpreter. Supply the same
    # offline listener double there while keeping the real launch and stop.
    monkeypatch.setattr(gateway, "manage", lambda *a, **kw: {})
    monkeypatch.setattr(gateway, "verified_gateway", lambda home, base, dot_only: dot_only)
    popen = subprocess.Popen

    def offline_supervisor(argv, **kwargs):
        if "-c" in argv and "supervise(Path(" in argv[argv.index("-c") + 1]:
            index = argv.index("-c") + 1
            argv[index] = argv[index].replace(
                "supervise(Path(",
                "from dot_bridge import gateway;"
                "gateway.manage=lambda *a,**kw:{};"
                "gateway.verified_gateway=lambda home,base,dot_only:dot_only;"
                "supervise(Path(",
            )
        return popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", offline_supervisor)
    (tmp_path / "models_cache.json").write_text(
        '{"models":[{"slug":"gpt-6.2-astra","supported_reasoning_levels":["xhigh"]}]}'
    )
    monkeypatch.setattr(fleet, "find_codex_binary", lambda **_: sys.executable)
    # The supervisor invokes python exec [resume] ... in the original cwd.
    (tmp_path / "exec").write_text(
        """import json,sys,time,subprocess,os
from pathlib import Path
assert sys.stdin.buffer.read().startswith(b'check'*10000)
assert sys.argv[-2:]==['--','-']
assert Path(os.environ["CODEX_HOME"])==Path.cwd()
print(json.dumps({"type":"thread.started","thread_id":"fixture"}),flush=True)
if sys.argv[1]=="resume":
    assert sys.argv[-3]=="fixture"
    child="import time;from pathlib import Path;time.sleep(3);Path('escaped').touch()"
    subprocess.Popen([sys.executable,"-c",child],stdin=subprocess.DEVNULL,
                     start_new_session=sys.platform=="linux")
    Path("ready").touch()
    time.sleep(40)
Path(sys.argv[sys.argv.index("-o")+1]).write_text("done")
print(json.dumps({"type":"turn.completed"}),flush=True)
"""
    )
    source = tmp_path / "brief.md"
    source.write_text("check" * 10000)
    parser = _build_parser()
    folder = fleet.directory(tmp_path / ".dot_bridge" / "fleet", "solo")
    folder.mkdir(parents=True)
    args = parser.parse_args(["fleet", "run", "solo", "--brief", str(source)])
    result = fleet.submit(folder, args, tmp_path)
    assert result["status"] in ("running", "completed")
    end = time.monotonic() + 10
    while fleet.busy(folder) and time.monotonic() < end:
        time.sleep(0.05)
    assert fleet.load(folder)["status"] == "completed"
    assert fleet.submit(folder, args, tmp_path)["status"] == "completed"
    args = parser.parse_args(["fleet", "send", "solo", "--message", str(source)])
    try:
        assert fleet.submit(folder, args, tmp_path)["status"] == "running"
        end = time.monotonic() + 5
        while not (tmp_path / "ready").exists() and time.monotonic() < end:
            time.sleep(0.05)
        assert (tmp_path / "ready").exists()
    finally:
        fleet.stop(folder)
    stopped = fleet.stop(folder)
    assert stopped["status"] == "check_delivery" and stopped["admission"] == "uncertain"
    time.sleep(3.2)
    assert not (tmp_path / "escaped").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="The subreaper exists on Linux only.")
def test_reaper_stops_only_its_descendants(tmp_path):
    import subprocess

    # The names imitate the fields of /proc/<pid>/stat. A stranger with the same name must survive.
    sleeper = "import ctypes,time;ctypes.CDLL(None).prctl(15,b'x) S 1 (y',0,0,0);print(flush=True);time.sleep(60)"
    parent = f"""import subprocess,sys
child=subprocess.Popen([sys.executable,"-c",{sleeper!r}],stdout=subprocess.PIPE,start_new_session=True)
child.stdout.readline()
print(child.pid,flush=True)
"""
    reaper = f"""import ctypes,os,subprocess,sys
sys.path.insert(0,{str(Path(fleet.__file__).parents[1])!r})
from dot_bridge import fleet
assert ctypes.CDLL(None).prctl(36,1,0,0,0)==0
pid=int(subprocess.run([sys.executable,"-c",{parent!r}],stdout=subprocess.PIPE,check=True).stdout)
os.kill(pid,0)
fleet._reap_orphans()
print(pid,flush=True)
"""
    stranger = subprocess.Popen([sys.executable, "-c", sleeper], stdout=subprocess.PIPE, start_new_session=True)
    try:
        stranger.stdout.readline()
        done = subprocess.run([sys.executable, "-c", reaper], capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        assert not Path("/proc", done.stdout.strip()).exists()
        assert stranger.poll() is None
    finally:
        stranger.kill()
        stranger.wait()


@pytest.mark.parametrize(
    "listed, gateway, clean",
    [([], None, False), ([], 7, False), ([7], 7, True)],
    ids=["hidden child", "hidden child, gateway elsewhere", "only the gateway"],
)
def test_reaper_reports_a_live_child_that_the_list_hides(tmp_path, monkeypatch, listed, gateway, clean):
    """The process list can hide children, for example with the hidepid mount option."""
    clock = iter(range(100))
    monkeypatch.setattr(fleet, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda s: None))
    monkeypatch.setattr(fleet.os, "WNOHANG", 1, raising=False)
    # The kernel says that a child still runs.
    monkeypatch.setattr(fleet.os, "waitpid", lambda pid, flags: (0, 0))
    monkeypatch.setattr(fleet, "_children", lambda: iter(listed))
    monkeypatch.setattr(fleet, "_gateway_process", lambda home: gateway)
    if clean:
        fleet._reap_orphans(tmp_path)
    else:
        with pytest.raises(OSError, match="did not exit"):
            fleet._reap_orphans(tmp_path)


@pytest.mark.skipif(sys.platform != "linux", reason="The subreaper exists on Linux only.")
@pytest.mark.parametrize("starter", ["supervisor", "worker"])
@pytest.mark.parametrize("proven", [True, False])
def test_supervisor_spares_only_the_proven_gateway(tmp_path, starter, proven):
    """The run needs the shared gateway and starts it. Other clients use it after the run."""
    import os
    import signal
    import subprocess

    folder, row = record(tmp_path)
    root = tmp_path / ".dot_bridge"
    instance = "a1" * 16
    service = """import sys,time
from pathlib import Path
from filelock import FileLock
lock=FileLock(sys.argv[1])
lock.acquire()
Path(sys.argv[2]).touch()
time.sleep(60)
"""
    argv = [sys.executable, "-c", service, str(root / "gateway.owner"), str(root / "up")]
    argv += ["--instance", instance if proven else "b2" * 16]
    managed = dict(instance=instance, mode="worker", port=1234, settings={})
    start = f"""import json,os,subprocess,sys,time
from pathlib import Path
def start():
    child=subprocess.Popen({argv!r},stdout=subprocess.DEVNULL,start_new_session=True)
    Path({str(root / "managed.json")!r}).write_text(json.dumps(dict({managed!r},pid=child.pid)))
    while not Path({str(root / "up")!r}).exists(): time.sleep(0.02)
"""
    orphan = "import os,time;from pathlib import Path;Path('orphan').write_text(str(os.getpid()));time.sleep(60)"
    worker = f"""{start}
if {starter == "worker"}: start()
sys.stdin.buffer.read()
subprocess.Popen([sys.executable,"-c",{orphan!r}],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
while not (Path("orphan").exists() and Path("orphan").read_text()): time.sleep(0.02)
print(json.dumps(dict(type="turn.completed")),flush=True)
Path(sys.argv[1]).write_text("done")
"""
    supervisor = f"""{start}
sys.path.insert(0,{str(Path(fleet.__file__).parents[1])!r})
from dot_bridge import fleet
def command(row):
    if {starter == "supervisor"}: start()
    return [sys.executable,"-c",{worker!r},row["pending_report"]]
fleet.command=command
fleet.supervise(Path({str(folder)!r}),detached=True)
"""
    subprocess.run([sys.executable, "-c", supervisor], cwd=tmp_path, check=True, timeout=40)
    pid = json.loads((root / "managed.json").read_text())["pid"]
    try:
        assert fleet.load(folder)["status"] == "completed"
        assert not Path("/proc", (tmp_path / "orphan").read_text()).exists()
        assert Path(f"/proc/{pid}").exists() is proven
    finally:
        if Path(f"/proc/{pid}").exists():
            os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("rejected", [True, False])
def test_only_rejected_steer_can_fall_back(tmp_path, monkeypatch, rejected):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = FakeAsb()
    asb.script = lambda t, n, p: [] if p == "go" else response(t, n, p)
    original = asb.add_user_message

    def dispatch(tid, text, **kwargs):
        if kwargs.get("mode") == "steer":
            if not rejected:
                raise ConnectionError
            return {"admissionOutcome": "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_REJECTED"}
        return original(tid, text, **kwargs)

    asb.add_user_message = dispatch
    d = server(tmp_path, make_bundle(asb))
    try:
        tool(d, "spawn", name="docs", prompt="go")
        for _ in range(30):
            update = tool(d, "wait", activity=True, timeout=0.2)["structuredContent"]
            if any(e["message"] == "running" for e in update["activity"]):
                break
        first = asb.added[0]
        args = dict(name="docs", message="hint", steer=True, request_key="guide")
        result = tool(d, "send", **args)["structuredContent"]
        assert result["mode"] == ("queued_tool_boundary" if rejected else "unconfirmed")
        assert tool(d, "send", **args)["structuredContent"]["replayed"]
        thread, turn = first["thread"], first["turn"]
        for ev in response(thread, turn, "answer"):
            asb.feed(thread).put(ev)
        rows = wait_ready(d, ["docs"], all=True)
        assert [r["text"] for r in rows] == (["answer", "hint"] if rejected else ["answer"])
    finally:
        tool(d, "close", name="docs", discard_unread=True)
        d.close()


def test_question_interrupts_wait_all_and_preserves_batch_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    asb = FakeAsb()
    asb.script = lambda t, n, p: response(t, n, "[[NEEDS_INPUT]] Color?") if p == "ask" else []
    d = server(tmp_path, make_bundle(asb))
    try:
        tool(
            d,
            "spawn",
            name="pair",
            assignments=[dict(name=p, prompt=p, expect_input=p == "ask") for p in ("ask", "slow")],
            timeout_s=2,
        )
        page = wait_ready(d, ["pair"], all=True)[0]
        assert page["status"] == "needs_input" and page["question"] == "Color?"
        other = wait_ready(d, ["pair"])[0]
        assert other["batch_outcome"]["status"] == "partial_failure"
        from dot_bridge.events import read

        changes = [(r["subject"], r["kind"]) for r in read(tmp_path / "home", None)]
        assert changes.count(("ask", "worker.question")) == 1
        assert ("slow", "worker.failed") in changes
        final = tool(d, "result", name="ask")["structuredContent"]
        assert final["status"] == "needs_input" and final["question"] == "Color?" and not final["error_code"]
    finally:
        tool(d, "close", name="pair", discard_unread=True)
        d.close()


def test_retry_limit_and_normal_failed_turn(tmp_path, monkeypatch):
    folder, row = record(tmp_path)
    n = []

    def broken(_, data, prompt):
        n.append(prompt)
        data.update(thread="fixture", admission="accepted")
        return "nonzero exit"

    monkeypatch.setattr(fleet, "attempt", broken)
    fleet.supervise(folder)
    assert n == ["go", fleet.NOTE]
    assert fleet.load(folder)["status"] == "nonzero exit"
    fleet.event(row, {"type": "turn.failed"}, 1)
    assert row["terminal"] == "failed"


@pytest.mark.parametrize(
    "text",
    [
        "ordinary text",
        "Would [[NEEDS_INPUT]] work?",
        '"[[NEEDS_INPUT]] Color?"',
        "> [[NEEDS_INPUT]] Color?",
        "~~~\n[[NEEDS_INPUT]] Color?\n~~~",
        "    [[NEEDS_INPUT]] Color?",
        "[[NEEDS_IN",
        "[[NEEDS_INPUT]]",
        "[[NEEDS_INPUT]] ",
        "[[NEEDS_INPUT]] Color?\nMore",
        "Before\n[[NEEDS_INPUT]] Color?",
        "[[NEEDS_INPUT]]Color?",
    ],
)
def test_question_requires_whole_unquoted_final_line(text):
    from dot_bridge.agents import _question

    assert _question(text, {}) is None
    assert _question("[[NEEDS_INPUT]] Color?", {"partial": True}) is None


def test_the_last_member_brings_the_outcome_of_its_batch(tmp_path, monkeypatch):
    """A busy computer needs time between the end of the last member and the record of the batch."""
    from dot_bridge.agents import AgentTeam

    monkeypatch.setenv("DOT_BRIDGE_WORKER_SPARES", "0")
    real = AgentTeam._publish_part

    def publish(self, bundle, row, helper, *args):
        real(self, bundle, row, helper, *args)
        if helper == "slow":
            time.sleep(2.5)  # The member is on record, the batch is not. It lasts longer than one wait.

    monkeypatch.setattr(AgentTeam, "_publish_part", publish)
    asb = FakeAsb()
    asb.script = lambda t, n, p: response(t, n, "[[NEEDS_INPUT]] Color?") if p == "ask" else []
    d = server(tmp_path, make_bundle(asb))
    try:
        parts = [dict(name=p, prompt=p, expect_input=p == "ask") for p in ("ask", "slow")]
        tool(d, "spawn", name="pair", assignments=parts, timeout_s=2)
        assert wait_ready(d, ["pair"], all=True)[0]["question"] == "Color?"
        other = wait_ready(d, ["pair"])[0]
        assert other["name"] == "slow" and other["batch_outcome"]["status"] == "partial_failure"
    finally:
        tool(d, "close", name="pair", discard_unread=True)
        d.close()
