import json
import sys
from types import SimpleNamespace

import pytest

if sys.platform != "linux":
    pytest.skip("Machine runners execute on Linux.", allow_module_level=True)

from dot_bridge import machine_agent as agent, machine_crew as crew


@pytest.mark.parametrize("restarts,expected", [(False, 30), (True, 51)])
def test_unreachable_lead_has_visible_grace_then_child_is_stopped(tmp_path, monkeypatch, restarts, expected):
    turn = "1" * 32
    folder = tmp_path / "workers" / ("2" * 32)
    path = folder / "turns" / ("0001-" + turn)
    path.mkdir(parents=True)
    (path / "prompt.md").write_text("work")
    request = dict(
        model="m",
        effort="low",
        workdir=str(tmp_path),
        umask=63,
        by=dict(worker="lead", machine="m", generation="3" * 32),
    )
    (path / "request.json").write_text(json.dumps(request))
    runner = object.__new__(agent.Runner)
    runner.root, runner.folder, runner.stopping = tmp_path, folder, False
    runner.forwarder = SimpleNamespace(port=1)
    clock = [0]
    stopped = []
    child = SimpleNamespace(pid=1, returncode=0, poll=lambda: None if clock[0] < 10000 else 0)
    monkeypatch.setattr(
        agent,
        "time",
        SimpleNamespace(
            time=lambda: 1800000000 + clock[0],
            monotonic=lambda: clock[0],
            sleep=lambda _: clock.__setitem__(0, clock[0] + 1),
        ),
    )
    monkeypatch.setattr(agent.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(agent, "require_client", lambda *args: "/bin/true")
    monkeypatch.setattr(runner, "end_all", lambda *args: stopped.append(clock[0]))
    monkeypatch.setattr(runner, "reap", lambda *args: None)
    monkeypatch.setattr(agent, "LEAD_GRACE_S", 30, raising=False)
    monkeypatch.setattr(agent, "LEAD_CHECK_S", 10, raising=False)

    class Probe:
        def __init__(self, *, target, args, daemon):
            self.check = lambda: target(*args)

        def start(self):
            self.check()

        def is_alive(self):
            return False

    def lookup(machine, op, names, lead_generation):
        assert lead_generation == "3" * 32
        assert (machine, op, names) == ("m", "list", ["lead"])
        # A new worker with the same name cannot take over. A new turn of the
        # original generation can take over, even after an unsuccessful probe.
        worker = dict(
            name="lead", id="3" * 32 if restarts and clock[0] == 20 else "4" * 32, turns=[dict(state="running")]
        )
        return dict(workers=[worker])

    monkeypatch.setitem(sys.modules, "machine_crew", SimpleNamespace(ask=lookup, Problem=crew.Problem))
    monkeypatch.setattr(
        agent,
        "threading",
        SimpleNamespace(Thread=Probe, Event=agent.threading.Event, get_ident=agent.threading.get_ident),
    )
    monkeypatch.setattr(sys, "path", sys.path.copy())
    state = dict(state="running", started_at=1800000000)
    runner.execute(path, turn, state)
    assert stopped == [expected]
    current = agent.outcome(path, 1, turn, True)
    worker = dict(name="child", id=folder.name, turns=[current])
    shown = crew.row_of("m", worker, {})
    assert shown["lead_deadline"] == 1800000000 + expected and "UTC" in shown["why"]
    assert state["state"] == "timed_out"


@pytest.mark.parametrize("inherits", [True, False])
def test_handed_over_lead_can_keep_its_child(tmp_path, monkeypatch, inherits):
    import threading

    old, new = "3" * 32, "4" * 32
    folder = tmp_path / "workers" / new
    turn = folder / "turns" / ("0001-" + "5" * 32)
    turn.mkdir(parents=True)
    name = "lead-2" if inherits else "lead"
    (folder / "worker.json").write_text(json.dumps(dict(name=name, took_over=old if inherits else None)))
    (turn / "state.json").write_text(json.dumps(dict(state="running")))
    monkeypatch.setattr(agent, "root_of", lambda request: tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())

    def lookup(machine, op, **request):
        assert (machine, op) == ("m", "list")
        return agent.op_list(request)

    monkeypatch.setitem(sys.modules, "machine_crew", SimpleNamespace(ask=lookup, Problem=crew.Problem))
    runner = object.__new__(agent.Runner)
    runner.root = tmp_path
    confirmed = threading.Event()
    with agent.locked(folder, "runner.lock"):
        runner.check_lead(dict(worker="lead", machine="m", generation=old), confirmed, "5" * 32)
    assert confirmed.is_set() is inherits


@pytest.mark.parametrize("recorded", [False, True])
def test_old_sender_requires_the_leads_child_record(tmp_path, monkeypatch, recorded):
    import threading

    child_turn = "5" * 32
    folder = tmp_path / "workers" / ("4" * 32)
    turn = folder / "turns" / ("0001-" + "6" * 32)
    turn.mkdir(parents=True)
    (folder / "worker.json").write_text(json.dumps(dict(name="lead")))
    (turn / "state.json").write_text(json.dumps(dict(state="running")))
    (folder / "crew.json").write_text(json.dumps({"m/child": dict(turn=child_turn if recorded else "7" * 32)}))
    monkeypatch.setattr(agent, "root_of", lambda request: tmp_path)
    monkeypatch.setattr(sys, "path", sys.path.copy())

    def lookup(machine, op, **request):
        return agent.op_list(request)

    monkeypatch.setitem(sys.modules, "machine_crew", SimpleNamespace(ask=lookup, Problem=crew.Problem))
    runner = object.__new__(agent.Runner)
    runner.root = tmp_path
    confirmed = threading.Event()
    with agent.locked(folder, "runner.lock"):
        runner.check_lead(dict(machine="m", worker="lead"), confirmed, child_turn)
    assert confirmed.is_set() is recorded
