# SPDX-License-Identifier: 0BSD
"""Measure isolated interpreters, including the scripted HTTP gateway's full record scan."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys

import psutil
import pytest
from test_mcp_front import HELLO, READY, LIST, plain_environment


def test_gateway_peak_with_history_and_thirty_turns(tmp_path):
    env = os.environ.copy()
    if sys.platform == "linux":
        env["MALLOC_ARENA_MAX"] = "2"
    done = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("gateway_memory_workload.py")), str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert done.returncode == 0, done.stderr[-1000:]
    usage = json.loads(done.stdout)
    print(f"Gateway peak {usage['peak_mib']:.1f} MiB")
    assert usage["peak_mib"] < 140, usage


@pytest.mark.parametrize("cached", [False, True], ids=["first", "cached"])
def test_idle_mcp_after_tools_list(tmp_path, cached):
    home = tmp_path / "codex"
    (home / ".dot_bridge").mkdir(parents=True)
    env = plain_environment(tmp_path)
    command = [sys.executable, "-P", "-m", "dot_bridge", "--codex-home", str(home), "mcp"]
    handshake = "".join(json.dumps(message) + "\n" for message in (HELLO, READY, LIST))
    if cached:
        warm = subprocess.run(
            command, input=handshake, cwd=tmp_path, env=env, text=True, capture_output=True, timeout=60, check=True
        )
    with subprocess.Popen(
        command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=tmp_path, env=env, text=True
    ) as child:
        try:
            child.stdin.write(handshake)
            child.stdin.flush()
            with ThreadPoolExecutor(1) as reader:
                try:
                    replies = [reader.submit(child.stdout.readline).result(timeout=60) for _ in range(2)]
                    assert json.loads(replies[0])["id"] == HELLO["id"]
                    assert json.loads(replies[1])["result"]["tools"]
                    if cached:
                        assert "".join(replies) == warm.stdout
                except BaseException:
                    child.kill()
                    raise
            process = psutil.Process(child.pid)
            # The Windows launcher and interpreter share mapped images. Budget 32 MiB of private
            # allocations across both, excluding shared pages counted in each working set.
            metric, limit = ("private", 32) if sys.platform == "win32" else ("rss", 36)
            # The first server builds the listing and stays available for calls.
            # Only this start may keep one runtime resident (0.2.2 used 49.7 MiB RSS).
            if not cached:
                limit = 50
            processes = [process, *process.children(recursive=True)]
            if sys.platform == "linux":
                assert len(processes) == 1
            mib = sum(getattr(p.memory_info(), metric) for p in processes) / 1024**2
            print(f"Idle MCP {metric} {mib:.1f} MiB")
            assert mib < limit, mib
        finally:
            child.kill()
