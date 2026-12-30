# SPDX-License-Identifier: 0BSD
import json
import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side runs on Linux.", allow_module_level=True)

from machine_harness import Crew, until
from machine_harness import farm as farm
from test_machine_crew import model_of

from dot_bridge import machine_crew as lead


def test_retried_lead_stop_preserves_next_turn(farm, monkeypatch):
    crew = Crew(farm, "m1", "m2")
    first = crew.order("m1", f"UNTIL {farm.folder / 'first'}")
    crew("m1", "run", "m2", "part", first, *model_of(crew))
    home = crew.home("m1")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{home / 'bin'}:/usr/bin:/bin")
    monkeypatch.setattr(lead, "ROOT", Path(crew.program("m1")).parent.parent)
    real_ask = lead.ask
    finish = farm.folder / "second"

    def after_delivery(machine, op, **request):
        reply = real_ask(machine, op, **request)
        if op == "stop":
            crew("m1", "send", "m2", "part", crew.order("m1", f"UNTIL {finish}"))
            return real_ask(machine, op, **request)
        return reply

    monkeypatch.setattr(lead, "ask", after_delivery)
    text, _, code, acknowledge, _ = lead.execute(["kill", "m2", "part", "--json"], lambda: "")
    assert code == 0, text
    acknowledge()
    finish.touch()
    until(lambda: crew.row("m2", "part")["state"] != "running")
    assert crew.row("m2", "part")["state"] == "completed"
    assert crew("m1", "wait", "--timeout", "5s")["ended"][0]["name"] == "part"
    assert json.loads(text)["stopped"]


def test_unreadable_crew_notes_survive_a_new_reservation(tmp_path, monkeypatch):
    monkeypatch.setattr(lead, "me", lambda: ("m1", tmp_path))
    path = tmp_path / "crew.json"
    path.write_text('{"m2/earlier":')
    with pytest.raises(lead.Problem, match="crew.json"):
        with lead.memory() as rows:
            rows["m2/new"] = {}
    assert path.read_text() == '{"m2/earlier":'


def test_lead_uses_the_group_route_for_a_member(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lead.agent, "group", lambda: ("m1", ["m1", "m2"]))
    sent = []

    def capture(argv, **options):
        sent.append(argv)
        return SimpleNamespace(stdout=b'DOT-BRIDGE-MACHINE {"result": {}}\n', returncode=0)

    monkeypatch.setattr(lead.ssh_family, "run", capture)
    assert lead.ask("m2", "list") == {}
    (argv,) = sent
    assert any("group_door.py" in word and "dial" in word for word in argv)
    assert "StrictHostKeyChecking=yes" in argv and "IdentitiesOnly=yes" in argv


@pytest.mark.parametrize("case", ["missing_worker", "missing_turn", "client_failed"])
def test_wait_handles_backwards_clocks(monkeypatch, case):
    monkeypatch.setattr(lead.time, "time", lambda: 100)
    note = dict(id="w", turn="old", disk="disk", at=3700)
    seen = dict(clock=100, disk="disk", closed=[])
    turn = dict(id="old" if case == "client_failed" else "other", state="finished", exit_code=1, ended_at=3700)
    worker = None if case == "missing_worker" else dict(id="w", name="part", turns=[turn])
    row, error = lead.judge("m2", "part", note, worker, seen, True)
    assert error is None and isinstance(row, dict)
    assert (
        row["code"]
        == {"missing_worker": "files_gone", "missing_turn": "never_started", "client_failed": "client_failed"}[case]
    )


@pytest.mark.parametrize("op, back", [("start", 30), ("start", 90), ("list", 30)])
def test_group_ssh_retries_the_same_order_through_a_half_minute_cut(monkeypatch, op, back):
    from types import SimpleNamespace

    now, sent = 0, []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def deliver(argv, *, input, **options):
        sent.append(input)
        if now < back:
            return subprocess.CompletedProcess(argv, 255, b"", b"")
        return subprocess.CompletedProcess(argv, 0, b'DOT-BRIDGE-MACHINE {"result": {"ready": true}}\n')

    monkeypatch.setattr(lead, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(lead.agent, "group", lambda: ("m1", ["m1", "m2"]))
    monkeypatch.setattr(lead.ssh_family, "run", deliver)
    args = dict(turn="a" * 32, prompt="go") if op == "start" else {}
    if op == "start" and back == 30:
        assert lead.ask("m2", op, **args) == {"ready": True}
    else:
        with pytest.raises(lead.Problem) as lost:
            lead.ask("m2", op, **args)
        assert lost.value.code == "machine_unreachable"
        assert now == (40 if op == "start" else 4)
    assert len(sent) > 1 and len(set(sent)) == 1
