# SPDX-License-Identifier: 0BSD
"""worker_* with environment=machine: the real machine program and supervisor over an SSH stand-in."""

import json
import re
import sys
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import farm as farm
from machine_harness import stand_ins, until

from dot_bridge import dot_limits, machine_workers
from dot_bridge.errors import BridgeError


def test_start_wait_result_and_second_turn(farm):
    host = farm.add("m1")
    row = farm.spawn(prompt=farm.count("w") + "MODEL hello", workdir=str(farm.folder / "project"))
    assert row["submission"] == "confirmed" and row["billing"] == "dot" and row["machine"] == "m1"
    page = farm.one()
    assert page["status"] == "completed" and page["turn"] == 1
    assert "message 1 in " + str(farm.folder / "project") in page["text"] and "model says hello" in page["text"]
    assert not farm.good("wait", names=["w"], timeout=0)["ready"]  # delivered once
    assert farm.good("result", name="w", turn=1)["text"] == page["text"]
    assert farm.good("send", name="w", message="again")["turn"] == 2
    second = farm.one()
    assert second["turn"] == 2 and "message 2 in" in second["text"]
    saved = farm.good("result", name="w", save_to="out/answer.md")
    assert (farm.folder / "out/answer.md").read_text() == second["text"] and saved["save_scope"] == "full_answer"
    assert farm.runs("w") == 1
    from dot_bridge.events import read

    assert [(r["kind"], r["value"]) for r in read(farm.home, None) if r["subject"] == "w"] == [
        ("worker.finished", 1),
        ("worker.finished", 2),
    ]

    # The request used the client's own settings and the machine never held the gateway's token.
    path, headers, _ = next(item for item in farm.gateway.seen if item[0] == "/v1/responses")
    assert headers["x-dot-bridge-preferred-model"] == row["model"]
    assert "x-dot-bridge-machine-turn" not in headers
    held = [p.read_bytes() for p in host.rglob("*") if p.is_file() and p.stat().st_size < 1 << 20]
    assert not any(farm.gateway.token.encode() in data for data in held)
    secret = next(host.rglob("client-home/token"))
    assert secret.stat().st_mode & 0o777 == 0o600 and secret.parent.stat().st_mode & 0o777 == 0o700
    closed = farm.good("close", name="w")
    assert closed["status"] == "closed" and closed["name_free"] and Path(closed["workdir"]).is_dir()
    assert farm.good("close", name="w")["already_closed"]
    assert farm.spawn()["generation_id"] != row["generation_id"]


def test_several_workers_on_one_and_on_two_machines(farm):
    farm.add("m1", "m2")
    release = farm.folder / "release"
    for name, machine in (("a", "m1"), ("b", "m1"), ("c", "m2")):
        farm.spawn(name, machine, farm.count(name) + f"UNTIL {release}\nMODEL {name}")

    # A confirmed turn can still be queued until its runner takes it.
    def states():
        return {row["name"]: row["status"] for row in farm.good("list")["agents"]}

    try:
        until(lambda: states() == dict(a="running", b="running", c="running"))
        assert sorted(machine_workers.running_on(farm.home, "m1")) == ["a", "b"]
    finally:
        release.touch()
    pages = farm.finish("a", "b", "c", all=True)
    assert all(f"model says {name}" in page["text"] for name, page in pages.items())
    assert [farm.runs(name) for name in "abc"] == [1, 1, 1]


def test_request_key(farm):
    farm.add("m1")
    first = farm.spawn(request_key="k")
    again = farm.spawn(request_key="k")
    assert again["replayed"] and again["generation_id"] == first["generation_id"]
    wrong = farm.tool("spawn", environment="machine", machine="m1", name="w", prompt="other", request_key="k")
    assert wrong["code"] == "request_key_conflict"
    assert farm.tool("spawn", environment="machine", machine="m1", name="w", prompt="x")["code"] == "name_in_use"
    farm.one()
    farm.good("send", name="w", message=farm.count("w"), request_key="s")
    assert farm.good("send", name="w", message=farm.count("w"), request_key="s")["replayed"]
    farm.one()
    assert farm.runs("w") == 1
    farm.good("close", name="w")
    retired = farm.tool("spawn", environment="machine", machine="m1", name="w", prompt="hello", request_key="k")
    assert retired["code"] == "request_key_retired"


