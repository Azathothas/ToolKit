# SPDX-License-Identifier: 0BSD
"""Kill the guest process at a durable operation in each kind of part."""

import base64
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("Linux guest recovery", allow_module_level=True)

from dot_bridge import compute_spec_guest as guest


@pytest.mark.parametrize("kind", ["git", "file", "repo", "step", "packages", "limits"])
@pytest.mark.parametrize("mask", [0o022, 0o077])
def test_recover(tmp_path, kind, mask):
    env = dict(os.environ, HOME=str(tmp_path), PATH=str(tmp_path) + ":" + os.environ["PATH"])
    source = tmp_path / "origin"

    def git(*args):
        subprocess.run(["git", *args], env=env, cwd=tmp_path, check=True, capture_output=True)

    if kind == "repo":
        git("init", "-b", "main", str(source))
        git(
            "-C",
            str(source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "seed",
        )
    for name, body in {
        "sudo": 'shift; exec "$@"',
        "dpkg-query": 'for last; do :; done; if test "$last" = present || test -f installed; then printf "install ok installed"; fi',
        "apt-get": 'printf "%s\\n" "$@" > apt.args; touch installed',
    }.items():
        target = tmp_path / name
        target.write_text("#!/bin/sh\n" + body + "\n")
        target.chmod(0o755)
    cases = {
        "git": (
            {"git": {"name": "test", "email": "test@example.invalid"}},
            'argv[:3]==("git","config","--global") and len(argv)==5 and argv[3]=="user.name"',
        ),
        "file": ({"file": [{"to": "target"}]}, "False"),
        "repo": (
            {"repo": [{"url": str(source), "path": "checkout", "hooks": ".hooks"}]},
            'argv[0]=="git" and "symbolic-ref" in argv',
        ),
        "step": (
            {"step": [{"name": "write", "run": "touch answer", "proof": "test -f answer"}]},
            'argv==("sh","-c","touch answer")',
        ),
        "packages": ({"system": {"packages": ["present", "missing"]}}, '"apt-get" in argv'),
        "limits": ({"system": {"limits": {"nofile": 4096}}}, '"install" in argv'),
    }
    spec, condition = cases[kind]
    (tmp_path / "target").write_text("initial")
    body = Path(guest.__file__).read_text()
    setup = '\nLIMITS_FILE=Path("limits.conf").resolve()\n'
    inject = """
original=Runner.command
def interrupt(self,*argv,**kwargs):
    result=original(self,*argv,**kwargs)
    if CONDITION:
        os.kill(os.getpid(), signal.SIGKILL)
    return result
Runner.command=interrupt
""".replace("CONDITION", condition)
    if kind == "file":
        inject = "original=publish\ndef interrupt(*args):\n original(*args)\n os.kill(os.getpid(),signal.SIGKILL)\npublish=interrupt\n"
    run = (
        "\nraise SystemExit(main("
        + repr(dict(spec=spec, files=[base64.b64encode(b"new").decode()]))
        + ",workspace='.'))"
    )

    def execute(injection):
        script = tmp_path / "run.py"
        script.write_text(body + setup + injection + run)
        return subprocess.run(
            [sys.executable, script], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10, umask=mask
        )

    assert execute(inject).returncode == -signal.SIGKILL
    recovered = execute("")
    assert recovered.returncode == 0, recovered
    again = execute("")
    assert again.returncode == 0
    rows = [json.loads(line) for line in again.stdout.splitlines()]
    assert next(row for row in rows if row["part"].split()[0] == kind)["state"] == "right"
    if kind == "packages":
        assert "--no-remove" in (tmp_path / "apt.args").read_text().splitlines()
        assert (tmp_path / "apt.args").read_text().splitlines()[-2:] == ["--", "missing"]
    if kind == "file":
        assert (tmp_path / "target.before-dot-bridge").read_text() == "initial"
    if kind == "repo":
        (tmp_path / "checkout/local").touch()
        assert "Dirty checkout" in execute("").stdout
