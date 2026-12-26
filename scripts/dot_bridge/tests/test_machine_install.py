# SPDX-License-Identifier: 0BSD
"""Exercise the machine installer using local release archives."""

import hashlib
import io
import platform
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("The machine installer runs on Linux", allow_module_level=True)

from dot_bridge import machine_agent as agent
from dot_bridge.machine_link import message, parse_line


def release(folder, version):
    items = []
    for name in (agent.CLIENT, agent.COMPANION):
        archive = folder / f"{name}-{version}.tgz"
        with tarfile.open(archive, "w:gz") as bundle:
            content = f"#!/bin/sh\necho {version}\n".encode()
            member = tarfile.TarInfo(name)
            member.size = len(content)
            bundle.addfile(member, io.BytesIO(content))
        items.append(dict(name=name, sha256=hashlib.sha256(archive.read_bytes()).hexdigest(), url=archive.as_uri()))
    return items


def test_failed_companion_download_preserves_working_pair(tmp_path):
    root = tmp_path / "installed"
    req = dict(dir=str(root), files={platform.machine(): release(tmp_path, "1.0.0")})
    agent.op_install(req)
    files = release(tmp_path, "2.0.0")
    files[-1]["sha256"] = "0" * 64
    with pytest.raises(agent.Refusal, match="digest"):
        agent.op_install(dict(req, files={platform.machine(): files}))
    path, complete = agent.find_client(root)
    assert complete and agent.client_version(path) == "1.0.0"


def test_concurrent_installers_publish_matching_pairs(tmp_path):
    root = tmp_path / "installed"
    processes = []
    for version in ("1.0.0", "2.0.0"):
        request = dict(op="install", dir=str(root), files={platform.machine(): release(tmp_path, version)})
        # Feed the SSH bootstrap protocol to two independent processes.
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", "import sys;b=sys.stdin.buffer;SOURCE=b.read(int(b.readline()));exec(SOURCE)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        child.stdin.write(message(request))
        child.stdin.close()
        processes.append((child, version))
    for child, version in processes:
        assert child.wait(15) == 0
        reply = parse_line(child.stdout.read().splitlines()[-1])
        assert reply["result"]["version"] == version
        path = Path(reply["result"]["installed"])
        assert agent.client_version(path) == agent.client_version(path.with_name(agent.COMPANION)) == version