def test_close_while_running_leaves_no_process(farm):
    farm.add("m1")
    farm.spawn(prompt="DETACH\nSLEEP 60")
    farm.phase("w", "working")
    until(lambda: stand_ins(farm, "sleep 300"))
    receipt = farm.good("close", name="w")
    assert receipt["stopped"] and "processes_left" not in receipt
    assert not stand_ins(farm, "")
    assert Path(receipt["workdir"]).is_dir()


def test_follow_ups_queue_and_interrupt(farm):
    farm.add("m1")
    farm.spawn(prompt="SLEEP 6")
    assert farm.good("send", name="w", message=farm.count("w"))["queued_turns"] == [2]
    pages = []
    until(lambda: pages.extend(farm.good("wait", names=["w"], timeout=1)["ready"]) or len(pages) == 2)
    assert [p["turn"] for p in pages] == [1, 2] and "message 2" in pages[1]["text"]
    farm.good("send", name="w", message="SLEEP 60")
    farm.phase("w", "working")
    farm.good("send", name="w", message="now this", interrupt=True)
    pages = []
    until(lambda: pages.extend(farm.good("wait", names=["w"], timeout=1)["ready"]) or len(pages) == 2)
    assert [(p["turn"], p["status"]) for p in pages] == [(3, "cancelled"), (4, "completed")]
    assert farm.tool("send", name="w", message="x", steer=True)["code"] == "validation_error"


@pytest.mark.parametrize("mode", ["limit", "stream limit"])
def test_usage_limit_is_typed(farm, mode):
    farm.add("m1")
    farm.gateway.mode = mode
    farm.spawn(prompt="MODEL x\nFAIL the client only knows some words")
    page = farm.one()
    assert (page["status"], page["error_code"]) == ("failed", "dot_worker_limit")
    assert "Dot limit" in page["error"]
    farm.gateway.mode = "ok"
    farm.good("send", name="w", message="MODEL y\nFAIL words like usage limit reached")
    assert farm.one()["error_code"] == "worker_failed"


def test_recorded_limit_refuses_the_start(farm, monkeypatch):
    farm.add("m1")

    def refuse(home, **_):
        raise BridgeError("limit", code="dot_worker_limit")

    monkeypatch.setattr(dot_limits, "admit", refuse)
    args = dict(environment="machine", machine="m1", name="w", prompt="hello")
    assert farm.tool("spawn", **args)["code"] == "dot_worker_limit"
    assert not farm.good("list")["agents"]
    assert farm.good("spawn", **args, force=True)["submission"] == "confirmed"


def test_codex_credits_never_pay(farm):
    farm.add("m1")
    args = dict(environment="machine", machine="m1", name="w", prompt="hello")
    assert farm.tool("spawn", **args, backend="codex")["code"] == "validation_error"
    settings = farm.home / ".dot_bridge" / "gateway-settings.json"
    settings.write_text(json.dumps(dict(mode="worker", port=farm.gateway.port, allow_codex_credits=True)))
    assert farm.tool("spawn", **args)["code"] == "validation_error"


def test_timeout(farm):
    farm.add("m1")
    farm.spawn(prompt="DETACH\nSLEEP 60", timeout_s=1)
    page = farm.one()
    assert (page["status"], page["error_code"]) == ("failed", "turn_timeout")
    assert not stand_ins(farm, "")


def test_both_kinds_of_workers_together(farm):
    farm.add("m1")
    farm.good("spawn", name="cloud", prompt="hi")
    farm.spawn("local", prompt="SLEEP 1")
    assert {row["name"] for row in farm.good("list")["agents"]} == {"cloud", "local"}
    assert farm.tool("spawn", name="local", prompt="x")["code"] == "name_in_use"
    taken = farm.tool("spawn", environment="machine", machine="m1", name="cloud", prompt="x")
    assert taken["code"] == "name_in_use"
    pages = {}
    until(lambda: pages.update({p["name"]: p for p in farm.good("wait", timeout=1)["ready"]}) or len(pages) == 2)
    assert "cloud hi" in pages["cloud"]["text"] and pages["local"]["environment"] == "machine"
    farm.good("close", name="cloud")
    farm.good("close", name="local")


