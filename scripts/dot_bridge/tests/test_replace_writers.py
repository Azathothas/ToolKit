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
    monkeypatch.setattr(replace_writers, "owner", lambda process: 1000 if uid == "own" else uid)
    assert replace_writers.inspect(tmp_path, [7], alone=alone) == {"pids": [], "complete": complete}
