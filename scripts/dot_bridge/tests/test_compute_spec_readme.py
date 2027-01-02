# SPDX-License-Identifier: 0BSD

from test_compute_spec_guest import start
import pytest
import sys
import os
import signal
import subprocess
from pathlib import Path

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux guest README")


def test_generate_once(tmp_path):
    spec = dict(note=dict(purpose="Build integration", rules="Keep artifacts"), step=[dict(name="verify", run="true")])
    process = start(tmp_path, spec)
    process.communicate(timeout=5)
    assert process.returncode == 0
    path = tmp_path / "MACHINE.md"
    text = path.read_text()
    assert all(s in text for s in ("Build integration", "Keep artifacts", "step verify", "compute spec show"))
    path.write_text("mine")
    process = start(tmp_path, spec)
    assert "skipped" in process.communicate(timeout=5)[0]
    assert path.read_text() == "mine"


def test_dangling_user_link(tmp_path):
    path = tmp_path / "MACHINE.md"
    path.symlink_to(tmp_path / "private")
    process = start(tmp_path, {})
    assert "skipped" in process.communicate(timeout=5)[0]
    assert path.is_symlink() and not path.exists()


@pytest.mark.parametrize("mask", [0o022, 0o077])
@pytest.mark.parametrize("published", [False, True])
def test_kill_at_publication(tmp_path, mask, published):
    from dot_bridge import compute_spec_guest

    program = Path(compute_spec_guest.__file__).read_text()
    script = tmp_path / "runner.py"
    hook = "link=os.link\ndef cut(*args):\n"
    if published:
        hook += "    link(*args)\n"
    hook += "    os.kill(os.getpid(),signal.SIGKILL)\nos.link=cut\n"
    script.write_text(program + "\n" + hook + "raise SystemExit(main(dict(spec={},files=[]),workspace='.'))")
    p = subprocess.run(
        [sys.executable, script], env=dict(os.environ, HOME=str(tmp_path)), cwd=tmp_path, umask=mask, timeout=5
    )
    assert p.returncode == -signal.SIGKILL
    proc = start(tmp_path, {}, mask=mask)
    out = proc.communicate(timeout=5)[0]
    assert proc.returncode == 0
    assert ('"right"' if published else '"done"') in out
    assert "compute spec show" in (tmp_path / "MACHINE.md").read_text()


def test_refresh_owned_guide(tmp_path):
    for purpose in ("initial", "updated"):
        p = start(tmp_path, {"note": {"purpose": purpose}})
        p.communicate(timeout=5)
        assert p.returncode == 0
        assert purpose in (tmp_path / "MACHINE.md").read_text()