def test_unread_answer_and_foreign_options(farm):
    farm.add("m1")
    farm.spawn()
    until(lambda: farm.good("list", name="w")["agents"][0]["status"] == "completed")
    held = farm.good("close", name="w")
    assert held["status"] == "unread_results" and not held["name_free"]
    receipt = farm.good("wait", names=["w"], include_text=False)["ready"][0]
    assert receipt["status"] == "completed" and "text" not in receipt
    for tool, args in (
        ("result", dict(extract_files=True)),
        ("send", dict(message="x", files=["a"])),
        ("result", dict(expected_generation_id="0" * 32)),
    ):
        assert farm.tool(tool, name="w", **args)["code"] in ("validation_error", "generation_mismatch")
    for extra in (dict(network=False), dict(files=["a"]), dict(tailnet=True), dict(context_window=60000)):
        spawn = dict(environment="machine", machine="m1", name="x", prompt="hello")
        assert farm.tool("spawn", **spawn, **extra)["code"] == "validation_error"
    assert farm.tool("spawn", name="x", prompt="hello", machine="m1")["code"] == "validation_error"
    assert farm.good("close", name="w", discard_unread=True)["status"] == "closed"


def test_activity_and_capabilities(farm):
    farm.add("m1")
    farm.spawn(prompt="one\nSLEEP 2\ntwo")
    seen = []
    until(lambda: seen.extend(farm.good("wait", names=["w"], activity=True, timeout=1)["activity"]) or len(seen) > 1)
    assert any("done one" in event["message"] for event in seen)
    slot = farm.tool("capabilities", slot_only=True)
    assert "does not use the managed slot" in json.dumps(slot)
    assert slot["machines"]["names"] == ["m1"]


def test_no_secret_in_a_command_line(farm):
    host = farm.add("m1")
    farm.spawn(prompt="SLEEP 2")
    farm.phase("w", "working")
    secret = next(host.rglob("client-home/token")).read_bytes()
    lines, ours = b"", b""
    for entry in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            lines += (line := entry.read_bytes())
            # Programs of other people on this computer can have a digest in their command line.
            if str(farm.folder).encode() in line + (entry.parent / "environ").read_bytes():
                ours += line
        except OSError:
            continue
    log = (farm.home / ".dot_bridge/machines/machines.json").read_bytes()
    assert b"exec" in ours and secret not in lines and secret not in log
    assert not re.search(rb"[0-9a-f]{64}", ours)


def test_wait_returns_when_any_worker_ends(farm):
    """Several machines, one wait, no SSH process for it: the standing connections carry the calls."""
    hosts = [farm.add(name) for name in ("m1", "m2", "m3")]
    for number, name in enumerate(("m1", "m2", "m3")):
        farm.up(name)
        farm.spawn(f"w{number}", name, "SLEEP 60" if number != 1 else "SLEEP 5")
    before = [(host / "calls").read_text().count("call") for host in hosts]
    pages = []
    until(lambda: pages.extend(farm.good("wait", names=["w0", "w1", "w2"], timeout=2)["ready"]) or pages)
    assert [page["name"] for page in pages] == ["w1"]
    row = machine_workers._read(
        next(
            p
            for p in (farm.home / ".dot_bridge/machines/workers").glob("*.json")
            if json.loads(p.read_text())["name"] == "w1"
        )
    )
    turn = row["turns"][0]
    assert turn["collected_at"] - turn["ended_at"] < 3
    assert [(host / "calls").read_text().count("call") for host in hosts] == before


def test_status_shows_tokens_and_the_last_line(farm):
    farm.add("m1")
    farm.spawn(prompt="first\nSLEEP 6")
    until(lambda: "done first" in farm.good("list", name="w")["agents"][0].get("last_line", ""))
    farm.one()
    farm.good("send", name="w", message="two")
    farm.one()
    shown = farm.good("list", name="w")["agents"][0]
    assert shown["usage_total"] == dict(input_tokens=20, cached_input_tokens=8, output_tokens=4)
    assert shown["last_line"].startswith("DONE")


