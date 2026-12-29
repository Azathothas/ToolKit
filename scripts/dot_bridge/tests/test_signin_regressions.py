# SPDX-License-Identifier: 0BSD
import json


from dot_bridge import cli, runtime_env


def test_local_doctor_reads_once(tmp_path, monkeypatch, capsys):
    from pathlib import Path

    reads = []
    real = Path.is_file

    def count(path):
        if path == tmp_path / "auth.json":
            reads.append(path)
        return real(path)

    monkeypatch.setattr(Path, "is_file", count)
    probes = []
    monkeypatch.setattr(runtime_env, "codex_candidates", lambda *a, **k: probes.append(1) or [])
    assert cli.main(["--codex-home", str(tmp_path), "doctor", "--local-only", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "post-install" in report["auth"]["error"]
    assert len(reads) == len(probes) == 1
