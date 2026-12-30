import json
import os
import subprocess
import sys
from pathlib import Path


def test_probe_reports_missing_utilities_without_disclosing_the_environment(tmp_path):
    script = Path(__file__).parents[1] / "tools" / "docker_probe.py"
    result = subprocess.run(
        [sys.executable, str(script)],
        env={**os.environ, "PATH": str(tmp_path), "XDG_RUNTIME_DIR": str(tmp_path), "MARKER": "private-probe-value"},
        capture_output=True,
        text=True,
        check=True,
    )
    facts = json.loads(result.stdout)
    assert facts["runtime_directory"] is True
    assert facts["newuidmap"] is False and facts["newgidmap"] is False
    assert facts["single_id_namespace"] is None and facts["subordinate_namespace"] is None
    assert facts["default_driver"] is None
    assert {"subuid_file", "subgid_file", "cgroup2_root_writable", "seccomp", "fuse", "tun"} <= facts.keys()
    assert "private-probe-value" not in result.stdout and str(tmp_path) not in result.stdout


def test_probe_limits_report_values_to_known_driver_names_and_seccomp_modes(monkeypatch, capsys):
    import runpy

    script = Path(__file__).parents[1] / "tools" / "docker_probe.py"
    output = {"docker": "overlay2", "awk": "2"}

    def run(words, **kwargs):
        return subprocess.CompletedProcess(words, 0, stdout=output.get(words[0], ""))

    monkeypatch.setattr(subprocess, "run", run)
    runpy.run_path(str(script))
    facts = json.loads(capsys.readouterr().out)
    assert (facts["default_driver"], facts["seccomp"]) == ("overlay2", "2")
    output.update(docker="private diagnostic text", awk="2\nprivate diagnostic text")
    runpy.run_path(str(script))
    public = capsys.readouterr().out
    assert "private diagnostic text" not in public
    facts = json.loads(public)
    assert facts["default_driver"] == "other" and facts["seccomp"] is None
