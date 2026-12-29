# SPDX-License-Identifier: 0BSD
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dot_bridge import updater

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX installation")
PACKAGE = Path(__file__).resolve().parents[1]


def executable(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@pytest.mark.parametrize("with_flock", [True, False])
@pytest.mark.parametrize("uninstall", [True, False])
def test_busy_installer_changes_nothing(tmp_path, with_flock, uninstall):
    if with_flock and not shutil.which("flock"):
        pytest.skip("flock utility unavailable")
    tools = tmp_path / "tools"
    root = tools / "dot-bridge"
    (root / "bin").mkdir(parents=True)
    (root / "uv-receipt.toml").write_text("[tool]\n")
    executable(root / "bin/python", "exec " + shlex.quote(sys.executable) + ' "$@"\n')
    path = tmp_path / "path"
    path.mkdir()
    for name in ("dirname", "sh", *(("flock",) if with_flock else ())):
        (path / name).symlink_to(shutil.which(name))
    executable(path / "sleep", 'echo wait >> "$TRACE"\n')
    executable(
        path / "uv",
        """case "$*" in
        --version) echo 'uv 0.13.9';;
        'tool dir') echo "$UV_TOOL_DIR";;
        'tool dir --bin') echo "$UV_TOOL_BIN_DIR";;
        *) echo changed >> "$TRACE"; exit 23;;
    esac
""",
    )
    trace = tmp_path / "trace"
    env = dict(
        os.environ,
        PATH=str(path),
        HOME=str(tmp_path),
        UV_TOOL_DIR=str(tools),
        UV_TOOL_BIN_DIR=str(path),
        TRACE=str(trace),
    )
    with updater.writer(root):
        r = subprocess.run(
            ["sh", PACKAGE / "install.sh", "--yes", *(["--uninstall"] if uninstall else [])],
            env=env,
            text=True,
            capture_output=True,
            timeout=90,
        )
    assert r.returncode == 14, (r.stdout, r.stderr)
    assert str(os.getpid()) in r.stderr and "60" in r.stderr
    assert trace.read_text().splitlines() == ["wait"] * 60


def test_published_writer_also_locks_the_anchor(tmp_path):
    anchor = tmp_path / "dot-bridge"
    candidate = anchor / ".bridge-first/release-one/tools/dot-bridge"
    candidate.mkdir(parents=True)
    for p in (anchor, candidate):
        (p / "uv-receipt.toml").touch()
    with updater.writer(candidate):
        with pytest.raises(BlockingIOError):
            with updater.writer(anchor):
                pass
