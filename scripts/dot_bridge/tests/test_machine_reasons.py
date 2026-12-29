# SPDX-License-Identifier: 0BSD
"""Why a machine worker stopped: a typed code and one sentence, never taken from the words of a model."""

import json
import os
import sys

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import end_host, until
from machine_harness import farm as farm

from dot_bridge import dot_limits, machine_workers


def other_boot(farm):
    """What a restart leaves behind: every process is gone, and the files name an earlier boot."""
    end_host(farm.folder / "hosts")
    for name in ("state.json", "runner.json"):
        for path in (farm.folder / "hosts").rglob(name):
            row = json.loads(path.read_text())
            for part in (row, row.get("child") or {}):
                if "boot" in part:
                    part["boot"] = "11111111-1111-1111-1111-111111111111"
            path.write_text(json.dumps(row))


def shown(farm, name="w"):
    return farm.good("list", name=name)["agents"][0]


def test_a_restart_is_named_and_send_goes_on(farm):
    farm.add("m1")
    farm.spawn(prompt=farm.count("w") + "SLEEP 60")
    until(lambda: farm.runs("w"))
    other_boot(farm)
    page = farm.one()
    assert (page["error_code"], page["reason"]) == ("interrupted", "machine_restarted")
    assert "was restarted" in page["error"] and "worker_send" in page["error"]
    assert shown(farm)["reason"] == "machine_restarted"
    farm.good("send", name="w", message="go on")
    page = farm.one()
    assert page["status"] == "completed" and "message 2" in page["text"] and "reason" not in page


def test_a_killed_worker_is_no_restart(farm):
    farm.add("m1")
    farm.spawn(prompt=farm.count("w") + "SLEEP 60")
    until(lambda: farm.runs("w"))
    end_host(farm.folder / "hosts")
    page = farm.one()
    assert (page["error_code"], page["reason"]) == ("interrupted", "killed_on_machine")
    assert "restarted" not in page["error"]


@pytest.mark.parametrize("disk, reason", [("new", "new_disk"), ("same", "files_gone")])
def test_an_empty_machine_and_deleted_files_are_told_apart(farm, disk, reason):
    host = farm.add("m1")
    farm.spawn(prompt="SLEEP 60")
    farm.phase("w", "working")
    end_host(farm.folder / "hosts")
    if disk == "new":
        os.rename(host / "dir", host / "old")
    else:
        (workers,) = host.glob("dir/*/workers")
        os.rename(workers, host / "old")
    page = farm.one()
    assert (page["error_code"], page["reason"]) == ("worker_lost", reason)
    assert ("NEW DISK" in page["error"]) == (disk == "new")


def test_an_empty_account_says_when_it_opens_and_send_goes_on(farm, monkeypatch):
    host = farm.add("m1")
    farm.up()
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(reset_at="2026-12-29T03:36:00+00:00"))
    farm.gateway.mode = "limit"
    farm.spawn(prompt="MODEL x\nFAIL the client only knows some words")
    page = farm.one()
    assert (page["error_code"], page["reason"]) == ("dot_worker_limit", "credit_limit")
    assert "open again at 2026-12-29T03:36:00+00:00" in page["error"]
    # The machine has the typed reason too, so a lead on another machine can read it without this PC.
    until(lambda: list(host.rglob("refusal.json")))
    (note,) = host.rglob("refusal.json")
    note = json.loads(note.read_text())
    assert (note["code"], note["reset_at"]) == ("dot_worker_limit", "2026-12-29T03:36:00+00:00")
    farm.gateway.mode = "ok"
    farm.good("send", name="w", message="MODEL y")
    page = farm.one()
    assert page["status"] == "completed" and "model says y" in page["text"] and "message 2" in page["text"]


def test_a_refusal_that_the_client_got_over_is_taken_back(farm):
    host = farm.add("m1")
    farm.up()
    farm.gateway.mode = "limit"
    farm.spawn(prompt=f"MODEL x\nUNTIL {farm.folder / 'go'}\nMODEL y\nFAIL out of credits, usage limit reached")
    until(lambda: list(host.rglob("refusal.json")))
    farm.gateway.mode = "ok"
    (farm.folder / "go").touch()
    page = farm.one()
    # The words of the client speak of a limit. They decide nothing.
    assert (page["error_code"], page["reason"]) == ("worker_failed", "client_failed")
    until(lambda: not list(host.rglob("refusal.json")))


def test_too_large_and_refused_say_that_the_conversation_ends(farm):
    farm.add("m1")
    farm.gateway.mode = "too large"
    farm.spawn(prompt="MODEL x\nFAIL no")
    page = farm.one()
    assert (page["error_code"], page["reason"]) == ("payload_too_large", "too_large")
    assert "too large" in page["error"] and "worker_spawn" in page["error"]
    farm.gateway.mode = "policy"
    farm.spawn("v", prompt="MODEL x")
    page = farm.one("v")
    assert (page["error_code"], page["reason"]) == ("cyber_policy", "refused_by_policy")
    assert "will not be repeated" in page["error"] and "service reason" in page["error"]


