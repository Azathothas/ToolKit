# SPDX-License-Identifier: 0BSD
"""One test for each finding of the second review of machine workers, on the real machine program."""

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import Gateway, make_home, stand_ins, until
from machine_harness import farm as farm
from test_machine_review import cut_start, look

from dot_bridge import cli, machine_link, machine_workers, machines
from dot_bridge.errors import BridgeError
from dot_bridge.machine_workers import SUBMIT_S as NORMAL_SUBMIT_S

FULL = f"BIG {1 << 20}"  # one answer that fills a whole reply


def on_machine(farm, pattern, name="m1"):
    return sorted((farm.folder / "hosts" / name / "dir").glob(f"*/workers/*/{pattern}"))


def state_of(farm, number):
    found = on_machine(farm, f"turns/{number:04d}-*/state.json")
    return json.loads(found[0].read_text()) if found else {}


# --- the PC names its open turns ---


def test_forgotten_answers_do_not_hide_a_new_one(farm, monkeypatch):
    """After KEPT_TURNS messages the PC forgets old turns. The machine still has their answers."""
    monkeypatch.setattr(machine_workers, "KEPT_TURNS", 1)
    farm.add("m1")
    farm.spawn(prompt=FULL)
    farm.one(include_text=False)
    for text in ("MODEL two", "MODEL three"):
        farm.good("send", name="w", message=text)
        page = farm.one(seconds=20)
        assert text.replace("MODEL", "model says") in page["text"]
    assert [turn["turn"] for turn in machine_workers._rows(farm.home)[0]["turns"]] == [2, 3]


def test_old_answers_do_not_hide_a_turn_whose_start_lost_its_reply(farm, monkeypatch):
    farm.add("m1")
    farm.spawn(prompt=FULL)
    farm.one(include_text=False)
    original = machines.call

    def call(home, name, op, *args, **kwargs):
        reply = original(home, name, op, *args, **kwargs)
        if op == "start":
            until(lambda: state_of(farm, 2).get("state") == "finished")
            raise machines._unreachable(name, "cut")
        return reply

    monkeypatch.setattr(machines, "call", call)
    monkeypatch.setattr(machine_workers, "SUBMIT_S", 1)
    farm.good("send", name="w", message="MODEL two")
    page = farm.one(seconds=20)
    assert (page["turn"], page["status"]) == (2, "completed") and "model says two" in page["text"]


def test_a_repeated_start_brings_the_answer_past_old_ones(farm):
    farm.add("m1")
    farm.spawn(prompt=FULL)
    farm.one(include_text=False)
    farm.good("send", name="w", message="MODEL two")
    farm.one()
    row = machine_workers._rows(farm.home)[0]
    again = dict(worker=row["id"], turn=row["turns"][1]["id"], name="w", prompt="MODEL two", model="m", effort="low")
    reply = machines.call(farm.home, "m1", "start", again)
    assert reply["replayed"] and "model says two" in reply["worker"]["turns"][-1]["answer"]


def test_a_message_right_after_the_end_of_a_turn_keeps_its_answer(farm):
    """The reply of the second start is the first thing that the PC hears about the end of turn one."""
    farm.add("m1")
    go = farm.folder / "go"
    farm.spawn(prompt=f"UNTIL {go}\nMODEL one")
    go.touch()
    until(lambda: state_of(farm, 1).get("state") == "finished")
    farm.good("send", name="w", message="MODEL two")
    pages = {}
    while len(pages) < 2:
        pages.update({page["turn"]: page["text"] for page in farm.good("wait", names=["w"], timeout=2)["ready"]})
    assert "model says one" in pages[1] and "model says two" in pages[2]


def test_every_open_turn_gets_delivered_when_one_reply_cannot_hold_them(farm):
    farm.add("m1")
    go = farm.folder / "go"
    farm.spawn(prompt=f"UNTIL {go}\n{FULL}")
    farm.good("send", name="w", message=FULL)
    farm.good("send", name="w", message="MODEL three")
    go.touch()
    until(lambda: state_of(farm, 3).get("state") == "finished")
    pages = {}
    while len(pages) < 3:
        for page in farm.good("wait", names=["w"], timeout=2)["ready"]:
            pages[page["turn"]] = page
    assert [pages[n]["status"] for n in (1, 2, 3)] == ["completed"] * 3 and "model says three" in pages[3]["text"]
    assert pages[1]["total_bytes"] == pages[2]["total_bytes"] == 1 << 20


# --- a killed runner ---


def kill_runner(farm):
    os.kill(json.loads(on_machine(farm, "runner.json")[0].read_text())["pid"], signal.SIGKILL)


