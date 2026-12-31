# SPDX-License-Identifier: 0BSD
"""Exercise the drill programs without a service or a lease."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

import live_replace_copy
import live_replace_exchange
import replace_drill

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Real guest processes and filesystem operations")


@pytest.mark.parametrize("case", [live_replace_copy, live_replace_exchange])
def test_two_guest_drill(tmp_path, monkeypatch, capsys, case):
    from dot_bridge.guest_kit.trust import EXCHANGE

    for name in ("left", "right"):
        (tmp_path / name / "workspace").mkdir(parents=True)
        etc = tmp_path / name / "etc"
        (etc / "profile.d").mkdir(parents=True)
        (etc / "profile.d/01-dot-bridge-exchange.sh").write_bytes(EXCHANGE)
        (etc / "bash.bashrc").write_bytes(EXCHANGE + b"# shell defaults")

    def local(name, path):
        return tmp_path / name / path.lstrip("/")

    def compute(action, *args):
        if action == "copy":

            def path(value):
                name, sep, remote = value.partition(".dbr:")
                return local(name, remote) if sep else Path(value)

            source, dest = map(path, args)
            if dest.name == "replace_files.py":
                dest.write_text(source.read_text().replace('Path("/workspace")', 'Path("workspace").absolute()'))
            else:
                shutil.copyfile(source, dest)
            return ""
        assert action == "ssh"
        name, separator, *command = args
        assert separator == "--"
        command = [str(local(name, a)) if a.startswith(("/workspace/", "/etc/")) else a for a in command]
        env = dict(os.environ, HOME=str(tmp_path / name))
        env.pop("SUDO_UID", None)
        return subprocess.check_output(
            ["bash", "-c", EXCHANGE.decode() + '\nexec "$@"', "_", *command],
            env=env,
            cwd=tmp_path / name,
            text=True,
            timeout=60,
        ).strip()

    monkeypatch.setattr(replace_drill, "compute", compute)
    assert replace_drill.run(case.drill, ["left", "right"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("PASS")
    for name in ("left", "right"):
        assert not list((tmp_path / name / "workspace").iterdir())


def test_bad_arguments_fail_without_a_connection(monkeypatch, capsys):
    monkeypatch.setattr(replace_drill, "compute", lambda *a: pytest.fail("unexpected connection"))
    assert replace_drill.run(live_replace_copy.drill, ["same", "same"]) == 1
    assert capsys.readouterr().out.rstrip().endswith("FAIL")


def test_old_guest_drill_names_missing_login_recovery(monkeypatch, capsys):
    monkeypatch.setattr(replace_drill, "compute", lambda *args: "missing")
    assert replace_drill.run(live_replace_exchange.drill, ["left", "right"]) == 1
    output = capsys.readouterr()
    assert "exchange recovery" in output.err
    assert output.out.strip() == "FAIL"


def test_unrecovered_save_names_the_failed_login_check(monkeypatch, capsys):
    from dot_bridge.compute_exchange import probe_argv

    def compute(action, *args):
        if action == "ssh":
            if list(args[2:]) == probe_argv():
                return "ready"
            if "pack" in args:
                return "a" * 64
            if "cat" in args:
                return "incoming"
        return ""

    monkeypatch.setattr(replace_drill, "compute", compute)
    assert replace_drill.run(live_replace_exchange.drill, ["left", "right"]) == 1
    output = capsys.readouterr()
    assert "did not restore the saved file" in output.err
    assert "ValueError" not in output.err and output.out.strip() == "FAIL"
