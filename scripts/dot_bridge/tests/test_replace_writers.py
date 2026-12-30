# SPDX-License-Identifier: 0BSD
import subprocess
import sys

import pytest


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux lease process inventory")
def test_open_workspace_writer_keeps_even_unchanged_bytes(tmp_path):
    from dot_bridge import replace_writers

    command = [
        sys.executable,
        "-c",
        "import sys; f=open(sys.argv[1],'ab');print('ready',flush=True);sys.stdin.readline()",
        str(tmp_path / "pending"),
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            found = replace_writers.inspect(tmp_path, [child.pid])
            assert found["pids"] == [child.pid] and found["complete"]
        finally:
            child.communicate("\n")
    assert replace_writers.inspect(tmp_path, [child.pid]) == {"pids": [], "complete": True}


@pytest.mark.parametrize(
    "uid,alone,complete", [(0, True, True), (0, False, False), (None, True, False), ("own", True, False)]
)
def test_a_machine_without_sudo_can_finish_its_look(tmp_path, monkeypatch, uid, alone, complete):
    """Seen live: a plain lease has no sudo and runs processes of the platform. The look never ended there."""
    from dot_bridge import replace_writers

    def hidden(process, prefix):
        raise PermissionError(13, "hidden")

    monkeypatch.setattr(replace_writers.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(replace_writers, "writing", hidden)
    monkeypatch.setattr(replace_writers, "ended", lambda process: False)
    monkeypatch.setattr(replace_writers, "owner", lambda process: 1000 if uid == "own" else uid)
    assert replace_writers.inspect(tmp_path, [7], alone=alone) == {"pids": [], "complete": complete}


def test_a_process_that_is_over_holds_no_file(tmp_path, monkeypatch):
    """Seen live: the helpers of the group door ended with the swap and nobody collected them. --end-old then failed
    at its last step each time."""
    from dot_bridge import replace_writers

    (tmp_path / "status").write_text("Name:\tpodnet\nState:\tZ (zombie)\nUid:\t1000\t1000\n")
    assert replace_writers.ended(tmp_path)
    (tmp_path / "status").write_text("Name:\tZ\nState:\tS (sleeping)\nUid:\t1000\t1000\n")
    assert not replace_writers.ended(tmp_path)

    def hidden(process, prefix):
        raise PermissionError(13, "hidden")

    monkeypatch.setattr(replace_writers.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(replace_writers, "writing", hidden)
    monkeypatch.setattr(replace_writers, "owner", lambda process: 1000)
    monkeypatch.setattr(replace_writers, "ended", lambda process: True)
    assert replace_writers.inspect(tmp_path, [7], alone=True) == {"pids": [], "complete": True}


def test_a_plain_lease_is_never_asked_for_sudo(monkeypatch):
    from dot_bridge import compute_replace_work as work
    from dot_bridge.errors import BridgeError

    asked = []
    monkeypatch.setattr(work, "recorded_disk", lambda *a: ({"compute": {}}, {}))

    def on_machine(manager, row, argv, limit):
        asked.append(argv[0])
        return {"exit_code": 0, "stdout": '{"pids": [], "complete": false, "sessions": false}'}

    monkeypatch.setattr(work.compute_fleet_look, "on_machine", on_machine)
    with pytest.raises(BridgeError, match="could not be inspected"):
        work.workspace_idle(None, {"handle": "old"})
    assert asked == ["/usr/bin/python3"]


def test_terminal_buffer_blocks_replacement_without_writable_descriptor(monkeypatch):
    import json
    from dot_bridge import compute_replace_work as work, replace_writers
    from dot_bridge.errors import BridgeError

    monkeypatch.setattr(work, "recorded_disk", lambda *a: ({"compute": {}}, {}))
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **k: "pts/2 S nano notes\n")

    def inspect(manager, row, argv, timeout):
        found = dict(pids=[], complete=True)
        if argv[-1] == "sessions":
            found["sessions"] = replace_writers.session_work()
        return dict(exit_code=0, stdout=json.dumps(found))

    monkeypatch.setattr(work.compute_fleet_look, "on_machine", inspect)
    with pytest.raises(BridgeError, match="Terminal work"):
        work.workspace_idle(None, {"handle": "old"})


def test_git_waiting_for_a_hook_is_busy_without_an_open_descriptor(tmp_path, monkeypatch):
    from dot_bridge import replace_writers

    proc = tmp_path / "process"
    (proc / "fd").mkdir(parents=True)
    (proc / "maps").write_text("")
    (proc / "comm").write_text("git\n")
    monkeypatch.setattr(replace_writers.os, "readlink", lambda path: "/workspace/project")
    assert replace_writers.writing(proc, "/workspace/")
    assert not replace_writers.writing(proc, "/workspace/elsewhere/")