def test_a_killed_runner_leaves_no_second_client(farm):
    farm.add("m1")
    farm.spawn(prompt=f"DETACH\nSLEEP 4\n{farm.count('w')}")
    until(lambda: stand_ins(farm, "sleep 300"))
    kill_runner(farm)
    farm.good("send", name="w", message="SLEEP 5\nMODEL second")
    pages = {}
    while 2 not in pages:
        pages.update({page["turn"]: page for page in farm.good("wait", names=["w"], timeout=2)["ready"]})
    assert pages[1]["error_code"] == "interrupted" and "model says second" in pages[2]["text"]
    assert farm.runs("w") == 0 and not stand_ins(farm, "")
    assert "processes_left" not in farm.good("close", name="w")


def test_a_turn_that_reads_interrupted_has_really_ended(farm):
    farm.add("m1")
    farm.spawn(prompt="DETACH\nSLEEP 60")
    until(lambda: stand_ins(farm, "sleep 300"))
    kill_runner(farm)
    assert farm.one()["error_code"] == "interrupted" and not stand_ins(farm, "")


@pytest.fixture
def orphaned(tmp_path):
    """A turn without a runner, its client, a program of the turn, and processes that belong to somebody else."""
    from dot_bridge import machine_agent as agent

    folder = agent.worker_folder(tmp_path / "m", "a" * 32, create=True)
    path = folder / "turns" / ("0002-" + "b" * 32)
    path.mkdir()
    began = {}

    def begin(name, **env):
        began[name] = subprocess.Popen(["sleep", "60"], env={"PATH": os.environ["PATH"], **env})

    begin("client", **{agent.TURN_ENV: "b" * 32})
    begin("program", **{agent.TURN_ENV: "b" * 32})
    begin("earlier turn", **{agent.TURN_ENV: "c" * 32})
    begin("stranger")
    time.sleep(0.2)

    def alive():
        return {name for name, child in began.items() if child.poll() is None}

    state = dict(state="running", started_at=1.0, child=agent.proof(began["client"].pid))
    agent.write(path / "state.json", json.dumps(state))
    yield agent, folder, path, state, began, alive
    for child in began.values():
        child.kill()
        child.wait()


def test_only_proven_processes_of_the_turn_are_ended(orphaned):
    agent, folder, path, state, began, alive = orphaned
    # The recorded process id belongs to somebody else by now: its start time does not fit.
    stolen = dict(agent.proof(began["stranger"].pid), start=state["child"]["start"] - 1)
    agent.write(path / "state.json", json.dumps(dict(state, child=stolen)))
    with agent.locked(folder):
        assert agent.settle(folder)
    assert alive() == {"earlier turn", "stranger"}
    assert agent.read_json(path / "state.json")["state"] == "interrupted"


def test_a_reported_end_ends_the_client_and_keeps_its_programs(orphaned):
    """A server that the worker left running on purpose goes on, as after every finished turn."""
    agent, folder, path, _, _, alive = orphaned
    (path / "events.jsonl").write_text('{"type":"turn.completed","usage":{}}\n')
    with agent.locked(folder):
        assert agent.settle(folder)
    assert alive() == {"program", "earlier turn", "stranger"}
    assert agent.read_json(path / "state.json")["state"] == "finished"


def test_nothing_starts_beside_processes_that_do_not_end(orphaned, monkeypatch):
    agent, folder, path, _, _, alive = orphaned
    monkeypatch.setattr(agent, "ORPHANS_S", 0.3)
    monkeypatch.setattr(agent, "signal_all", lambda *_: None)
    monkeypatch.setattr(agent, "launch", lambda *_: pytest.fail("a second client"))
    monkeypatch.setattr(agent, "require_client", lambda *_: "client")
    request = dict(dir=str(folder.parent.parent), worker="a" * 32, turn="d" * 32, name="w", prompt="next", model="m")
    with pytest.raises(agent.Refusal) as refused:
        agent.op_start(request)
    assert refused.value.payload["code"] == "machine_not_ready" and "do not end" in str(refused.value)
    assert len(alive()) == 4 and [name for _, name, _ in agent.turns_of(folder)] == ["b" * 32]
    assert agent.read_json(path / "state.json")["state"] == "running"  # the next start tries again


def test_a_message_that_was_given_up_cannot_start_late(farm):
    """The start was cut before its runner began, and a look told the PC that nothing ran."""
    farm.add("m1")
    farm.up()
    request = cut_start(farm, "before", farm.count("w"))
    assert [turn["state"] for turn in look(farm)] == ["dropped"]
    late = {key: request[key] for key in ("worker", "turn", "name", "prompt", "model", "effort")}
    [turn] = machines.call(farm.home, "m1", "start", late)["worker"]["turns"]
    time.sleep(1)
    assert turn["state"] == "dropped" and farm.runs("w") == 0


