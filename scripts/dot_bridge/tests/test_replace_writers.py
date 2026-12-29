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
