# SPDX-License-Identifier: 0BSD
"""One MCP call can start independent workers on a registered machine."""

import sys
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("The machine side is a Linux program.", allow_module_level=True)

from machine_harness import farm as farm
from machine_harness import LocalSupervisor, make_host, until

from dot_bridge import machines
from dot_bridge.env_access import Environments


def test_four_machine_assignments_and_replay(farm):
    # Start at the record returned by compute up. The SSH stand-in locates the
    # simulated guest relative to the config file supplied by machine add --lease.
    handle = "env-" + "a" * 32
    manager = Environments(farm.home, None, None)
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    manager._save({handle: {"mode": "draft", "compute": {"alias": "dev"}}})
    registered = machines.add(farm.home, "m1", lease="dev")
    assert registered["host"] == handle + ".dbr"
    make_host(Path(registered["ssh_config"]).parent, registered["host"])
    farm.supervisor = LocalSupervisor(farm.home)
    farm.up()
    names = ["first", "second", "third", "fourth"]
    gate = farm.folder / "release"
    args = dict(
        machine="m1",
        environment="machine",
        request_key="first-run",
        assignments=[dict(name=name, prompt=farm.count(name) + f"UNTIL {gate}\nMODEL {name}") for name in names],
    )
    receipt = farm.good("spawn", **args)
    assert receipt["next_call"]["arguments"]["names"] == names
    assert len({part["generation_id"] for part in receipt["workers"]}) == 4
    until(lambda: all(farm.runs(name) == 1 for name in names))
    # A list can still show the last look at the machine, from just before the program began there: queued.
    until(lambda: all(row["status"] == "running" for row in farm.good("list")["agents"]))
    assert all(part["replayed"] for part in farm.good("spawn", **args)["workers"])
    gate.touch()
    pages = farm.finish(*names)
    assert all(f"model says {name}" in pages[name]["text"] for name in names)
    assert {Path(page["workdir"]).name for page in pages.values()} == set(names)
    assert all(farm.runs(name) == 1 for name in names)


def test_machine_batch_validation_and_partial_receipt(farm):
    farm.add("m1")
    pair = [dict(name="first", prompt="hello"), dict(name="second", prompt="hello")]
    args = dict(machine="m1", environment="machine", assignments=pair)
    for fields in (dict(assignments=[pair[0], pair[0]]), dict(workdir="/shared"), dict(network=False)):
        assert farm.tool("spawn", **(args | fields))["code"] == "validation_error"
    assert not farm.good("list")["agents"]
    farm.spawn("first")
    receipt = farm.tool("spawn", **args)
    assert receipt["status"] == "partial_failure"
    assert receipt["workers"][0]["code"] == "name_in_use"
    assert receipt["next_call"]["arguments"]["names"] == ["second"]


def test_refused_machine_batch_reports_tool_error(farm):
    args = dict(environment="machine", machine="unregistered", assignments=[dict(name="first", prompt="hello")])
    request = dict(id=1, method="tools/call", params=dict(name="worker_spawn", arguments=args))
    result = farm.session.handle_message(request)["result"]
    assert result["isError"]
    assert result["structuredContent"]["code"] == "machine_unknown"
    assert result["structuredContent"]["workers"][0]["name"] == "first"
