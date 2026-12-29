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


def test_unmarked_staging_survives_recovery_and_has_an_exact_removal_command(tmp_path):
    root = tmp_path / "tools with spaces/dot-bridge"
    versions = root / ".bridge-versions"
    foreign = versions / "dot-bridge-v0.2.1"
    foreign.mkdir(parents=True)
    (foreign / "private").write_text("keep")
    private = root / ".bridge-first/release-old"
    private.mkdir(parents=True)
    (private / "payload").touch()
    updater.clean(versions)
    assert (foreign / "private").read_text() == "keep" and private.exists()
    from dot_bridge.posix_install import staging_advice

    advice = staging_advice(root)
    for folder in (private, foreign):
        assert any(line.endswith(shlex.join(["rm", "-rf", "--", str(folder)])) for line in advice)


def test_killed_generation_waits_for_the_inherited_uv_lease(tmp_path):
    import time
    from dot_bridge import posix_install

    anchor = tmp_path / "dot-bridge"
    store = anchor / ".bridge-first"
    store.mkdir(parents=True)
    folder = store / ("release-" + "a" * 32)
    (anchor / "uv-receipt.toml").touch()
    finish = tmp_path / "finish"
    ready = tmp_path / "ready"
    code = """
import os, sys
from pathlib import Path
from dot_bridge.posix_install import owned_directory, install_candidate
folder, uv = map(Path, sys.argv[1:])
with owned_directory(folder):
    install_candidate(str(uv), "source", folder / "tools/dot-bridge", folder / "bin", environment=os.environ.copy())
"""
    uv = tmp_path / "uv"
    executable(
        uv,
        "exec "
        + shlex.quote(sys.executable)
        + " -c "
        + shlex.quote(
            "from pathlib import Path; import sys,time; ready,finish=map(Path,sys.argv[1:]); ready.touch(); "
            "exec('while not finish.exists() and time.monotonic()<deadline: time.sleep(.02)',dict(finish=finish,time=time,deadline=time.monotonic()+20))"
        )
        + " "
        + shlex.quote(str(ready))
        + " "
        + shlex.quote(str(finish))
        + "\n",
    )
    with subprocess.Popen([sys.executable, "-c", code, folder, uv]) as creator:
        try:
            end = time.monotonic() + 10
            while not ready.exists():
                assert creator.poll() is None and time.monotonic() < end
                time.sleep(0.02)
            creator.kill()
            creator.wait()
            posix_install.collect_first(anchor)
            assert folder.is_dir()
        finally:
            finish.touch()
    end = time.monotonic() + 10
    while folder.is_dir():
        assert time.monotonic() < end
        posix_install.collect_first(anchor)
        time.sleep(0.02)
    assert not list(store.glob("*.owner.json"))


def test_owner_birth_and_boot_are_checked_even_with_a_free_lock(tmp_path):
    import json
    from dot_bridge import posix_install

    anchor = tmp_path / "dot-bridge"
    store = anchor / ".bridge-first"
    store.mkdir(parents=True)
    folder = store / ("release-" + "b" * 32)
    with posix_install.owned_directory(folder):
        pass
    marker = posix_install.owner_file(folder)
    owner = json.loads(marker.read_bytes())
    posix_install.collect_first(anchor)
    assert folder.is_dir()
    marker.write_text(json.dumps(dict(owner, started=owner["started"] - 10)))
    posix_install.collect_first(anchor)
    assert not folder.exists()
    with posix_install.owned_directory(folder):
        pass
    owner = json.loads(marker.read_bytes())
    marker.write_text(json.dumps(dict(owner, boot="previous-boot")))
    posix_install.collect_first(anchor)
    assert not folder.exists()
