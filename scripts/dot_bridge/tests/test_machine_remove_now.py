# SPDX-License-Identifier: 0BSD
"""Removal waits for local SSH teardown, even during a configuration probe."""

import sys

import psutil
import pytest
from machine_harness import LocalSupervisor, until
from test_ssh_family import argv

from dot_bridge import machine_supervisor as service, machines


@pytest.mark.parametrize("probe", [True, False])
def test_remove_waits_for_local_tree(tmp_path, monkeypatch, probe):
    home = tmp_path / "home"
    home.mkdir()
    ids = tmp_path / "ids"
    calls = []

    def launch(*args):
        calls.append(True)
        return argv(ids, "hold")

    if probe:
        monkeypatch.setattr(service, "config_argv", launch)
    else:

        async def clear(*args):
            return []

        monkeypatch.setattr(service.Supervisor, "config_conflicts", clear)
    monkeypatch.setattr(service, "ssh_argv", launch)
    machines.add(home, "a", ssh_program=sys.executable)
    owner = LocalSupervisor(home)
    try:
        until(lambda: ids.exists() and ids.stat().st_size)
        tree = [psutil.Process(int(word)) for word in ids.read_text().split()]
        assert "notice" not in machines.remove(home, "a")
        assert "a" not in owner.value.tasks
        _, alive = psutil.wait_procs(tree, timeout=0.25)
        assert not alive
        assert len(calls) == 1
    finally:
        owner.close()