# --- a copied profile ---


@pytest.fixture
def copied(farm):
    """The profile of the farm, copied to a second home that has a gateway of its own."""
    farm.add("m1")
    farm.up()
    farm.spawn("first")
    farm.one("first")
    gateway = Gateway()
    home = make_home(farm.folder / "home2", gateway)
    ignore = shutil.ignore_patterns("*.lock")
    shutil.copytree(farm.home / ".dot_bridge/machines", home / ".dot_bridge/machines", ignore=ignore)
    yield home, gateway
    machines._change(home, lambda rows, *_: rows.clear())
    until(lambda: not machines.supervisor(home), 30)
    gateway.close()


def test_a_copied_profile_never_gets_the_requests_of_the_first(farm, copied):
    home, second = copied
    machines.ensure_supervisor(home)
    time.sleep(3)  # long enough for a second tunnel into the same folder
    farm.spawn(prompt="MODEL mine")
    assert "model says mine" in farm.one()["text"] and not second.seen


def test_a_copied_profile_says_how_to_register_the_machine_anew(farm, copied, capsys):
    home, second = copied
    for attempt in (lambda: machines.check(home, "m1"), lambda: machines.call(home, "m1", "check")):
        with pytest.raises(BridgeError) as refused:
            attempt()
        assert refused.value.code == "machine_unknown"
    [row] = machines.listing(home)["machines"]
    assert row["tunnel"]["state"] == "refused" and row["problem"] == str(refused.value)
    # The sentence holds the whole command. Run exactly that.
    line = row["problem"].partition("Run dot_bridge ")[2].removesuffix(" to register it anew for this one.")
    assert cli.main(["--codex-home", str(home), *shlex.split(line)]) == 0, capsys.readouterr().out
    mine, theirs = machines.load(farm.home)["m1"], machines.load(home)["m1"]
    assert mine["dir"] != theirs["dir"] and mine["token_sha256"] != theirs["token_sha256"]
    # Both use the machine now, each with its own gateway, and one can leave without harm to the other.
    farm.spawn(prompt="MODEL mine")
    assert "model says mine" in farm.one()["text"]
    machines.remove(home, "m1", force=True)
    farm.spawn("v", prompt="MODEL still mine")
    assert "model says still mine" in farm.one("v")["text"]
    assert not any(b"mine" in body for _, _, body in second.seen)


def test_removing_a_copied_registration_leaves_the_first_alone(farm, copied):
    home, _ = copied
    farm.spawn(prompt="SLEEP 2\nMODEL mine")
    machines.remove(home, "m1")
    assert not machines.listing(home)["machines"] and "model says mine" in farm.one()["text"]


def test_the_same_folder_on_another_computer_is_another_owner(farm, monkeypatch):
    farm.add("m1")
    assert list(machines.load(farm.home)) == ["m1"]
    monkeypatch.setattr(machine_link, "_computer", lambda: "another computer")
    assert not machines.load(farm.home)
    monkeypatch.undo()
    (farm.folder / "link").symlink_to(farm.home)
    assert list(machines.load(farm.folder / "link")) == ["m1"]


# --- a cut during the preparation ---


@pytest.fixture
def quick(monkeypatch):
    original = machines.prepare
    monkeypatch.setattr(machines, "prepare", lambda home, name: original(home, name, wait=1))


def test_a_start_waits_through_a_short_cut_of_the_tunnel(farm, quick, monkeypatch):
    farm.add("m1")
    farm.up()
    closed = farm.without_tunnel()
    prepare = machines.prepare

    def prepare_during_cut(home, name):
        try:
            return prepare(home, name)
        except BridgeError as exc:
            if exc.code == "machine_tunnel_down" and closed.exists():
                closed.unlink()
                (farm.supervisor.root / f"wake-{name}").touch()
                farm.up(name)
            raise

    monkeypatch.setattr(machines, "prepare", prepare_during_cut)
    monkeypatch.setattr(machine_workers, "SUBMIT_S", NORMAL_SUBMIT_S)
    row = farm.spawn(prompt=farm.count("w") + "MODEL after the cut")
    assert row["submission"] in {"pending", "confirmed"}
    assert "after the cut" in farm.one()["text"] and farm.runs("w") == 1
    assert not closed.exists() and machine_workers._rows(farm.home)[0]["turns"][0]["confirmed"]


def test_a_tunnel_that_never_worked_is_refused_soon(farm, quick, monkeypatch):
    monkeypatch.setattr(machine_workers, "SUBMIT_S", 100)
    host = farm.folder / "hosts" / "m1"
    host.mkdir(parents=True)
    (host / "no-forward").touch()
    farm.add("m1")
    begun = time.monotonic()
    refused = farm.tool("spawn", environment="machine", machine="m1", name="w", prompt="hello")
    assert refused["code"] == "machine_tunnel_down" and time.monotonic() - begun < 24
    assert not list(host.glob("dir/*/workers/*/turns/*"))


