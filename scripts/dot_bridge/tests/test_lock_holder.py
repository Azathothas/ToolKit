# SPDX-License-Identifier: 0BSD
"""A lock that stays taken: the message names the program that has it and the next step."""

import json
import os
import subprocess
import sys

import pytest
from filelock import FileLock

from dot_bridge import cli, lock_holder

HOLD = "import sys; from filelock import FileLock; k=FileLock(sys.argv[-1]); k.acquire(); print('held', flush=True); input()"

pytestmark = pytest.mark.skipif(sys.platform == "darwin", reason="The system has no list of lock holders.")


@pytest.fixture
def held(tmp_path):
    """A lock in another process, whose command line has a private value."""
    path = tmp_path / "draft.lock"
    argv = [sys.executable, "-c", HOLD, "dot_bridge", "--codex-home", "private-home", "configuration", "update", path]
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout.readline().strip() == "held"
        yield path, proc
        proc.communicate("\n", timeout=30)


def programs(proc):
    """On Windows the python of an environment is a small starter of the real one."""
    import psutil

    return {proc.pid, *(child.pid for child in psutil.Process(proc.pid).children(recursive=True))}


def test_the_holder_is_named_without_private_values(held):
    path, proc = held
    text = lock_holder.refusal(path)
    assert "holds draft.lock" in text and "dot_bridge configuration update" in text and "running since" in text
    assert any(f"process {pid}," in text for pid in programs(proc))
    assert "private-home" not in text and "repeat the command" in text


def test_a_free_or_missing_lock_names_nobody(tmp_path):
    assert lock_holder.holders(tmp_path / "none.lock") == []
    assert "does not name its holder" in lock_holder.refusal(tmp_path / "none.lock")


def test_this_program_itself(tmp_path):
    path = tmp_path / "own.lock"
    with FileLock(str(path)):
        assert lock_holder.holders(path) == ["this program itself, in another task"]


def test_a_command_names_the_holder(held, monkeypatch, capsys):
    path, proc = held

    def profiles(*_args, **_options):
        with FileLock(str(path), timeout=0.1):
            pytest.fail("The lock was free.")

    monkeypatch.setattr(cli, "discover_profiles", profiles)
    assert cli.main(["--json", "profiles"]) == 1
    answer = json.loads(capsys.readouterr().out)
    assert answer["code"] == "busy" and any(f"process {pid}," in answer["error"] for pid in programs(proc))


def test_a_tool_names_the_holder_but_not_to_a_remote_caller(held, tmp_path, monkeypatch):
    from dot_bridge import compute_calls
    from test_mcp_compute import call
    from test_mcp_profiles import multi

    path, proc = held

    def inventory(*_args, **_options):
        with FileLock(str(path), timeout=0.1):
            pytest.fail("The lock was free.")

    server, _ = multi(tmp_path, 1, tool_set="compute")
    monkeypatch.setattr(compute_calls, "inventory", inventory)
    try:
        answer, failed = call(server, "compute_list", profile="p0", offline=True)
    finally:
        server.close()
    assert failed and answer["code"] == "busy"
    assert any(f"process {pid}," in answer["error"] for pid in programs(proc))
    with pytest.raises(TimeoutError) as refused:
        FileLock(str(path), timeout=0).acquire()
    remote = str(lock_holder.error(refused.value, http=True))
    assert str(os.getpid()) not in remote and "process" not in remote and path.name not in remote