def test_cli_operates_machine_without_switching_provider(farm, capsys, monkeypatch):
    from dot_bridge import gateway
    from dot_bridge.cli import main

    farm.add("m1")
    config = farm.home / "config.toml"
    config.write_text('model_provider = "openai"\n')
    (farm.home / "models_cache.json").unlink()
    monkeypatch.setattr(gateway, "_active", lambda root: True)
    before = config.read_bytes()

    def cli(*args):
        assert main(["--codex-home", str(farm.home), "machine", *args, "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    assert cli("check", "m1")["ready"]
    file = farm.folder / "prompt.txt"
    file.write_text("first")
    assert cli("run", "m1", "task", str(file))["submission"] == "confirmed"
    until(lambda: cli("status", "m1")[0]["status"] == "completed", 20)
    assert "message 1" in cli("answer", "m1", "task")["text"]
    marker = farm.folder / "started"
    file.write_text(f"COUNT {marker}\nSLEEP 60")
    assert cli("send", "m1", "task", str(file))["submission"] == "confirmed"
    until(marker.exists)
    assert cli("kill", "m1", "task")["stopped"]
    assert config.read_bytes() == before


def test_large_answer_is_never_delivered_as_complete(farm, capsys):
    from dot_bridge.cli import main

    farm.add("m1")
    farm.spawn(prompt=f"BIG {1 << 20}")
    farm.one(include_text=False)
    assert main(["--codex-home", str(farm.home), "machine", "answer", "m1", "w"]) == 0
    assert "whole file" in capsys.readouterr().err
    refused = farm.tool("result", name="w", save_to="out/answer.md")
    assert "whole file" in refused["error"] and not (farm.folder / "out/answer.md").exists()
    partial = farm.good("result", name="w", save_to="out/answer.md", allow_partial=True)
    assert partial["save_scope"] == "partial_answer" and partial["answer_cut"]


def test_status_refreshes_after_the_pc_clock_moves_back(farm):
    import time

    from dot_bridge.machine_workers import MachineWorkers

    farm.add("m1")
    release = farm.folder / "continue"
    farm.spawn(prompt=f"UNTIL {release}")
    workers = MachineWorkers.of(farm.session.team)
    with workers.edit("w") as box:
        box["row"]["observed_at"] = box["row"]["created_at"] = time.time() + 3600
    release.touch()
    until(
        lambda: any(
            json.loads(path.read_text()).get("state") == "finished"
            for path in (farm.folder / "hosts").rglob("state.json")
        )
    )
    until(lambda: farm.good("list", name="w")["agents"][0]["status"] == "completed", 5)
    assert farm.good("list", name="w")["agents"][0]["age_s"] >= 0


def test_machine_reservation_receipt_is_scoped_to_its_custody(farm):
    farm.add("m1")
    farm.spawn(request_key="daily-run")
    farm.one()
    workers = machine_workers.MachineWorkers.of(farm.session.team)
    with workers.edit("w") as box:
        original = box["row"]["custody"]
        box["row"]["custody"] = ["http", "other"]
    try:
        result = farm.tool(
            "spawn", environment="machine", machine="m1", name="w", prompt="hello", request_key="daily-run"
        )
        assert result.get("code") == "name_in_use" and "last_line" not in result
    finally:
        with workers.edit("w") as box:
            box["row"]["custody"] = original


@pytest.mark.parametrize("contents", ['{"version": 0}', '{"version": 1,'])
def test_spawn_preserves_an_unreadable_reservation(farm, contents):
    farm.add("m1")
    workers = machine_workers.MachineWorkers.of(farm.session.team)
    workers.root.mkdir(exist_ok=True)
    reservation = workers._path("w")
    reservation.write_text(contents)
    receipt = farm.tool("spawn", environment="machine", machine="m1", name="w", prompt=farm.count("w"))
    assert receipt.get("code") == "invalid_registry"
    assert reservation.read_text() == contents and farm.runs("w") == 0


def test_repeated_cli_kill_leaves_a_new_followup_running(farm, monkeypatch, capsys):
    from dot_bridge import machines
    from dot_bridge.cli import main

    farm.add("m1")
    farm.spawn(prompt="SLEEP 60")
    requests = []
    original = machines.call

    def capture(home, name, op, request=None, **options):
        if op == "stop":
            requests.append(request.copy())
        return original(home, name, op, request, **options)

    monkeypatch.setattr(machines, "call", capture)
    assert main(["--codex-home", str(farm.home), "machine", "kill", "m1", "w", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["stopped"]
    farm.one()
    release = farm.folder / "finish"
    farm.good("send", name="w", message=f"UNTIL {release}")
    # The first stop was delivered but its reply was lost. Replay the exact wire request.
    original(farm.home, "m1", "stop", requests[0])
    release.touch()
    assert farm.one()["status"] == "completed"


@pytest.mark.parametrize("journal_fault", ["locked", "broken", "slow", "full"], indirect=True)
def test_worker_finishes_with_a_faulty_journal(tmp_path, journal_fault):
    import time
    from types import SimpleNamespace

    workers = machine_workers.MachineWorkers(SimpleNamespace(root=tmp_path / ".dot_bridge" / "workers"))
    with journal_fault(tmp_path):
        start = time.monotonic()
        with workers.edit("unit") as box:
            box["row"] = {"version": 1, "turns": [{"id": "1", "state": "done", "turn": 1, "status": "completed"}]}
        assert time.monotonic() - start < 1
        assert json.loads(workers._path("unit").read_text())["turns"][0]["state"] == "done"


@pytest.mark.parametrize("mode", ["policy", "stream policy"])
def test_machine_policy_refusal_ends_the_turn(farm, mode):
    farm.add("m1")
    farm.gateway.mode = mode
    farm.spawn(prompt="MODEL x\nMODEL x")
    page = farm.one()
    assert "service reason" in (page.get("error") or "")
    assert page["error_code"] == "cyber_policy" and page["outcome"] == "refused"
    assert page["retry_safe"] is False and not page.get("suggested_action")
    assert len([r for r in farm.gateway.seen if r[0] == "/v1/responses"]) == 1


def test_machine_run_policy(farm, capsys):
    from dot_bridge.cli import main

    farm.add("m1")
    farm.gateway.mode = "policy"
    prompt = farm.folder / "task.txt"
    prompt.write_text("MODEL x\nMODEL x")
    assert main(["--codex-home", str(farm.home), "--json", "machine", "run", "m1", "w", str(prompt)]) == 0
    capsys.readouterr()
    page = farm.one()
    assert page["error_code"] == "cyber_policy" and not page["retry_safe"]
    assert sum(path == "/v1/responses" for path, _, _ in farm.gateway.seen) == 1


def test_concurrent_discovery_records_a_lead_worker_once(farm, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from machine_harness import Crew
    from test_machine_crew import model_of

    from dot_bridge import machines

    crew = Crew(farm, "m1", "m2")
    crew("m1", "run", "m2", "part", crew.order("m1", "finished"), *model_of(crew))
    records = machine_workers.MachineWorkers.of(farm.session.team)
    listed = Barrier(2)
    original = machines.call

    def simultaneous(*args, **kwargs):
        response = original(*args, **kwargs)
        if args[2] == "list":
            listed.wait(timeout=10)
        return response

    monkeypatch.setattr(machines, "call", simultaneous)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(records.learn, ["m2", "m2"]))
    assert [row["name"] for row in records.rows()] == ["part"]


@pytest.mark.parametrize("known", [False, True])
def test_missing_machine_offers_a_worker_step(tmp_path, monkeypatch, known):
    from types import SimpleNamespace
    from dot_bridge import machines, machine_workers
    from dot_bridge.errors import ValidationError

    monkeypatch.setattr(machines, "load", lambda home: {"dev": {}} if known else {})
    workers = SimpleNamespace(home=tmp_path)
    args = dict(environment="machine", name="work", prompt="check")
    with pytest.raises(ValidationError) as exc:
        machine_workers.MachineWorkers._check_spawn(workers, args)
    assert "dot_bridge" not in str(exc.value)
    assert ("worker_spawn" if known else "operator") in str(exc.value)
    if known:
        assert "Registered: dev" in str(exc.value)
        machine_workers.MachineWorkers._check_spawn(workers, dict(args, machine="dev"))


def test_terminal_gateway_conflict_keeps_the_worker_conversation(farm):
    farm.add("fixture")
    farm.gateway.mode = lambda handler: handler.send(
        409, {"error": {"code": "conversation_conflict", "message": "Check the original turn."}}
    )
    worker = farm.spawn(machine="fixture", prompt="MODEL check\nFAIL transport ended")
    page = farm.one()
    assert (page["status"], page["error_code"], page["reason"]) == (
        "failed",
        "conversation_conflict",
        "gateway_refused",
    )
    farm.gateway.mode = "ok"
    farm.good("send", name="w", message="MODEL continue")
    resumed = farm.one()
    assert resumed["status"] == "completed" and resumed["generation_id"] == worker["generation_id"]


def test_process_check_separates_a_nested_worker_from_its_launcher(tmp_path, monkeypatch):
    import os
    import subprocess
    from types import SimpleNamespace

    marker = "DOT_BRIDGE_MACHINE_TURN"
    monkeypatch.setenv(marker, "enclosing-turn")
    probe = SimpleNamespace(folder=tmp_path)

    def start(value, label):
        return subprocess.Popen(
            [sys.executable, "-c", "import sys; print(1, flush=True); sys.stdin.read()", label],
            env={**os.environ, "HOME": str(tmp_path), marker: value},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

    with start("enclosing-turn", "control-probe") as control, start("test-turn", "worker-probe") as worker:
        try:
            assert control.stdout.readline() == worker.stdout.readline() == b"1\n"
            assert not stand_ins(probe, "control-probe")
            assert len(stand_ins(probe, "worker-probe")) == 1
        finally:
            control.stdin.close()
            worker.stdin.close()