def test_a_cut_handshake_is_no_certificate_problem(farm, monkeypatch, tmp_path):
    import ssl

    from dot_bridge import machine_agent as agent

    for error, reason in ((ssl.SSLEOFError, "no tunnel"), (ssl.SSLCertVerificationError, "certificate")):

        def ask(*_, error=error):
            raise error(1, "x")

        monkeypatch.setattr(agent, "ask", ask)
        assert agent.reach(tmp_path, 0) == (False, reason)


def test_signal_batch_checks_the_saved_birth_time_before_delivery(monkeypatch):
    from dot_bridge import machine_agent as agent

    with subprocess.Popen(["sleep", "20"]) as child:
        try:
            mark = agent.proof(child.pid)
            # A stale scan, using a child owned by this test. Record both delivery APIs.
            delivered = []
            with monkeypatch.context() as patch:
                patch.setattr(os, "kill", lambda *args: delivered.append(args))
                patch.setattr(signal, "pidfd_send_signal", lambda *args: delivered.append(args))
                agent.signal_all({child.pid: mark["start"] - 1}, signal.SIGTERM)
                assert not delivered
                agent.signal_all({child.pid: mark["start"]}, signal.SIGTERM)
                assert len(delivered) == 1
        finally:
            child.terminate()


def test_copied_registration_command_preserves_the_selected_ssh_program_and_arguments(tmp_path):
    from dot_bridge.machine_link import owner_mark

    original, copied = tmp_path / "original", tmp_path / "copy"
    program = tmp_path / "ssh wrapper"
    program.symlink_to(sys.executable)
    config = tmp_path / "config with $HOME and a 'quote'"
    config.touch()
    directory = "/work/line one\nline two"
    machines.add(original, "m", ssh_program=str(program), ssh_config=config, directory=directory, client="-client")
    shutil.copytree(original, copied)
    [row] = machines.listing(copied)["machines"]
    command = row["problem"].partition("Run dot_bridge ")[2].removesuffix(" to register it anew for this one.")
    # Run the suggested shell words against a harmless argv recorder.
    args = json.loads(
        subprocess.check_output(
            [
                "sh",
                "-c",
                "exec "
                + shlex.quote(sys.executable)
                + " -c 'import json,sys;print(json.dumps(sys.argv[1:]))' "
                + command,
            ]
        )
    )
    parsed = cli._build_parser().parse_args(args)
    assert parsed.ssh_program == str(program) and parsed.ssh_config == config
    assert parsed.machine_folder == directory and parsed.machine_client == "-client"
    assert machines.machine(original, "m")["owner"] == owner_mark(original)


def test_a_simulated_pc_starts_outside_the_test_runners_turn(request, monkeypatch):
    from dot_bridge.machine_agent import TURN_ENV

    monkeypatch.setenv(TURN_ENV, "a" * 32)
    request.getfixturevalue("farm")
    assert os.environ.get(TURN_ENV) is None


def test_orphan_cleanup_ignores_an_unmarked_record_with_matching_birth(orphaned, monkeypatch):
    agent, folder, path, state, began, _ = orphaned
    agent.write(path / "state.json", json.dumps(dict(state, child=agent.proof(began["stranger"].pid))))
    monkeypatch.setattr(agent, "ORPHANS_S", -1)
    assert began["stranger"].pid not in agent.end_orphans(folder)


def test_a_runner_record_cannot_select_another_process(orphaned, monkeypatch):
    agent, folder, _, _, began, _ = orphaned
    agent.write(folder / "runner.json", json.dumps(agent.proof(began["stranger"].pid)))
    checks = iter([True, False])
    monkeypatch.setattr(agent, "runs", lambda _: next(checks))
    monkeypatch.setattr(agent, "settle", lambda _: None)
    sent = set()
    monkeypatch.setattr(agent, "signal_all", lambda pids, _: sent.update(pids))
    monkeypatch.setattr(agent, "marked", lambda *_: {})
    agent.halt(folder)
    assert began["stranger"].pid not in sent


def test_a_completed_turn_checks_only_its_recorded_client(orphaned, monkeypatch):
    agent, folder, path, state, _, _ = orphaned
    (path / "events.jsonl").write_text('{"type":"turn.completed","usage":{}}\n')
    monkeypatch.setattr(agent, "marked", lambda *_: pytest.fail("scanned all processes for a single client"))
    agent.write(path / "state.json", json.dumps(dict(state, child="invalid")))
    assert agent.end_orphans(folder) == []