def test_a_worker_of_an_earlier_version_still_gets_its_reason(farm):
    """Records and state files without a boot id and without the id of the disk."""
    host = farm.add("m1")
    farm.spawn(prompt="SLEEP 60")
    farm.phase("w", "working")
    end_host(farm.folder / "hosts")
    for path in host.rglob("state.json"):
        row = json.loads(path.read_text())
        row.pop("boot", None)
        row["child"]["boot"] = "11111111-1111-1111-1111-111111111111"
        path.write_text(json.dumps(row))
    assert farm.one()["reason"] == "machine_restarted"
    farm.good("send", name="w", message="SLEEP 60")
    farm.phase("w", "working")
    mine = machine_workers.MachineWorkers.of(farm.session.team)
    with mine.edit("w") as box:
        box["row"].pop("disk")
    end_host(farm.folder / "hosts")
    os.rename(host / "dir", host / "old")
    assert farm.one()["reason"] == "files_gone"


def test_a_client_that_was_killed_alone_names_the_signal(farm):
    """The kernel takes the largest program when memory ends, and that is the client and not its runner."""
    import signal

    from machine_harness import on_host

    farm.add("m1")
    farm.spawn(prompt=farm.count("w") + "SLEEP 60")
    until(lambda: farm.runs("w"))
    for pid in on_host(farm, "m1", "--json"):
        os.kill(pid, signal.SIGKILL)
    page = farm.one()
    assert (page["error_code"], page["reason"]) == ("worker_failed", "killed_on_machine")
    assert "signal 9" in page["error"]


@pytest.mark.parametrize(
    "code,field",
    [("gateway_share_limit", "retry_at"), ("usage_limit_exceeded", "reset_at"), ("dot_worker_limit", "retry_after")],
)
def test_last_limit_is_reported_by_turn(farm, code, field):
    from dot_bridge import machine_work, machines

    farm.add("m1")
    when = "2030-01-01T00:00:00+00:00"
    farm.gateway.mode = dict(stream=field == "retry_after", error={"code": code, field: when})
    farm.spawn(prompt="MODEL x\nFAIL unrelated client error")
    page = farm.one()
    view = shown(farm)
    for result in (page, farm.good("result", name="w"), view, machine_work.shown("m1", view)):
        assert result["error_code"] == code
        assert result["retry_at"] == when
        assert when in result["suggested_action"]
        assert "worker_send" in result["suggested_action"]
    listed = machines.listing(farm.home)["machines"][0]["worker_status"]["w"]
    assert (listed["error_code"], listed["retry_at"]) == (code, when)
    assert "machine send m1 w FILE" in listed["suggested_action"]


def test_place_wait_is_live_and_scoped_to_the_request(farm):
    import threading
    from dot_bridge import machines, machine_work, machine_rules

    arrived, open_place, finish = threading.Event(), threading.Event(), threading.Event()

    def hold(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(b": dot-bridge waiting\n\n")
        arrived.set()
        open_place.wait(30)
        handler.wfile.write(b": dot-bridge admitted\n\n")
        finish.wait(30)
        handler.wfile.write(b'data: {"type":"response.completed"}\n\n')

    farm.add("m1")
    farm.up()
    farm.gateway.mode = hold
    farm.spawn(prompt="MODEL x")
    try:
        assert arrived.wait(10)
        until(lambda: "waiting_since" in shown(farm), 8)
        view = shown(farm)
        assert view["status"] == "running"
        assert view["phase"].startswith("waits for a place since ")
        assert view["phase"] in machine_rules.table([machine_work.shown("m1", view)])
        assert machines.listing(farm.home)["machines"][0]["worker_status"]["w"]["phase"] == view["phase"]
        open_place.set()
        until(lambda: shown(farm)["phase"] == "working", 8)
        assert "waiting_since" not in shown(farm)
    finally:
        open_place.set()
        finish.set()
    assert farm.one()["status"] == "completed"


def test_closed_share_without_retry_time_names_the_operator(farm):
    from dot_bridge import machines

    farm.add("m1")
    farm.gateway.mode = dict(error={"code": "gateway_share_limit", "max": 0, "until": "2030-01-01T00:00:00Z"})
    farm.spawn(prompt="MODEL x\nFAIL unrelated client error")
    page = farm.one()
    for result in (page, shown(farm), machines.listing(farm.home)["machines"][0]["worker_status"]["w"]):
        assert result["error_code"] == "gateway_share_limit" and result["retry_at"] is None
        assert "gateway operator" in result["suggested_action"]
