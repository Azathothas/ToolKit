import subprocess
import sys
from types import SimpleNamespace

from dot_bridge import cli, compute_early

# A real detached interpreter runs the normal pipe protocol. Only the machine and its clocked work are stand-ins.
STAND_IN = """
import contextlib,time
from types import SimpleNamespace
from dot_bridge import compute_early, compute_up, work_placement
work_placement.manager_for = lambda home,args: contextlib.nullcontext(SimpleNamespace(home=home))
def start(manager,args,script):
    began = time.monotonic()
    time.sleep(0.08)
    args.progress("pinned login proved")
    args.on_usable(dict(state="usable",usable_seconds=time.monotonic()-began,ready_seconds=None))
    while not (manager.home / "continue").exists():
        if time.monotonic()-began > 10: raise TimeoutError()
        time.sleep(0.01)
    time.sleep(0.08)
    (manager.home/"ready").write_text(str(time.monotonic()-began))
    return {"state":"ready"},0
compute_up.start = start
compute_early.main()
"""


def test_caller_returns_before_detached_checks_finish(tmp_path, monkeypatch):
    messages = []
    args = cli._build_parser().parse_args(["compute", "up", "box", "--usable", "--json"])
    args.progress = messages.append
    popen = subprocess.Popen
    children = []

    def launch(argv, **kw):
        assert argv == [sys.executable, "-I", "-m", "dot_bridge.compute_early"]
        child = popen([sys.executable, "-I", "-c", STAND_IN], **kw)
        children.append(child)
        return child

    monkeypatch.setattr(compute_early.subprocess, "Popen", launch)
    report, code = compute_early.detached(SimpleNamespace(home=tmp_path), args, None)
    assert code == 0 and report["state"] == "usable" and report["ready_seconds"] is None
    assert messages == ["pinned login proved"] and not (tmp_path / "ready").exists()
    (tmp_path / "continue").touch()
    assert children[0].wait(10) == 0
    assert float((tmp_path / "ready").read_text()) >= report["usable_seconds"] + 0.07


def test_closed_progress_pipe_does_not_abort_admission(tmp_path):
    import json

    (tmp_path / "continue").touch()
    request = dict(home=str(tmp_path), options={"setup_file": None}, script=None)
    with subprocess.Popen(
        [sys.executable, "-I", "-c", STAND_IN], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as child:
        child.stdout.close()
        child.stdin.write(json.dumps(request).encode())
        child.stdin.close()
        assert child.wait(10) == 0
    assert (tmp_path / "ready").exists()
