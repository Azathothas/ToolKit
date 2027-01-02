import json
import sys
import threading
import time
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("event,old", [("after_up", None), ("after_replace", "previous")])
def test_hook_gets_one_public_record_and_failure_is_remembered(tmp_path, monkeypatch, event, old):
    from dot_bridge import compute_hooks as hooks, compute_fleet_look

    (tmp_path / "config.toml").write_text(f'[dot_bridge.compute]\n{event} = ["my-program", "one argument"]')
    member = dict(alias="sample", group={"name": "crew"}, routes={"portal": {"ok": True, "credential": "private"}})
    row = {"compute": member}
    manager = SimpleNamespace(home=tmp_path, record=lambda h: row)
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(member) or row)
    called = []

    monkeypatch.setattr(hooks, "attend", lambda *call: called.append(call) or 9)
    warning = hooks.run(manager, event, "current", old)
    assert "exit 9" in warning and warning in hooks.warnings(member)
    hooks.run(manager, event, "current", old)
    (call,) = called
    argv, data, seconds, _ = call
    assert argv == ["my-program", "one argument"] and seconds is None  # Nobody but the user limits his program.
    assert member["pc_hooks"][event]["seconds"] >= 0
    assert len(data.splitlines()) == 1
    assert json.loads(data) == dict(
        name="sample", old_handle=old, new_handle="current", profile=str(tmp_path), group="crew", ways=["portal"]
    )


def test_timer_commit_and_cli_share_one_hook(tmp_path, monkeypatch):
    until = time.monotonic() + 30
    from dot_bridge import compute_admission as admission, compute_hooks as hooks, compute_fleet_look, compute_lifecycle

    (tmp_path / "config.toml").write_text('[dot_bridge.compute]\nafter_up = ["notify"]')
    member = dict(recovery_certifying=True, checks_completed_at=time.time())
    row = {"compute": member}
    manager = SimpleNamespace(home=tmp_path, record=lambda h: row)
    monkeypatch.setattr(admission, "commit", lambda *args: member.update(admission="admitted") or row)
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(member) or row)
    called = []
    runs, ends = threading.Event(), threading.Event()

    def attend(argv, *rest):
        called.append(argv)
        runs.set()
        assert ends.wait(30)
        return 0

    monkeypatch.setattr(hooks, "attend", attend)
    compute_lifecycle.commit_recovery(manager, "current", row)  # The timer goes on while the program runs.
    assert runs.wait(30) and called == [["notify"]]
    (warning,) = hooks.warnings(member)
    assert "has been running since" in warning
    assert hooks.run(manager, "after_up", "current") == warning and called == [["notify"]]
    ends.set()
    while hooks.warnings(member):
        assert time.monotonic() < until
        time.sleep(0.01)


@pytest.mark.parametrize("limit", [None, "1s", "soon", 5])
def test_only_the_setting_of_the_user_ends_his_program(tmp_path, monkeypatch, limit):
    from dot_bridge import compute_hooks as hooks, compute_fleet_look

    program = tmp_path / "program.py"
    program.write_text("import sys,time; sys.stdin.read(); time.sleep(float(sys.argv[1]))")
    argv = json.dumps([sys.executable, str(program), "2.5" if limit is None else "60"])
    line = "" if limit is None else f"\nprogram_timeout = {json.dumps(limit)}"
    (tmp_path / "config.toml").write_text(f"[dot_bridge.compute]\nafter_up = {argv}{line}")
    member = {}
    manager = SimpleNamespace(home=tmp_path, record=lambda h: {"compute": member})
    monkeypatch.setattr(compute_fleet_look, "change", lambda m, h, edit: edit(member) or {"compute": member})
    warning = hooks.run(manager, "after_up", "current")
    if limit is None:
        assert warning is None and member["pc_hooks"]["after_up"]["seconds"] >= 2.5
    else:
        assert "program_timeout" in warning or "duration such as" in warning


def test_a_command_says_how_long_the_program_runs(monkeypatch):
    from dot_bridge import compute_hooks as hooks

    times, told = iter([0, 60, 60, 120, 180]), []

    class Program:
        returncode = 0
        calls = 0

        def __init__(self, *args, **options):
            pass

        __enter__ = lambda self: self
        __exit__ = lambda self, *args: None

        def communicate(self, data, timeout):
            self.calls += 1
            assert (data is None) == (self.calls > 1) and timeout == 60
            if self.calls < 3:
                raise hooks.subprocess.TimeoutExpired("program", timeout)

    monkeypatch.setattr(hooks.subprocess, "Popen", Program)
    monkeypatch.setattr(hooks, "time", SimpleNamespace(monotonic=lambda: next(times)))
    assert hooks.attend(["program"], b"line", None, told.append) == 0 and told == [1, 1]
